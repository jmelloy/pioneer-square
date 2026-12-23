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
from dataclasses import dataclass
from typing import Any, Protocol

import sentry_sdk
from foreman.checkins import CHECK_IN_TRIGGER, NO_CHANGE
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
    # set -> the whole conversation, trimmed only by the explicit token budget
    # (#1294); None -> the legacy window, except periodic-check starts fresh.
    conversation_id: int | None = None
    # Guild routing stays tool-free until its maintenance authority/allowlist is approved.
    guild_scope: bool = False
    # The legacy guild-owner fallback is not an initiating actor for private requests.
    uses_fallback_user: bool = False


class ForemanRun:
    """One Foreman turn: system+human -> round loop -> (forced wrap-up if capped)."""

    def __init__(
        self, cfg: RunConfig, *, llm: LLM, tools: ToolExecutor, journal: Journal, history: History
    ) -> None:
        self._cfg = cfg
        self._llm = llm
        self._tools = tools
        self._journal = journal
        self._history = history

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
                await self._execute(
                    human_message,
                    system_blocks=system_blocks,
                    state_preamble=state_preamble,
                    audit_system=audit_system,
                )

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
        if self._cfg.guild_scope or self._cfg.trigger == "periodic-check":
            # Guild maintenance must neither replay nor extend a human conversation.
            messages = current
        else:
            messages = await self._history.load_for_llm(
                self._cfg.guild_id, self._cfg.user_id, self._cfg.conversation_id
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

    def _fit_context(self, messages: list[dict]) -> list[dict]:
        """Trim the messages array to what the provider will accept.

        Conversation-scoped runs (#1294) send the complete conversation and
        only lose the oldest whole messages once the token estimate exceeds
        ``FOREMAN_CONTEXT_TOKEN_BUDGET`` — an explicit, logged truncation.
        Runs with no conversation resolved keep the old unconditional
        ``MAX_HISTORY_MESSAGES`` sliding window.
        """
        if self._cfg.conversation_id is None:
            return prune_history(messages)
        return fit_token_budget(messages)

    async def _one_round(
        self,
        messages: list[dict],
        system_blocks: list[dict],
        round_num: int,
        *,
        tool_choice: dict[str, Any] | None = None,
    ) -> tuple[list[dict], list[Any]]:
        messages = self._fit_context(messages)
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
        can_request_input = (
            self._cfg.conversation_id is not None
            and bool(self._cfg.user_id)
            and not self._cfg.uses_fallback_user
        )
        tools = [] if read_only else FOREMAN_TOOLS
        if not can_request_input:
            tools = [tool for tool in tools if tool["name"] != "request_input"]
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
