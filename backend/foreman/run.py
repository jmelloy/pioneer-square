"""ForemanRun: the Foreman round loop, extracted from ``foreman.runner._run_foreman_ai``.

Takes its four collaborators explicitly instead of reaching for module
globals — ``LLM``, ``ToolExecutor``, ``Journal``, ``History`` — so a turn can
be driven with a scripted LLM and an in-memory journal in tests, with no
``patch()`` of private functions (see ``foreman.journal``/``foreman.history``
for the production implementations of ``Journal``/``History``).

What's deliberately *not* here: prompt/context assembly (workers query, tasks
query, thread resolution) stays in ``foreman.runner`` as ordinary DB reads —
``ForemanRun.execute`` receives the rendered ``system_blocks``/
``state_preamble``/``audit_system`` as arguments rather than building them
itself, so this module has no DB dependency of its own.
"""

from __future__ import annotations

import json
import logging
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from typing import Any, Protocol

import sentry_sdk
from foreman.checkins import CHECK_IN_TRIGGER, NO_CHANGE
from foreman.checkpoints import CheckpointError, ContextBudgetError
from foreman.constants import FOREMAN_CONTEXT_TOKEN_BUDGET
from foreman.github_url_parser import annotate_message as _annotate_github_urls
from foreman.history import History
from foreman.journal import Journal
from foreman.message_utils import (
    _inject_state_preamble,
    _serialize_content,
    _stamp_message_cache_breakpoint,
    estimate_tokens,
    fit_token_budget,
    prune_history,
    strip_orphaned_tool_results,
    truncate_tool_result,
)
from foreman.ports import LLM
from foreman.recovery import ConversationOwnershipError
from foreman.tools_schema import FOREMAN_TOOLS

logger = logging.getLogger(__name__)


class ToolExecutor(Protocol):
    async def exec(
        self,
        guild_id: str,
        tool_uses: list[Any],
        *,
        user_id: str | None = None,
        conversation_id: int | None = None,
    ) -> list[dict]: ...


class RealToolExecutor:
    """Production ``ToolExecutor``, delegating to ``foreman.tools.exec_tools``.

    Deferred import so tests that ``patch("foreman.tools.exec_tools", ...)``
    (or patch the handlers/ports it dispatches to) keep working unchanged.
    """

    async def exec(
        self,
        guild_id: str,
        tool_uses: list[Any],
        *,
        user_id: str | None = None,
        conversation_id: int | None = None,
    ) -> list[dict]:
        from foreman import tools as _tools

        return await _tools.exec_tools(
            guild_id, tool_uses, user_id=user_id, conversation_id=conversation_id
        )


@dataclass
class RunConfig:
    guild_id: str
    user_id: str | None
    task_id: str | None
    trigger: str | None
    max_rounds: int
    # Owning Conversation (#1271/#1279) this run's history is scoped to.
    # Also selects the context-trimming policy (see ForemanRun._fit_context):
    # set -> checkpoint plus intact recent turns; None -> the legacy window,
    # except periodic-check starts fresh. Every request still has a hard budget.
    conversation_id: int | None = None
    # Guild routing stays tool-free until its maintenance authority/allowlist is approved.
    guild_scope: bool = False
    # The legacy guild-owner fallback is not an initiating actor for private requests.
    uses_fallback_user: bool = False
    # Guild-wide automated notices (worker online/offline) post to the Guild
    # conversation but must not replay or grow any history.
    stateless_history: bool = False


