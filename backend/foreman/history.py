"""ConversationHistory: the one history-loading implementation for Foreman turns.

Before #1241, ``foreman.runner._load_history`` (feeds the LLM) and
``foreman.runner.get_foreman_history`` (feeds the debug pane) each hand-rolled
the same human-turn-window backward scan and "trim until starts with user"
loop, with comments pointing at each other ("mirrors _load_history") instead
of a shared implementation. ``ConversationHistory`` is that shared
implementation: ``_load_turns`` is the one place the scoping/cutoff logic
lives, and ``load_for_llm``/``load_for_debug`` are its two callers, shaping
the same slice for their own contract.

Since #1294 there are two scopes, not one:

  - **Conversation-scoped** (``conversation_id`` given) — automatic cited
    memory plus intact recent turns, or complete raw history before the first
    checkpoint. No human-turn window or ``(guild_id, user_id)`` fallback.
    Oversized intact context fails closed instead of discarding summary memory.
  - **Legacy (guild, user)-scoped** (no ``conversation_id``) — the original
    ``_HUMAN_TURN_WINDOW`` backward scan, unchanged, for callers that still
    have no conversation resolved.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import NotRequired, Protocol, TypedDict

from auth_deps import get_guild_pk
from database import get_db
from foreman.checkpoints import (
    CheckpointContext,
    CheckpointError,
    CheckpointMode,
    CheckpointNotReduced,
    ContextBudgetError,
    _check_pairs,
    _scope,
    _source_rows,
    is_tool_interruption,
    project_tool_turns,
    read_checkpoint,
    summary_message,
)
from foreman.compaction import generate_checkpoint
from foreman.constants import (
    _HUMAN_TURN_WINDOW,
    CHARS_PER_TOKEN,
    FOREMAN_CONTEXT_TOKEN_BUDGET,
    MAX_CONVERSATION_TURNS,
)
from foreman.message_utils import (
    estimate_tokens,
    fit_token_budget,
    prune_history,
    strip_orphaned_tool_results,
)
from models import ForemanTurn
from sqlalchemy import func
from sqlmodel import and_, col, select

logger = logging.getLogger(__name__)

# Upper bound on rows fetched by the legacy (guild, user) path before
# Python-side windowing, so query cost stays flat regardless of the table's
# total lifetime turn count. Conversation-scoped loads use the much larger
# ``MAX_CONVERSATION_TURNS`` — they're meant to return everything.
_HISTORY_FETCH_LIMIT = 100


class DebugHistory(TypedDict):
    system: str | None
    messages: list[dict]
    total: int
    checkpoint: NotRequired[dict]
    checkpoints: NotRequired[list[dict]]


class History(Protocol):
    async def load_for_llm(
        self,
        guild_id: str,
        user_id: str,
        conversation_id: int | None = None,
        *,
        token_budget: int = FOREMAN_CONTEXT_TOKEN_BUDGET,
    ) -> list[dict]: ...

    async def load_for_debug(
        self, guild_id: str, user_id: str, conversation_id: int | None = None
    ) -> DebugHistory: ...


@dataclass
class _Window:
    """The fetched turns (oldest→newest) plus the index older turns are cut at
    (always 0 for a conversation-scoped load — nothing is cut)."""

    turns: list[ForemanTurn]
    cutoff: int
    checkpoint_context: CheckpointContext | None = None


def _closed_hour_cutoffs(turns: list[ForemanTurn], current_hour: datetime) -> list[int]:
    """Group by UTC completion hour; a boundary-crossing tool batch stays whole."""
    latest_user = max(
        (i for i, turn in enumerate(turns) if turn.role == "user" and not turn.is_tool_response),
        default=0,
    )
    cutoffs = []
    cutoff = None
    window_hour = None
    group_hour = None
    for turn in turns[:latest_user]:
        hour = turn.created_at.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        group_hour = max(group_hour, hour) if group_hour else hour
        if turn.role == "system" and not is_tool_interruption(turn):
            continue
        content = json.loads(turn.content_json)
        if isinstance(content, list) and any(block.get("type") == "tool_use" for block in content):
            continue
        if group_hour >= current_hour:
            break
        if window_hour is not None and group_hour > window_hour:
            cutoffs.append(cutoff)
        window_hour = group_hour if window_hour is None else max(window_hour, group_hour)
        cutoff = turn.id
        group_hour = None
    if cutoff is not None:
        cutoffs.append(cutoff)
    safe = []
    for candidate in cutoffs:
        try:
            _check_pairs([turn for turn in turns if turn.id <= candidate])
        except CheckpointError:
            continue
        safe.append(candidate)
    return safe


class ConversationHistory:
    """Source-preserving automatic history, with explicit legacy/inspection modes.

    Compact closed UTC hour windows on load, retaining independent memories and
    the latest initiating instruction with its whole active tail. Read all source
    before any bounded prefetch can discard evidence; never trim oversized memory.
    """

    def __init__(self, *, checkpoint_mode: CheckpointMode = "auto") -> None:
        if checkpoint_mode not in ("off", "shadow", "read", "auto"):
            raise ValueError("Invalid checkpoint mode")
        self._checkpoint_mode = checkpoint_mode

    async def _automatic_window(
        self, guild_id: str, conversation_id: int, *, compact: bool
    ) -> _Window:
        context = await read_checkpoint(guild_id, conversation_id, enforce_budget=False)
        if context is None:
            db = await get_db()
            try:
                guild_pk = await _scope(db, guild_id, conversation_id)
                turns = await _source_rows(db, guild_pk, conversation_id)
            finally:
                await db.close()
        else:
            turns = context.suffix
        current_hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        extend_past = 0
        while compact:
            cutoff_id = next(
                (
                    cutoff
                    for cutoff in _closed_hour_cutoffs(turns, current_hour)
                    if cutoff > extend_past
                ),
                None,
            )
            if cutoff_id is None:
                break
            failed = False
            extend_past = 0
            try:
                # Each window commits before the next call; later failure cannot roll it back.
                await generate_checkpoint(guild_id, conversation_id, cutoff_id=cutoff_id)
            except CheckpointNotReduced:
                # Sparse windows may need another closed hour of original evidence to shrink.
                extend_past = cutoff_id
            except Exception:
                logger.exception("conversation=%s automatic compaction failed", conversation_id)
                failed = True
            # Revalidate the entire active chain even on failure: a clear must not revive memory.
            context = await read_checkpoint(guild_id, conversation_id, enforce_budget=False)
            if context is not None:
                turns = context.suffix
            else:
                db = await get_db()
                try:
                    guild_pk = await _scope(db, guild_id, conversation_id)
                    turns = await _source_rows(db, guild_pk, conversation_id)
                finally:
                    await db.close()
            if failed:
                break
        return _Window(turns, 0, checkpoint_context=context)

    async def _fetch_conversation_turns(self, db, conversation_id: int) -> list[ForemanTurn]:
        """Read a conversation's turns, newest ones first, stopping at the
        oldest turn that can still fit in the context window.

        Two cheap queries instead of one fat one: the first reads only
        (id, content length) — a backward index scan over
        ix_foreman_turns_conversation_id_id — and walks it newest-first to find
        the oldest turn that still fits the token budget; the second loads just
        those rows. A 10 000-turn conversation therefore materializes the ~last
        few hundred turns that can actually be sent, not all 10 000 rows'
        content_json (which can be 32 KB each — see MAX_TOOL_RESULT_CHARS).

        This is a *prefetch* bound, not the truncation decision: whatever comes
        back still goes through ``message_utils.fit_token_budget``, which is
        where the "what actually gets sent" trimming lives. Sized off the same
        budget so the two agree.
        """
        budget_chars = FOREMAN_CONTEXT_TOKEN_BUDGET * CHARS_PER_TOKEN
        size_result = await db.exec(
            select(
                col(ForemanTurn.id),
                col(ForemanTurn.role),
                func.length(col(ForemanTurn.content_json)),
            )
            .where(col(ForemanTurn.conversation_id) == conversation_id)
            .order_by(col(ForemanTurn.id).desc())
            .limit(MAX_CONVERSATION_TURNS)
        )
        sized = size_result.all()
        if not sized:
            return []

        chars = 0
        oldest_id = sized[0][0]
        # True once older turns are being left behind — either the budget ran
        # out mid-scan or the conversation is longer than the fetch ceiling.
        truncated = len(sized) >= MAX_CONVERSATION_TURNS
        for turn_id, role, size in sized:
            # System turns are audit rows; the Anthropic messages array never
            # includes them, so don't let repeated audit prompts evict real
            # conversation history during the cheap prefetch sizing pass.
            size = 0 if role == "system" else (size or 0)
            if chars and chars + size > budget_chars:
                truncated = True
                break
            chars += size
            oldest_id = turn_id
        if truncated:
            logger.warning(
                "conversation=%s history truncated: loading turns >= %s "
                "(~%d of %d budget chars, %d turns scanned)",
                conversation_id,
                oldest_id,
                chars,
                budget_chars,
                len(sized),
            )

        result = await db.exec(
            select(ForemanTurn)
            .where(
                col(ForemanTurn.conversation_id) == conversation_id,
                col(ForemanTurn.id) >= oldest_id,
            )
            .order_by(col(ForemanTurn.id))
        )
        return list(result.all())

    async def _load_turns(
        self,
        guild_id: str,
        user_id: str,
        conversation_id: int | None = None,
        *,
        compact: bool = True,
    ) -> _Window:
        """Fetch this run's turns (oldest→newest) plus the cutoff index.

        With a *conversation_id* (#1294): that conversation's turns, matched
        on ``conversation_id`` alone, cutoff 0 — the caller sees the complete
        history, bounded only by what fits the context window (see
        ``_fetch_conversation_turns``). The pre-#1294 ``OR (guild_id, user_id)`` fallback is
        deliberately gone. It existed to pick up rows written before the
        conversation_id backfill, and was safe only while ``Conversation`` was
        1:1 with ``(guild_id, user_id)``; #1296 made a new top-level human
        message start a *new* conversation, so that OR now drags every other
        conversation of the same user into this one's context.

        Without one: the pre-#1294 behavior — the most recent
        ``_HISTORY_FETCH_LIMIT`` turns for ``(guild_id, user_id)``, cut off at
        the ``_HUMAN_TURN_WINDOW``-th-from-last non-tool-response user turn.
        Because that cutoff always lands on a human-initiated user turn, every
        assistant-turn / tool_result-user-turn pair after it is included
        intact — no orphaned tool_use blocks, no synthetic repairs.
        """
        if conversation_id is not None and self._checkpoint_mode == "auto":
            return await self._automatic_window(guild_id, conversation_id, compact=compact)
        if conversation_id is not None and self._checkpoint_mode != "off":
            try:
                context = await read_checkpoint(guild_id, conversation_id)
            except CheckpointError:
                if self._checkpoint_mode == "read":
                    raise
                logger.warning("conversation=%s shadow checkpoint rejected", conversation_id)
            else:
                if context is None and self._checkpoint_mode == "read":
                    raise CheckpointError("Checkpoint read mode requires a committed checkpoint")
                if context is not None:
                    if self._checkpoint_mode == "read":
                        return _Window(context.suffix, 0, checkpoint_context=context)
                    logger.info(
                        "conversation=%s shadow checkpoint generation=%s validated",
                        conversation_id,
                        context.checkpoint.generation,
                    )

        db = await get_db()
        try:
            if conversation_id is not None:
                turns = await self._fetch_conversation_turns(db, conversation_id)
                return _Window(turns=turns, cutoff=0)

            guild_pk_val = await get_guild_pk(db, guild_id)
            where_clause = and_(
                col(ForemanTurn.guild_id) == guild_pk_val,
                col(ForemanTurn.user_id) == user_id,
            )
            # Newest-first + LIMIT, then reversed: the read is served by a
            # backward scan of ix_foreman_turns_guild_id_user_id_id and stays
            # bounded however long the guild has been running, while the rows
            # kept are still the most recent ones.
            result = await db.exec(
                select(ForemanTurn)
                .where(where_clause)
                .order_by(col(ForemanTurn.id).desc())
                .limit(_HISTORY_FETCH_LIMIT)
            )
            turns = list(reversed(result.all()))
        finally:
            await db.close()

        cutoff = 0
        human_count = 0
        for i in range(len(turns) - 1, -1, -1):
            t = turns[i]
            if t.role == "user" and not t.is_tool_response:
                human_count += 1
                if human_count >= _HUMAN_TURN_WINDOW:
                    cutoff = i
                    break
        return _Window(turns=turns, cutoff=cutoff)

    async def load_for_llm(
        self,
        guild_id: str,
        user_id: str,
        conversation_id: int | None = None,
        *,
        token_budget: int = FOREMAN_CONTEXT_TOKEN_BUDGET,
    ) -> list[dict]:
        """Loaded turns -> plain {role, content} dicts for the Anthropic API.

        System turns are excluded — they're persisted for auditing but must
        not appear in the messages array (the system prompt is a top-level
        API param, not a message). Leading non-user turns are trimmed since
        the API requires the first message to have role "user".

        Automatic conversation loads compact older evidence before selection and
        never trim the resulting memory. Explicit legacy modes retain their
        original token-budget behavior.
        """
        window = await self._load_turns(guild_id, user_id, conversation_id)
        messages = [
            {"role": t.role, "content": json.loads(t.content_json)}
            for t in project_tool_turns(window.turns[window.cutoff :])
        ]
        if window.checkpoint_context is not None:
            messages = [
                *(summary_message(segment) for segment in window.checkpoint_context.checkpoints),
                *messages,
            ]
        else:
            while messages and messages[0]["role"] != "user":
                messages.pop(0)
        if conversation_id is not None and self._checkpoint_mode == "auto":
            if estimate_tokens(messages) > token_budget:
                raise ContextBudgetError("Intact conversation history exceeds the message budget")
            return messages
        if window.checkpoint_context is not None:
            return messages
        if conversation_id is not None and self._checkpoint_mode != "auto":
            messages = fit_token_budget(messages)
        return messages

    async def load_for_debug(
        self, guild_id: str, user_id: str, conversation_id: int | None = None
    ) -> DebugHistory:
        """Same turns, full metadata, then the same trimming pipeline
        ForemanRun's loop applies before every real API call — so the debug
        pane shows exactly what round 0 would send.
        """
        window = await self._load_turns(guild_id, user_id, conversation_id, compact=False)
        turns = window.turns

        # Most-recent system turn only (there's one per invocation; showing
        # every one would just duplicate near-identical audit text).
        system_content: str | None = None
        for t in reversed(turns):
            if t.role == "system" and not is_tool_interruption(t):
                raw = json.loads(t.content_json)
                system_content = raw if isinstance(raw, str) else json.dumps(raw)
                break

        total = len(project_tool_turns(turns))
        if not turns and window.checkpoint_context is None:
            return {"system": system_content, "messages": [], "total": 0}

        interruption_ids = {t.id for t in turns if is_tool_interruption(t)}
        messages: list[dict] = [
            {
                "id": t.id,
                "role": t.role,
                "is_tool_response": bool(t.is_tool_response),
                "parent_id": t.parent_id,
                "content": json.loads(t.content_json),
                "created_at": t.created_at,
                **({"interrupted": True} if t.id in interruption_ids else {}),
            }
            for t in project_tool_turns(turns[window.cutoff :])
        ]
        if window.checkpoint_context is not None:
            context = window.checkpoint_context
            metadata = [
                checkpoint.model_dump(exclude={"summary_json"})
                for checkpoint in context.checkpoints
            ]
            summaries = [
                {
                    **summary_message(checkpoint),
                    "id": None,
                    "is_tool_response": False,
                    "parent_id": None,
                    "created_at": checkpoint.created_at,
                    "checkpoint": info,
                }
                for checkpoint, info in zip(context.checkpoints, metadata, strict=True)
            ]
            return {
                "system": system_content,
                "messages": summaries + messages,
                "total": context.total,
                "checkpoint": metadata[-1],
                "checkpoints": metadata,
            }
        while messages and messages[0]["role"] != "user":
            messages.pop(0)

        # Mirror ForemanRun._fit_context: token budget when the run is
        # conversation-scoped, the legacy message-count window otherwise.
        messages = (
            (messages if self._checkpoint_mode == "auto" else fit_token_budget(messages))
            if conversation_id is not None
            else prune_history(messages)
        )
        messages = strip_orphaned_tool_results(messages)
        return {"system": system_content, "messages": messages, "total": total}