class ForemanRun:
    """One Foreman turn: system+human -> round loop -> (forced wrap-up if capped)."""

    def __init__(
        self,
        cfg: RunConfig,
        *,
        llm: LLM,
        tools: ToolExecutor,
        journal: Journal,
        history: History,
        run_guard: AbstractAsyncContextManager[list[int]] | None = None,
    ) -> None:
        self._cfg = cfg
        self._llm = llm
        self._tools = tools
        self._journal = journal
        self._history = history
        self._run_guard = run_guard

    async def execute(
        self,
        human_message: str,
        *,
        system_blocks: list[dict[str, Any]],
        state_preamble: str,
        audit_system: str,
    ) -> None:
        identifiers = {"pioneer.guild_id": self._cfg.guild_id}
        if self._cfg.conversation_id is not None:
            identifiers["pioneer.conversation_id"] = str(self._cfg.conversation_id)
        if self._cfg.task_id is not None:
            identifiers["pioneer.task_id"] = self._cfg.task_id
        with sentry_sdk.isolation_scope() as scope:
            # A queued turn must not inherit the WebSocket, poller, or previous turn's trace.
            sentry_sdk.new_trace()
            scope.remove_tag("pioneer.conversation_id")
            scope.remove_tag("pioneer.task_id")
            scope.set_tags(identifiers)
            with sentry_sdk.start_span(
                name="invoke_agent Foreman",
                parent_span=None,
                attributes={
                    **identifiers,
                    "sentry.op": "gen_ai.invoke_agent",
                    "gen_ai.operation.name": "invoke_agent",
                    "gen_ai.agent.name": "Foreman",
                    **(
                        {"gen_ai.conversation.id": str(self._cfg.conversation_id)}
                        if self._cfg.conversation_id is not None
                        else {}
                    ),
                },
            ):
                try:
                    async with self._run_guard or nullcontext([]) as recovered:
                        if recovered:
                            await self._journal.text(
                                f"Recovered {len(recovered)} interrupted tool exchange(s). "
                                "Their outcomes are unknown; no tools were replayed. "
                                "I will check current state before repeating any action."
                            )
                        await self._execute(
                            human_message,
                            system_blocks=system_blocks,
                            state_preamble=state_preamble,
                            audit_system=audit_system,
                        )
                except (CheckpointError, ConversationOwnershipError) as exc:
                    logger.exception(
                        "guild=%s conversation=%s Foreman stopped: %s",
                        self._cfg.guild_id,
                        self._cfg.conversation_id,
                        exc,
                    )
                    if isinstance(exc, ConversationOwnershipError):
                        message = (
                            "Foreman stopped because database ownership of this conversation "
                            "was lost. A tool may have been interrupted; its outcome is unknown. "
                            "Retry after the backend reconnects."
                        )
                    elif isinstance(exc, ContextBudgetError):
                        message = (
                            "Foreman stopped: the conversation, system instructions, and tools "
                            "exceed the configured context limit. No summary memory was discarded. "
                            "Start a new conversation to continue without clearing this one."
                        )
                    else:
                        message = (
                            "Foreman stopped: saved conversation history failed validation "
                            f"({exc}). This is not a context-size limit. "
                            "No summary memory was discarded. Start a new conversation to continue "
                            "while this history is investigated."
                        )
                    await self._journal.text(message)

    async def _execute(
        self,
        human_message: str,
        *,
        system_blocks: list[dict[str, Any]],
        state_preamble: str,
        audit_system: str,
    ) -> None:
        human_message = _annotate_github_urls(human_message)

        # Persist the exact model input so later wake-ups do not remove an earlier state block.
        current = [{"role": "user", "content": human_message}]
        _inject_state_preamble(current, state_preamble)
        await self._journal.system(audit_system)
        await self._journal.human(current[0]["content"])
        if (
            self._cfg.guild_scope
            or self._cfg.stateless_history
            or self._cfg.trigger == "periodic-check"
        ):
            # Guild maintenance must neither replay nor extend a human conversation.
            messages = current
        else:
            messages = await self._history.load_for_llm(
                self._cfg.guild_id,
                self._cfg.user_id,
                self._cfg.conversation_id,
                token_budget=self._message_budget(system_blocks, self._request_tools()),
            )

        capped = True
        for round_num in range(self._cfg.max_rounds):
            messages, tool_uses = await self._one_round(messages, system_blocks, round_num)
            if not tool_uses:
                capped = False
                break

        if capped:
            logger.warning(
                "guild=%s ForemanRun: hit %d-round safety cap, forcing wrap-up",
                self._cfg.guild_id,
                self._cfg.max_rounds,
            )
            await self._wrap_up(messages, system_blocks)

    async def _wrap_up(self, messages: list[dict], system_blocks: list[dict]) -> None:
        # Forced tool-free round so the conversation ends cleanly (no
        # orphaned tool_use, no consecutive user turns) and the human gets a
        # summary of what the foreman accomplished before hitting the cap.
        await self._one_round(
            messages, system_blocks, self._cfg.max_rounds, tool_choice={"type": "none"}
        )
        cap_note = f"_(Foreman hit {self._cfg.max_rounds}-round safety cap and stopped.)_"
        await self._journal.text(cap_note)

    def _request_tools(self) -> list[dict]:
        if self._cfg.guild_scope or self._cfg.trigger == "github-event-observer":
            return []
        if not self._can_request_input():
            return [tool for tool in FOREMAN_TOOLS if tool["name"] != "request_input"]
        return FOREMAN_TOOLS

    def _can_request_input(self) -> bool:
        return (
            self._cfg.conversation_id is not None
            and bool(self._cfg.user_id)
            and not self._cfg.uses_fallback_user
        )

    def _message_budget(self, system_blocks: list[dict], tools: list[dict]) -> int:
        # Reserve output plus request framing/cache markers beyond the serialized estimate.
        overhead = estimate_tokens([{"system": system_blocks, "tools": tools}]) + 1024 + 2048
        budget = FOREMAN_CONTEXT_TOKEN_BUDGET - overhead
        if budget <= 0:
            raise ContextBudgetError("System and tools exhaust the context budget")
        return budget

    async def _fit_context(self, messages: list[dict], budget: int, *, reload: bool) -> list[dict]:
        if (
            self._cfg.conversation_id is None
            or self._cfg.guild_scope
            or self._cfg.trigger == "periodic-check"
        ):
            messages = fit_token_budget(prune_history(messages), budget=budget)
        elif reload and estimate_tokens(messages) > budget:
            # Only retry history selection when needed, not on every large tool exchange.
            messages = await self._history.load_for_llm(
                self._cfg.guild_id,
                self._cfg.user_id,
                self._cfg.conversation_id,
                token_budget=budget,
            )
        if estimate_tokens(messages) > budget:
            raise ContextBudgetError("Intact conversation context exceeds the request budget")
        return messages

    async def _one_round(
        self,
        messages: list[dict],
        system_blocks: list[dict],
        round_num: int,
        *,
        tool_choice: dict[str, Any] | None = None,
    ) -> tuple[list[dict], list[Any]]:
        tools = self._request_tools()
        budget = self._message_budget(system_blocks, tools)
        messages = await self._fit_context(messages, budget, reload=round_num > 0)
        messages = strip_orphaned_tool_results(messages)
        _stamp_message_cache_breakpoint(messages)
        logger.info(
            "guild=%s ForemanRun round %d: sending %d messages (~%d tokens) to LLM",
            self._cfg.guild_id,
            round_num,
            len(messages),
            estimate_tokens(messages),
        )

        read_only = self._cfg.guild_scope or self._cfg.trigger == "github-event-observer"
        can_request_input = self._can_request_input()
        with sentry_sdk.start_span(
            name="Foreman model call",
            attributes={"sentry.op": "foreman.llm", "pioneer.round": round_num},
        ) as model_span:
            result = await self._llm.call(
                system_blocks=system_blocks,
                messages=messages,
                tools=tools,
                tool_choice=None if read_only else tool_choice,
                max_tokens=1024,
            )
            if result.model:
                model_span.set_attribute("gen_ai.request.model", result.model)
        if read_only and any(block.type == "tool_use" for block in result.content):
            raise ValueError("Guild maintenance and webhook observers cannot execute tools")
        if not can_request_input and any(
            block.type == "tool_use" and block.name == "request_input" for block in result.content
        ):
            raise ValueError("request_input requires an initiating user and conversation")
        turn_id = await self._journal.assistant_turn(result.content, api_log_id=result.api_log_id)
        # Re-parse through the DB serializer so `messages` stays plain dicts
        # (not SDK content-block objects), matching what a reloaded history
        # would contain.
        assistant_content = json.loads(_serialize_content(result.content))
        messages = [*messages, {"role": "assistant", "content": assistant_content}]

        check_in = self._cfg.trigger == CHECK_IN_TRIGGER
        tool_uses = []
        visible_tool_ids = set()
        for block in result.content:
            if block.type == "text" and block.text.strip():
                if not check_in or block.text.strip() != NO_CHANGE:
                    await self._journal.text(block.text.strip())
            elif block.type == "tool_use":
                tool_uses.append(block)
                if not check_in and block.name != "schedule_check_in":
                    visible_tool_ids.add(block.id)
                    await self._journal.tool_use(block)

        if not tool_uses:
            return messages, []

        from foreman.runner import _record_guild_action  # noqa: PLC0415 — avoid import cycle

        _record_guild_action(self._cfg.guild_id)

        tool_results = await self._tools.exec(
            self._cfg.guild_id,
            tool_uses,
            user_id=self._cfg.user_id,
            conversation_id=self._cfg.conversation_id,
        )
        # Truncate verbose results; filter to only IDs in the current batch so
        # stale results that survived history trimming are never persisted.
        current_tool_use_ids = {tu.id for tu in tool_uses}
        trimmed: list[dict] = []
        for r in tool_results:
            if r.get("tool_use_id") not in current_tool_use_ids:
                continue
            entry = {k: v for k, v in r.items() if k != "api_calls"}
            if entry.get("content"):
                entry = {**entry, "content": truncate_tool_result(entry["content"])}
            trimmed.append(entry)

        for r in trimmed:
            if r.get("tool_use_id") in visible_tool_ids:
                await self._journal.tool_result(r)
        await self._journal.tool_response_turn(trimmed, parent_id=turn_id)
        logger.info(
            "guild=%s round %d: %d tool call(s) dispatched: %s",
            self._cfg.guild_id,
            round_num,
            len(trimmed),
            [
                {"tool_use_id": r["tool_use_id"], "is_error": r.get("is_error", False)}
                for r in trimmed
            ],
        )
        messages = [*messages, {"role": "user", "content": trimmed}]
        return messages, tool_uses
