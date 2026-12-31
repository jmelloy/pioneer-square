"""Foreman AI runner: conversation management and main loop (embedded)."""

import asyncio
import json
import logging
import os
import time
import urllib.parse
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import api_audit_store
from auth_deps import get_guild_pk
from database import AsyncSessionLocal, get_db
from db.github_cache import conversation_item_filter
from db.github_events import conversation_event_filter
from events import broadcast_msg
from foreman.checkins import CHECK_IN_TRIGGER, NO_CHANGE, claim_due_check_in
from foreman.classify import is_human_event
from foreman.constants import (
    _24H_SECS,
    MAX_CONVERSATION_EVENTS,
    MAX_CONVERSATION_TASKS,
    MAX_FOREMAN_ROUNDS,
)
from foreman.conversation_service import (
    get_or_create_guild_conversation,
    resolve_conversation_id,
)
from foreman.execution_scope import ExecutionScope, resolve_execution_scope, scope_routing_enabled
from foreman.history import ConversationHistory
from foreman.journal import ForemanReply, TurnJournal
from foreman.llm import (
    ANTHROPIC_SDK_PROVIDERS,
    HAS_ANTHROPIC,
    BedrockModelNotConfiguredError,
    call_anthropic,
    get_foreman_model,
    make_anthropic_client,
)
from foreman.message_utils import (
    _json_default,
    _serialize_content,
    _summarize_task,
    strip_orphaned_tool_results,  # noqa: F401 — re-exported for test compatibility
)
from foreman.ports import LLMResult, RealEvents, RealScheduler, SystemClock
from foreman.prompt import (
    build_state_preamble,
    build_system_blocks,
    build_system_prompt,
)
from foreman.provider_audit import (
    ProviderCallMetadata,
    capture_provider_payloads,
    record_provider_error,
)
from foreman.proxy import call_foreman_api_proxy, has_foreman_proxy
from foreman.recovery import conversation_run_guard, turn_write_session
from foreman.run import ForemanRun, RealToolExecutor, RunConfig
from github_credentials import GithubOperation
from github_labels import READY_LABELS, ensure_ps_labels
from models import (
    Agent,
    ApiRequestLog,
    Conversation,
    ForemanCheckpoint,
    ForemanTurn,
    GithubEvent,
    GithubIssue,
    GithubPullRequest,
    Guild,
    GuildMember,
    Task,
    Worker,
    task_in_conversation,
)
from sqlalchemy import delete, func, tuple_
from sqlmodel import col, select
from task_lifecycle import TERMINAL_STATES, finalize_task
from util.tasks import spawn
from ws_types import ChatMsg, ForemanPollStatusMsg

logger = logging.getLogger(__name__)

POLL_MIN_SECS = 300  # initial poll interval: 5 minutes
# ponytail: raised 60→300s. Periodic checks were ~84% of foreman token spend;
# reset_foreman_poll slams the interval back to this floor on every event, so a
# busy day fired a full-context [periodic-check] every minute. 5min cuts that ~5×.
# Trade-off: stalled-task / devReady pickup latency goes 1min → 5min (fine).
# Also widens the _guild_active_recently window (below), which keys off this — a
# deliberate, benign coupling: "recently active" now means the last 5min.
POLL_MAX_SECS = 86400  # maximum poll interval: 24 hours

# Minimum age of a github_issues/github_pull_requests cache row before the
# stale-link refresh sweep (_refresh_stale_github_links) will refetch it. Keeps
# the sweep from re-hitting the GitHub API for the same row every poll tick.
_GITHUB_CACHE_REFRESH_STALE_SECS = 300

# Each backend has one dispatcher; schedule and lease state live in PostgreSQL.
_POLL_INSTANCE_ID = uuid.uuid4().hex


# Per-guild run state, used to serialise foreman runs.  If a run is already in
# progress for a (guild, user) pair, new invocations are dropped rather than
# queued — the poll loop will re-trigger on the next tick.  Dropping (vs.
# queuing) keeps memory bounded and avoids stale snapshots piling up under load.
# Entries are popped in the finally block after each run so the dict stays small.
#
# Human-originated messages (Discord/web UI chat, user-requested follow-ups)
# are the one exception: they are never silently dropped. When the entry for
# their key is busy, they are appended to ``_human_queues`` instead, and
# drained (FIFO) once the in-flight run finishes — see ``run_foreman_ai``.
@dataclass
class _GuildRunLock:
    """Tracks whether a foreman run currently owns a given (guild, key) slot.

    ``busy`` is checked and flipped to True in the same synchronous step (no
    ``await`` in between) inside ``run_foreman_ai``, so two concurrent
    invocations can never both observe ``busy=False`` and both proceed:
    asyncio's single-threaded, cooperative scheduler only switches between
    coroutines at an ``await`` point, so nothing can interleave between the
    check and the claim. This is deliberately a plain flag rather than
    ``asyncio.Lock.locked()`` + ``await lock.acquire()`` — that pattern is
    *currently* just as atomic (acquiring an uncontended ``asyncio.Lock``
    never suspends), but it relies on ``Lock`` internals that a future edit
    could silently break (e.g. adding an ``await`` between the check and the
    acquire). A dedicated flag makes the invariant self-evident.
    """

    busy: bool = False


RunLockKey = tuple[str, str | None | tuple[str, int | None]]
_guild_locks: dict[RunLockKey, _GuildRunLock] = {}


# Bound queued human/GitHub work per (guild, user); overflow favors human input.
_HUMAN_QUEUE_MAX = 50

# FIFO work arriving while the foreman is busy, keyed like ``_guild_locks``.
# shortcut: in-memory queues lose work on restart; use a durable inbox for guaranteed delivery.
_human_queues: dict[RunLockKey, "deque[_QueuedHumanTurn]"] = {}

# Invocation completion is separate from its potentially long-lived caller task.
_active_foreman_runs: dict[asyncio.Future[None], asyncio.Task[Any]] = {}
_foreman_shutting_down = False


def start_foreman_runs() -> None:
    """Reopen admission on each application lifespan startup."""
    global _foreman_shutting_down
    _foreman_shutting_down = False


async def shutdown_foreman_runs(*, timeout: float = 90, cancellation_timeout: float = 5) -> None:
    """Finish active turns within a bounded grace period, never draining queued work."""
    global _foreman_shutting_down
    _foreman_shutting_down = True
    # shortcut: these queues are volatile; durable delivery needs a persistent inbox.
    _human_queues.clear()
    active = dict(_active_foreman_runs)
    if not active:
        return
    logger.info("Waiting up to %.1fs for %d active Foreman run(s)", timeout, len(active))
    _, pending = await asyncio.wait(active, timeout=timeout)
    if not pending:
        return
    logger.warning("Cancelling %d Foreman run(s) after shutdown grace period", len(pending))
    for completion in pending:
        if not completion.done():
            active[completion].cancel()
    # wait_for(gather(...)) can exceed its timeout when cancellation cleanup stalls.
    _, pending = await asyncio.wait(pending, timeout=cancellation_timeout)
    if pending:
        logger.error("%d Foreman run(s) did not stop after cancellation", len(pending))


@dataclass
class _QueuedHumanTurn:
    """One human message waiting for the busy foreman lock to free up."""

    guild_id: str
    human_message: str
    extra_context: str
    user_id: str | None
    task_id: str | None
    queued_at: str
    reply_channel_id: str | None = None
    trigger: str | None = None
    conversation_id: int | None = None
    execution_scope: ExecutionScope | None = None
    is_human: bool = False


# Monotonic timestamp (time.monotonic()) of the last foreman run that made at
# least one tool call, keyed by guild_id.  Used by reset_foreman_poll to decide
# whether to reset the backoff: only reset when the foreman was recently active.
_guild_last_action_at: dict[str, float] = {}


def _record_guild_action(guild_id: str) -> None:
    """Record that the foreman made tool calls for *guild_id* right now."""
    _guild_last_action_at[guild_id] = time.monotonic()


def _guild_active_recently(guild_id: str) -> bool:
    """Return True if the foreman made tool calls within the last POLL_MIN_SECS."""
    ts = _guild_last_action_at.get(guild_id)
    if ts is None:
        return False
    return (time.monotonic() - ts) <= POLL_MIN_SECS


# Module-level client — reused across calls so the underlying httpx connection
# pool isn't thrown away every invocation. Lazily initialised so import works
# without an API key (Anthropic) or AWS credentials (Bedrock).
_anthropic_client = None


def _get_anthropic_client():
    global _anthropic_client
    if _anthropic_client is None:
        _anthropic_client = make_anthropic_client()
    return _anthropic_client


@dataclass
class _LLMCallResult:
    response: Any
    response_dict: dict[str, Any]
    request_id: str | None
    provider: str
    model: str


class _ProxyContentBlock(SimpleNamespace):
    """Attribute-access view of one content-block dict from a proxied response.

    The foreman API proxy returns plain JSON (dicts), not SDK model instances,
    so this mimics the Anthropic SDK's content-block attribute access
    (`.type`/`.text`/`.input`/...) for code shared with the local call path
    below, which gets real SDK objects from foreman.llm.call_anthropic.
    """

    def __init__(self, raw: dict[str, Any]):
        super().__init__(**raw)
        self._raw = raw

    def model_dump(self) -> dict[str, Any]:
        return self._raw


class _ProxyResponse(SimpleNamespace):
    """Anthropic-SDK-shaped wrapper around a proxy-normalised response dict."""

    def __init__(self, raw: dict[str, Any]):
        content = [_ProxyContentBlock(block) for block in raw.get("content") or []]
        usage = SimpleNamespace(**(raw.get("usage") or {}))
        super().__init__(
            id=raw.get("id"),
            type=raw.get("type", "message"),
            role=raw.get("role", "assistant"),
            model=raw.get("model"),
            content=content,
            stop_reason=raw.get("stop_reason"),
            stop_sequence=raw.get("stop_sequence"),
            usage=usage,
            _raw=raw,
        )

    def model_dump(self) -> dict[str, Any]:
        return self._raw


async def _call_llm(
    guild_id: str,
    *,
    client,
    provider: str,
    model: str,
    max_tokens: int,
    system_blocks: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    tool_choice: dict[str, Any] | None = None,
) -> _LLMCallResult:
    """Execute one LLM request.

    Either locally, via foreman.llm.call_anthropic against our own client (for
    providers in ANTHROPIC_SDK_PROVIDERS), or through the connected foreman API
    proxy — which can reach any provider, including OpenAI-compatible ones this
    embedded foreman never calls directly. Request/response translation for
    every provider lives in foreman.llm, shared with the proxy; this function
    only picks which of those two call paths to use.
    """
    if has_foreman_proxy(guild_id):
        data = await call_foreman_api_proxy(
            guild_id,
            model=model,
            max_tokens=max_tokens,
            system=system_blocks,
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
        )
        response_dict = data["response"]
        proxy_model = data.get("model") or response_dict.get("model") or model
        proxy_provider = data.get("provider") or "proxy"
        return _LLMCallResult(
            response=_ProxyResponse(response_dict),
            response_dict=response_dict,
            request_id=data.get("apiRequestId"),
            provider=proxy_provider,
            model=proxy_model,
        )

    if client is None:
        raise RuntimeError("No Anthropic client available and no external foreman proxy connected")

    response, request_id = await call_anthropic(
        client,
        model=model,
        max_tokens=max_tokens,
        system=system_blocks,
        messages=messages,
        tools=tools,
        tool_choice=tool_choice,
    )
    return _LLMCallResult(
        response=response,
        response_dict=response.model_dump(),
        request_id=request_id,
        provider=provider,
        model=model,
    )


async def resolve_foreman_client(guild_id: str, guild_cfg: dict) -> tuple[Any, str, str]:
    """Resolve the (client, effective_provider, model) triple for one guild's inference calls.

    Shared by every call site that talks to the foreman's configured LLM —
    the main run_foreman_ai loop and any tool handler (e.g. review_pr_internal)
    that needs its own one-off completion — so a guild's provider/model/env-var
    overrides (set via the settings dialogue) are honored everywhere, not just
    in the main loop. Returns client=None when a connected foreman API proxy
    will make the call instead (see _call_llm); the proxy owns providers
    outside ANTHROPIC_SDK_PROVIDERS (e.g. "openai") that this embedded foreman
    can't reach directly.
    """
    cfg_provider: str | None = guild_cfg.get("provider")
    cfg_model: str | None = guild_cfg.get("model")
    # Guild-configured env vars (settings dialogue) — these are otherwise only
    # injected into spawned workers, never the foreman process. They carry the
    # AI provider credentials configured via the dialogue (AWS_* for Bedrock,
    # ANTHROPIC_* for the direct API), so pass them to the client factory or the
    # foreman's own client can't authenticate.
    cfg_env_vars: dict[str, str] = {
        e["key"]: e["value"]
        for e in (guild_cfg.get("env_vars") or [])
        if e.get("key") and e.get("value") is not None
    }

    # Use a per-guild client when the config overrides the provider or
    # supplies its own env vars (e.g. Bedrock AWS credentials/region from
    # the settings dialogue, which otherwise never reach this process).
    effective_provider = cfg_provider or os.environ.get("FOREMAN_PROVIDER", "anthropic").lower()
    # Resolve the model before building the client (and before any task is
    # dispatched) so a stale guild config — saved before the #817 fix added
    # save-time validation, with no model or a placeholder ARN — fails here
    # with a clear error instead of surfacing deep inside the API call.
    proxy_available = has_foreman_proxy(guild_id)
    try:
        model = cfg_model or get_foreman_model(provider=effective_provider)
    except BedrockModelNotConfiguredError:
        if not proxy_available:
            raise
        model = cfg_model or os.environ.get("FOREMAN_MODEL", "external-proxy")

    client = None
    if not proxy_available and effective_provider not in ANTHROPIC_SDK_PROVIDERS:
        # This embedded foreman only calls the Anthropic SDK directly
        # (ANTHROPIC_SDK_PROVIDERS); any other provider — e.g. an
        # OpenAI-compatible endpoint — is only reachable through a
        # connected foreman API proxy, which owns that provider's
        # request/response translation (foreman.llm.call_openai_compatible).
        raise RuntimeError(
            f"FOREMAN_PROVIDER={effective_provider!r} is not an embedded provider "
            f"({sorted(ANTHROPIC_SDK_PROVIDERS)}) and no foreman API proxy is connected"
        )
    if not proxy_available and (cfg_provider or cfg_env_vars):
        client = make_anthropic_client(
            provider=effective_provider,
            extra_env=cfg_env_vars or None,
            model=cfg_model,
        )
    elif not proxy_available:
        client = _get_anthropic_client()

    return client, effective_provider, model


@dataclass
class RealLLM:
    """Production ``foreman.ports.LLM``: one resolved (client, provider, model)
    for a single ``ForemanRun``, wrapping ``_call_llm``'s existing
    proxy-vs-direct branching plus the ``api_request_log`` bookkeeping that
    used to live inline in ``_run_foreman_ai``'s round loop.
    """

    guild_id: str
    task_id: str | None
    user_id: str | None
    trigger: str | None
    client: Any
    provider: str
    model: str
    conversation_id: int | None = None
    foreman_run_id: str = field(default_factory=lambda: f"fr-{uuid.uuid4().hex}")
    guild_pk: int | None = None

    async def call(
        self,
        *,
        system_blocks: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: dict[str, Any] | None = None,
        max_tokens: int = 1024,
    ) -> LLMResult:
        extra: dict[str, Any] = {"max_tokens": max_tokens, "tools": tools}
        if tool_choice is not None:
            extra["tool_choice"] = tool_choice
        api_log_id = await _create_api_request_log(
            model=self.model,
            system_blocks=system_blocks,
            messages=messages,
            extra=extra,
            task_id=self.task_id,
            guild_id=self.guild_id,
            user_id=self.user_id,
            trigger=self.trigger,
            conversation_id=self.conversation_id,
            foreman_run_id=self.foreman_run_id,
            guild_pk=self.guild_pk,
        )
        with capture_provider_payloads() as payloads:
            try:
                llm_result = await _call_llm(
                    self.guild_id,
                    client=self.client,
                    provider=self.provider,
                    model=self.model,
                    max_tokens=max_tokens,
                    system_blocks=system_blocks,
                    messages=messages,
                    tools=tools,
                    tool_choice=tool_choice,
                )
                metadata = payloads.setdefault("metadata", {})
                metadata.setdefault("provider", llm_result.provider)
                metadata.setdefault("outcome", "success")
            except BaseException as exc:
                record_provider_error(exc)
                raise
            finally:
                await _save_provider_payloads(api_log_id, payloads)
        resp = llm_result.response
        usage = resp.usage
        input_tokens = getattr(usage, "input_tokens", 0) or 0
        output_tokens = getattr(usage, "output_tokens", 0) or 0
        cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
        cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
        logger.info(
            "guild=%s RealLLM.call: stop_reason=%s content_blocks=%d "
            "input=%d cache_read=%d cache_write=%d output=%d request_id=%s provider=%s",
            self.guild_id,
            resp.stop_reason,
            len(resp.content),
            input_tokens,
            cache_read,
            cache_write,
            output_tokens,
            llm_result.request_id,
            llm_result.provider,
        )
        await _complete_api_request_log(
            api_log_id,
            request_id=llm_result.request_id,
            response_dict=llm_result.response_dict,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            stop_reason=resp.stop_reason,
        )
        return LLMResult(
            content=resp.content,
            stop_reason=resp.stop_reason,
            api_log_id=api_log_id,
            model=llm_result.model,
        )


async def _load_foreman_config(guild_id: str) -> dict:
    """Load per-guild foreman config from the DB. Returns {} if unset."""
    async with AsyncSessionLocal() as db:
        result = await db.exec(select(col(Guild.foreman_config)).where(col(Guild.slug) == guild_id))
        raw = result.one_or_none()
        return raw if isinstance(raw, dict) else {}


async def _get_guild_user_id(guild_id: str) -> str | None:
    db = await get_db()
    try:
        guild_pk = await get_guild_pk(db, guild_id)
        if guild_pk is None:
            return None
        result = await db.exec(
            select(col(GuildMember.user_id))
            .where(col(GuildMember.guild_id) == guild_pk, col(GuildMember.role) == "owner")
            .limit(1)
        )
        return result.one_or_none()
    finally:
        await db.close()


async def _load_history(
    guild_id: str, user_id: str, conversation_id: int | None = None
) -> list[dict]:
    """Load this run's history as a list of Anthropic-API-compatible message dicts.

    With a *conversation_id*, that is the **complete** conversation, trimmed only
    when it exceeds the
    explicit token budget (#1294). Without one, the legacy fallback: the last
    ``_HUMAN_TURN_WINDOW`` non-tool-response turns for ``(guild_id, user_id)``
    plus all tool-exchange turns between them.

    Thin compatibility wrapper over ``ConversationHistory.load_for_llm`` — the
    one history-loading implementation (see ``foreman.history``), also used by
    ``get_foreman_history`` below. Kept as a standalone function (rather than
    inlined at its one production call site in ``foreman.run.ForemanRun``)
    since it's exercised directly as a DB-layer primitive throughout
    ``tests/test_foreman.py``.

    Loads the whole conversation regardless of ``task_id`` — task-triggered
    turns (task-complete, followup-done, etc.) share the same history as the
    user's other Foreman turns rather than an isolated per-task slice (issue
    #1200). ``ForemanTurn.task_id`` is still stamped on each row (see
    ``_save_turn``) purely as metadata, e.g. for the debug view. Scoped by
    ``conversation_id`` when given (#1271/#1279/#1294), else by ``(guild_id,
    user_id)`` — see ``ConversationHistory._load_turns``.
    """
    return await ConversationHistory().load_for_llm(guild_id, user_id, conversation_id)


async def _load_conversation_context(db, conversation_id: int | None) -> str:
    """Render the non-turn context this Conversation owns, as a JSON block (#1294).

    The turn history covers what was *said*; this covers what the conversation
    *produced* — its tasks (including terminal ones the guild-wide "Recent
    tasks" block drops after 24 h) and the GitHub events stamped with this
    conversation, so a Foreman run picking a conversation back up can see the
    PRs and CI outcomes its own work generated.

    Chat ``Message`` rows are deliberately not included: they're the UI-facing
    narration of the very turns already in the history, so re-sending them
    would just duplicate the conversation at twice the token cost.

    Returns "" when there's no conversation or it has produced nothing yet, so
    the caller can omit the section entirely.
    """
    if conversation_id is None:
        return ""
    task_result = await db.exec(
        select(
            col(Task.id),
            col(Task.name),
            col(Task.state),
            col(Task.phase),
            col(Task.issue_repo),
            col(Task.issue_number),
            col(Task.pr_repo),
            col(Task.pr_number),
            col(Task.branch),
            col(Task.pr_url),
        )
        .where(task_in_conversation(conversation_id))
        .order_by(col(Task.created_at).desc())
        .limit(MAX_CONVERSATION_TASKS)
    )
    tasks = [dict(r._mapping) for r in task_result.all()]

    event_result = await db.exec(
        select(
            col(GithubEvent.event_type),
            col(GithubEvent.action),
            col(GithubEvent.repo),
            col(GithubEvent.pr_number),
            col(GithubEvent.pr_url),
            col(GithubEvent.created_at),
        )
        .where(conversation_event_filter(conversation_id))
        .order_by(col(GithubEvent.id).desc())
        .limit(MAX_CONVERSATION_EVENTS)
    )
    events = [dict(r._mapping) for r in event_result.all()]

    items = {}
    for key, model in (("issues", GithubIssue), ("pull_requests", GithubPullRequest)):
        result = await db.exec(
            select(model.repo, model.number, model.title, model.state)
            .where(conversation_item_filter(model, conversation_id))
            .order_by(col(model.updated_at).desc())
            .limit(MAX_CONVERSATION_TASKS)
        )
        items[key] = [dict(row._mapping) for row in result.all()]
    if not tasks and not events and not any(items.values()):
        return ""
    return json.dumps(
        {"tasks": tasks, "github_events": events, **items}, indent=2, default=_json_default
    )


async def _save_turn(
    guild_id: str,
    user_id: str,
    role: str,
    content,
    *,
    is_tool_response: bool = False,
    parent_id: int | None = None,
    api_log_id: int | None = None,
    task_id: str | None = None,
    conversation_id: int | None = None,
    guild_pk: int | None = None,
) -> int:
    """Persist one turn to the DB. Returns the new row's id."""
    async with turn_write_session(guild_id, conversation_id, fallback=get_db) as db:
        guild_pk_val = guild_pk if guild_pk is not None else await get_guild_pk(db, guild_id)
        turn = ForemanTurn(
            guild_id=guild_pk_val or 0,
            user_id=user_id,
            role=role,
            content_json=_serialize_content(content),
            is_tool_response=1 if is_tool_response else 0,
            parent_id=parent_id,
            created_at=datetime.now(UTC),
            request_id=api_log_id,
            task_id=task_id,
            conversation_id=conversation_id,
        )
        db.add(turn)
        await db.commit()
        return turn.id or 0


async def _create_api_request_log(
    model: str,
    system_blocks: list,
    messages: list,
    extra: dict,
    task_id: str | None = None,
    guild_id: str | None = None,
    user_id: str | None = None,
    trigger: str | None = None,
    conversation_id: int | None = None,
    foreman_run_id: str | None = None,
    guild_pk: int | None = None,
) -> int:
    """Insert an api_request_log row before making the Anthropic API call.

    Returns the new row's id so it can be updated after the call completes.
    """
    db = await get_db()
    try:
        if guild_pk is None and guild_id:
            guild_pk = await get_guild_pk(db, guild_id)
        log = ApiRequestLog(
            created_at=datetime.now(UTC),
            model=model,
            task_id=task_id,
            guild_id=guild_pk,
            user_id=user_id,
            trigger=trigger,
            conversation_id=conversation_id,
            foreman_run_id=foreman_run_id,
            outcome="pending",
        )
        db.add(log)
        await db.commit()
        if log.id is None:
            raise RuntimeError("api_request_log row has no id after commit")
        # Commit the ID before S3 I/O so no connection is held while archiving.
        payload_cols = await api_audit_store.archive_request(
            guild_pk=guild_pk,
            api_log_id=log.id,
            when=log.created_at,
            system=system_blocks,
            messages=messages,
            extra=extra,
            conversation_id=conversation_id,
        )
        for name, value in payload_cols.items():
            setattr(log, name, value)
        await db.commit()
        return log.id
    finally:
        await db.close()


async def _save_provider_payloads(log_id: int, payloads: dict) -> None:
    if not payloads:
        return
    from sqlalchemy import update as sa_update

    try:
        db = await get_db()
        try:
            log = (
                await db.exec(select(ApiRequestLog).where(col(ApiRequestLog.id) == log_id))
            ).first()
            if log is None:
                return
            values = await api_audit_store.archive_provider_payloads(
                guild_pk=log.guild_id,
                api_log_id=log.id,
                when=log.created_at,
                payloads=payloads,
                request_object_key=log.request_object_key,
            )
            metadata = ProviderCallMetadata.model_validate(payloads.get("metadata") or {})
            values.update(metadata.model_dump(exclude_none=True))
            if log.request_id:
                values.pop("request_id", None)
            if metadata.outcome:
                values["completed_at"] = datetime.now(UTC)
            if not values:
                return
            await db.exec(
                sa_update(ApiRequestLog).where(col(ApiRequestLog.id) == log_id).values(**values)
            )
            await db.commit()
        finally:
            await db.close()
    except Exception:
        logger.exception("Could not save provider audit payloads for request %s", log_id)


async def _complete_api_request_log(
    log_id: int,
    *,
    request_id: str | None,
    response_dict: dict,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    stop_reason: str | None,
) -> None:
    """Update an api_request_log row after the Anthropic API call completes."""
    from sqlalchemy import update as sa_update

    db = await get_db()
    try:
        log = (await db.exec(select(ApiRequestLog).where(col(ApiRequestLog.id) == log_id))).first()
        if log is None:
            return
        payload_cols = await api_audit_store.archive_response(
            guild_pk=log.guild_id,
            api_log_id=log.id,
            when=log.created_at,
            response=response_dict,
            request_object_key=log.request_object_key,
        )
        await db.exec(
            sa_update(ApiRequestLog)
            .where(col(ApiRequestLog.id) == log_id)
            .values(
                request_id=request_id or log.request_id,
                outcome="success",
                **payload_cols,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                stop_reason=stop_reason,
                completed_at=datetime.now(UTC),
            )
        )
        await db.commit()
    finally:
        await db.close()


async def _fetch_pr_status_lines(
    guild_id: str, pr_tasks: list[dict], *, include_lines: bool = True
) -> list[str]:
    """Recover missed PR close webhooks and optionally return a check-in snapshot."""
    if not pr_tasks:
        return []

    from foreman.tools import _PR_URL_RE, _guild_github_token, fetch_pr_status

    lines: list[str] = []
    db = await get_db()
    try:
        guild_pk = await get_guild_pk(db, guild_id)
        await db.commit()
        for t in pr_tasks:
            pr_repo, pr_number = t.get("pr_repo"), t.get("pr_number")
            if not pr_repo or not pr_number:
                m = _PR_URL_RE.match((t.get("pr_url") or "").rstrip("/"))
                if not m:
                    continue
                pr_repo, pr_number = m.group(1), int(m.group(2))

            try:
                creds = await _guild_github_token(
                    guild_id, repo=pr_repo, operation=GithubOperation.READ
                )
                if not creds:
                    continue
                status = await fetch_pr_status(pr_repo, pr_number, creds[0], db=db)
                if guild_pk is not None and (status.get("merged") or status["state"] == "closed"):
                    await finalize_task(
                        db,
                        guild_pk=guild_pk,
                        guild_id=guild_id,
                        task_id=t["id"],
                        completion_reason=(
                            "pr_merged" if status.get("merged") else "pr_closed_unmerged"
                        ),
                    )
            except Exception:
                await db.rollback()
                logger.warning(
                    "guild=%s task=%s failed to fetch PR status for %s#%s",
                    guild_id,
                    t["id"],
                    pr_repo,
                    pr_number,
                    exc_info=True,
                )
                continue

            if not include_lines:
                continue

            checks = status.get("checks") or []
            check_summary = (
                ", ".join(f"{c['name']}={c['conclusion'] or c['status']}" for c in checks)
                if checks
                else "none"
            )
            reviews = status.get("reviews") or []
            review_summary = (
                ", ".join(f"{r['user']}={r['state']}" for r in reviews) if reviews else "none"
            )
            lines.append(
                f"- task {t['id']} PR {pr_repo}#{pr_number} ({t['pr_url']}): "
                f"state={status['state']} merged={status['merged']} "
                f"checks=[{check_summary}] reviews=[{review_summary}]"
            )
    finally:
        await db.close()
    return lines


async def _fetch_devready_issues(guild_id: str, linked_issues: set[tuple[str, int]]) -> list[str]:
    """Pre-fetch unassigned actionable phase issues on the primary repo.

    Runs every periodic-check so the foreman acts on injected data instead of
    calling search_github_issues itself. Best effort: a search failure (rate
    limit, missing token, no primary repo) is logged and skipped. Already-linked
    issues (an existing non-terminal task references them) are filtered out here
    so the foreman only sees genuinely new work.
    """
    from foreman.tools import _gh_api, _gh_api_post, _guild_github_token, _to_thread

    db = await get_db()
    try:
        row = await db.exec(select(col(Guild.primary_repo)).where(col(Guild.slug) == guild_id))
        primary_repo = row.one_or_none()
    finally:
        await db.close()
    if not primary_repo:
        return []
    try:
        creds = await _guild_github_token(
            guild_id, repo=primary_repo, operation=GithubOperation.READ
        )
    except Exception:
        logger.warning(
            "guild=%s ready issue credentials failed on %s", guild_id, primary_repo, exc_info=True
        )
        return []
    if not creds:
        return []
    token, _username = creds

    try:
        write_creds = await _guild_github_token(
            guild_id, repo=primary_repo, operation=GithubOperation.AUTOMATION_WRITE
        )
        if write_creds:
            await _to_thread(ensure_ps_labels, primary_repo, write_creds[0], _gh_api_post)
    except Exception:
        logger.warning(
            "guild=%s ps: label setup failed on %s", guild_id, primary_repo, exc_info=True
        )

    # Merge results across label variants, deduping by issue number.
    seen: dict[int, dict] = {}
    for label in READY_LABELS:
        query = urllib.parse.quote(f'label:"{label}" no:assignee')
        url = (
            f"/search/issues?q={query}+repo:{primary_repo}+state:open"
            "&per_page=10&sort=created&order=desc"
        )
        try:
            data = await _to_thread(_gh_api, url, token)
        except Exception:
            logger.warning(
                "guild=%s devReady search failed for label=%s", guild_id, label, exc_info=True
            )
            continue
        for i in data.get("items", []) if isinstance(data, dict) else data:
            seen.setdefault(i["number"], i)

    lines: list[str] = []
    for num, i in sorted(seen.items()):
        if (primary_repo, num) in linked_issues:
            continue  # an existing non-terminal task already owns this issue
        labels = ", ".join(l["name"] for l in i.get("labels", []))
        lines.append(f"- {primary_repo}#{num}: {i['title']} [labels: {labels}] ({i['html_url']})")
    return lines


async def _sweep_closed_issues(guild_id: str, linked_issues: set[tuple[str, int]]) -> None:
    """Sweep tasks whose linked GitHub issue has closed.

    Called on every periodic-check cycle alongside the PR-status refresh above,
    for every distinct ``(issue_repo, issue_number)`` linked by a non-terminal
    task (backed by the ``ix_tasks_issue_repo_issue_number`` index). This is a
    safety net for the ``issues`` webhook handler in ``routes.webhooks`` — it
    catches issues closed while a webhook delivery was missed — so it acts
    directly via ``finalize_closed_issue`` (no foreman/LLM round-trip needed)
    rather than merely nudging the foreman like the PR-status block does.
    Non-terminal linked tasks are never auto-closed; only legacy phase='issue'
    rows are finalized and already-terminal tasks swept. Best effort: an
    individual GitHub fetch failure is logged and skipped rather than aborting
    the sweep. Also upserts each fetched issue into the ``github_issues`` cache
    (see ``fetch_issue_state``) so a missed webhook doesn't leave the
    tasks/tree UI stale indefinitely.
    """
    if not linked_issues:
        return

    from foreman.tools import _guild_github_token, fetch_issue_state
    from task_lifecycle import finalize_closed_issue  # noqa: PLC0415

    db = await get_db()
    try:
        guild_pk_val = await get_guild_pk(db, guild_id)
        await db.commit()
        for repo, number in sorted(linked_issues):
            try:
                creds = await _guild_github_token(
                    guild_id, repo=repo, operation=GithubOperation.READ
                )
                if not creds:
                    continue
                state = await fetch_issue_state(repo, number, creds[0], db=db)
                if state != "closed":
                    continue

                finalized = await finalize_closed_issue(db, guild_pk_val, guild_id, repo, number)
                if finalized:
                    logger.info(
                        "guild=%s finalized %d task(s) for closed issue %s#%s",
                        guild_id,
                        len(finalized),
                        repo,
                        number,
                    )
            except Exception:
                await db.rollback()
                logger.warning(
                    "guild=%s failed to fetch issue status for %s#%s",
                    guild_id,
                    repo,
                    number,
                    exc_info=True,
                )
                continue

    finally:
        await db.close()


async def _stale_cache_keys(
    db, model: type[GithubIssue] | type[GithubPullRequest], keys: set[tuple[str, int]]
) -> list[tuple[str, int]]:
    """Return the subset of *keys* whose cache row is missing or older than the staleness cutoff.

    A key with no cache row at all counts as stale (it has never been fetched).
    Shared by the issue and PR halves of ``_refresh_stale_github_links`` — the
    two cache tables share the same ``(repo, number)`` shape.
    """
    if not keys:
        return []
    cutoff = datetime.now(UTC) - timedelta(seconds=_GITHUB_CACHE_REFRESH_STALE_SECS)
    result = await db.exec(
        select(col(model.repo), col(model.number), col(model.last_refreshed_at)).where(
            tuple_(col(model.repo), col(model.number)).in_(keys)
        )
    )
    cached_at = {(repo, number): refreshed_at for repo, number, refreshed_at in result.all()}
    return sorted(k for k in keys if cached_at.get(k, cutoff) <= cutoff)


async def _refresh_stale_github_links(guild_id: str) -> None:
    """Refresh the github_issues/github_pull_requests cache for every linked task, terminal included.

    ``_sweep_closed_issues`` and ``_fetch_pr_status_lines`` above only refresh
    issues/PRs linked by *non-terminal* tasks, since those feed the foreman's
    own periodic-check narration. But the tasks/tree view renders every live
    task regardless of state — once a task's issue/PR closes and its last task
    goes terminal, those two sweeps stop looking at it and the cached status
    goes stale forever. This sweep scans every distinct issue/PR reference on
    live tasks (any state) and refetches cache rows older than
    ``_GITHUB_CACHE_REFRESH_STALE_SECS`` (or never fetched), independent of
    task state. Best effort: an individual fetch failure is logged and
    skipped rather than aborting the sweep.
    """
    from foreman.tools import _PR_URL_RE, _guild_github_token, fetch_issue_state, fetch_pr_status

    db = await get_db()
    try:
        guild_pk_val = await get_guild_pk(db, guild_id)
        result = await db.exec(
            select(
                col(Task.issue_repo),
                col(Task.issue_number),
                col(Task.pr_repo),
                col(Task.pr_number),
                col(Task.pr_url),
            ).where(col(Task.guild_id) == guild_pk_val, col(Task.finished_at).is_(None))
        )
        rows = result.all()

        issue_keys = {
            (r.issue_repo, r.issue_number) for r in rows if r.issue_repo and r.issue_number
        }
        pr_keys: set[tuple[str, int]] = set()
        for r in rows:
            if r.pr_repo and r.pr_number:
                pr_keys.add((r.pr_repo, r.pr_number))
            elif r.pr_url:
                m = _PR_URL_RE.match(r.pr_url.rstrip("/"))
                if m:
                    pr_keys.add((m.group(1), int(m.group(2))))

        stale_issues = await _stale_cache_keys(db, GithubIssue, issue_keys)
        stale_prs = await _stale_cache_keys(db, GithubPullRequest, pr_keys)
        if not stale_issues and not stale_prs:
            return
        await db.commit()

        logger.debug(
            "guild=%s _refresh_stale_github_links: refreshing %d issue(s), %d PR(s)",
            guild_id,
            len(stale_issues),
            len(stale_prs),
        )

        for repo, number in stale_issues:
            try:
                creds = await _guild_github_token(
                    guild_id, repo=repo, operation=GithubOperation.READ
                )
                if not creds:
                    continue
                await fetch_issue_state(repo, number, creds[0], db=db)
            except Exception:
                await db.rollback()
                logger.warning(
                    "guild=%s failed to refresh cached issue status for %s#%s",
                    guild_id,
                    repo,
                    number,
                    exc_info=True,
                )

        for repo, number in stale_prs:
            try:
                creds = await _guild_github_token(
                    guild_id, repo=repo, operation=GithubOperation.READ
                )
                if not creds:
                    continue
                await fetch_pr_status(repo, number, creds[0], db=db)
            except Exception:
                await db.rollback()
                logger.warning(
                    "guild=%s failed to refresh cached PR status for %s#%s",
                    guild_id,
                    repo,
                    number,
                    exc_info=True,
                )
    finally:
        await db.close()


async def _dispatch_due_poll() -> bool:
    from foreman.poll_schedule import CLAIM_SECONDS, claim_due, finish_poll

    claimed = await claim_due(_POLL_INSTANCE_ID)
    if claimed is None:
        return False
    schedule, guild_id = claimed
    interval = min(schedule.backoff_seconds * 2, POLL_MAX_SECS)
    try:
        # Stop work before the lease can expire and another backend can take over.
        async with asyncio.timeout(CLAIM_SECONDS - 30):
            interval = await _poll_loop_once(guild_id, schedule.backoff_seconds)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("guild=%s poll failed", guild_id)
    next_run = await finish_poll(schedule, interval)
    if next_run is not None:
        await broadcast_msg(
            guild_id,
            ForemanPollStatusMsg(
                nextCheckIn=max(0, (next_run - datetime.now(UTC)).total_seconds())
            ),
        )
    return True


async def _dispatch_due_check_ins() -> None:
    while target := await claim_due_check_in():
        guild_id, user_id, conversation_id = target
        spawn(
            run_foreman_ai(
                guild_id,
                "[conversation-check-in] Revisit what you were waiting for in this conversation. "
                "If another check is useful, schedule it explicitly. "
                f"If there is no meaningful update for the user, reply exactly {NO_CHANGE}.",
                user_id=user_id,
                trigger=CHECK_IN_TRIGGER,
                conversation_id=conversation_id,
            ),
            name=f"foreman.check-in:{conversation_id}",
        )


async def _check_in_loop() -> None:
    while True:
        try:
            await _dispatch_due_check_ins()
        except Exception:
            logger.exception("Foreman check-in dispatcher failed")
        await asyncio.sleep(5)


async def _poll_loop() -> None:
    """Recover persisted timers immediately, then dispatch due guilds."""
    from foreman.poll_schedule import ensure_schedule

    seeded = False
    while True:
        try:
            if not seeded:
                await ensure_schedule(None, POLL_MIN_SECS)
                seeded = True
            while await _dispatch_due_poll():
                pass
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Foreman poll dispatcher failed")
        await asyncio.sleep(5)


async def _conversation_naming_candidates(guild_id: str) -> list[dict]:
    db = await get_db()
    try:
        guild_pk = await get_guild_pk(db, guild_id)
        conversations = (
            await db.exec(
                select(Conversation).where(
                    col(Conversation.guild_id) == guild_pk,
                    col(Conversation.status) == "active",
                )
            )
        ).all()
        return [
            {"conversation_id": c.id, "name": c.name}
            for c in conversations
            if c.name and (len(c.name) > 48 or c.name.endswith(("…", "...")))
        ]
    finally:
        await db.close()


async def _poll_loop_once(guild_id: str, interval: float) -> float:
    """Run guild maintenance and dispatch a check; return the next durable backoff."""
    # Reload config each cycle so guild owners see changes without restarting.
    cfg = await _load_foreman_config(guild_id)
    poll_max = int(cfg.get("poll_max_interval", POLL_MAX_SECS))

    db = await get_db()
    try:
        guild_pk_val = await get_guild_pk(db, guild_id)
        result = await db.exec(
            select(
                col(Task.id),
                col(Task.state),
                col(Task.name),
                col(Task.pr_url),
                col(Task.pr_number),
                col(Task.pr_repo),
                col(Task.phase),
                col(Task.issue_repo),
                col(Task.issue_number),
            ).where(
                col(Task.guild_id) == guild_pk_val,
                ~col(Task.state).in_(list(TERMINAL_STATES)),
                col(Task.finished_at).is_(None),
            )
        )
        active_tasks = [dict(r._mapping) for r in result.all()]

        # Legacy terminal tasks without a timestamp still rely on the issue-close
        # sweep if the webhook is missed.
        # ponytail: re-polls each such open issue every cycle; add a
        # per-issue cooldown if the GitHub API budget bites.
        kept_alive_result = await db.exec(
            select(col(Task.issue_repo), col(Task.issue_number))
            .where(
                col(Task.guild_id) == guild_pk_val,
                col(Task.state).in_(list(TERMINAL_STATES)),
                col(Task.finished_at).is_(None),
                col(Task.issue_number).is_not(None),
            )
            .distinct()
        )
        kept_alive_issues = {(r[0], r[1]) for r in kept_alive_result.all() if r[0] and r[1]}

        # Opportunistically refresh the model catalog while we have a DB
        # session open. The function is a no-op when the catalog is fresh.
        from util.models_dev import refresh_model_catalog_if_stale as _refresh_catalog

        refreshed = await _refresh_catalog(db)
        if refreshed:
            await db.commit()
    finally:
        await db.close()

    n = len(active_tasks)
    next_interval = min(interval * 2, poll_max)
    logger.debug(
        "guild=%s polling %d active tasks, next check in %.0fm",
        guild_id,
        n,
        next_interval / 60,
    )

    linked_issues = {
        (t["issue_repo"], t["issue_number"])
        for t in active_tasks
        if t.get("issue_repo") and t.get("issue_number")
    } | kept_alive_issues
    # Sweep whenever any linked issue exists — kept-alive done tasks need
    # it even when there are no non-terminal tasks left on the board.
    if linked_issues:
        await _sweep_closed_issues(guild_id, linked_issues)

    # Independent of active_tasks/linked_issues above: refreshes the
    # github_issues/github_pull_requests cache for *every* live task's
    # linked issue/PR (terminal included), so the tasks/tree view never
    # shows indefinitely-stale status just because its tasks finished.
    await _refresh_stale_github_links(guild_id)

    await _fetch_pr_status_lines(
        guild_id,
        [t for t in active_tasks if t.get("pr_url") or t.get("pr_number")],
        include_lines=False,
    )
    msg = "[periodic-check] Guild maintenance: only act on ready issues or title fixes below."

    # Pre-fetched devReady issues ready for pickup (see prompt "Periodic
    # ps:ready issue pickup"). Injecting them here saves the foreman a
    # search_github_issues round-trip and guarantees the sweep runs.
    devready_lines = await _fetch_devready_issues(guild_id, linked_issues)
    if devready_lines:
        msg += (
            "\n\nUnassigned ps:ready issues ready for pickup (fetched this "
            "cycle, already deduped against active tasks):\n"
            + "\n".join(devready_lines)
            + "\nFor each, call claim_github_issue then create_task + assign_task "
            "(passing issue_number and issue_repo on both). For ps:needsPlan, write "
            "a plan only (phase='plan'); for ps:needsReview, review the work "
            "(phase='review'); for ps:ready or a legacy devReady alias, implement "
            "the issue (phase='execute'). Set phase on both task calls. Skip any already "
            "assigned to someone else."
        )

    naming_candidates = await _conversation_naming_candidates(guild_id)
    if naming_candidates:
        msg += (
            "\n\nConversations needing short titles:\n"
            + json.dumps(naming_candidates)
            + "\nUse rename_conversation to give each a specific 3–6 word title "
            "(at most 48 characters), preserving its topic. Do not narrate these renames."
        )

    # Routine task-status LLM calls are opt-in per conversation. Guild-wide ready
    # issue pickup and title cleanup still run independently.
    if devready_lines or naming_candidates:
        # periodic-check is never a human-originated event (see
        # foreman.classify.is_human_event), so it never needs
        # foreman.triggers.trigger_foreman's thread-ensure side effect —
        # call run_foreman_ai directly instead of routing through the
        # trigger dispatcher, which lives in foreman.triggers and imports
        # run_foreman_ai from this module; importing it back here would
        # recreate a circular import.
        spawn(
            run_foreman_ai(guild_id, msg, trigger="periodic-check"),
            name=f"foreman.poll:{guild_id}",
        )
    else:
        logger.debug(
            "guild=%s periodic-check: no ready issues or titles to shorten",
            guild_id,
        )

    return next_interval


def ensure_poll_loop(guild_id: str) -> None:
    """Persist a missing guild schedule without changing an existing backoff."""
    spawn(_persist_poll_schedule(guild_id), name=f"foreman.poll-ensure:{guild_id}")


def reset_foreman_poll(guild_id: str) -> None:
    """Persist a timer reset only after recent activity, unless a run is in flight."""
    # Debounce: any in-flight run for this guild (regardless of user_id) means we
    # skip the reset entirely.  The run was already dispatched; another timer reset
    # would be wasteful and could mask the first run's backoff contribution.
    in_flight = any(k[0] == guild_id and state.busy for k, state in _guild_locks.items())
    if in_flight:
        logger.debug("guild=%s reset_foreman_poll: run in-flight, skipping timer reset", guild_id)
        return

    spawn(
        _persist_poll_schedule(guild_id, reset=_guild_active_recently(guild_id)),
        name=f"foreman.poll-reset:{guild_id}",
    )


async def _persist_poll_schedule(guild_id: str, *, reset: bool = False) -> None:
    from foreman.poll_schedule import ensure_schedule

    await ensure_schedule(guild_id, POLL_MIN_SECS, reset=reset)
    if reset:
        await broadcast_msg(guild_id, ForemanPollStatusMsg(nextCheckIn=POLL_MIN_SECS))


async def _fetch_online_workers(db, guild_id: str) -> list[dict]:
    """Return online workers for the Foreman, with their active agent count and summary.

    Offline workers can't accept task assignments, so they are excluded.
    Each row's ``agents`` field is a comma-separated ``agentId:state`` string
    (empty string when a worker has no non-offline agents).
    """
    guild_pk_val = await get_guild_pk(db, guild_id)
    result = await db.exec(
        select(
            col(Worker.id),
            col(Worker.repos),
            col(Worker.tools),
            col(Worker.org),
            col(Worker.state).label("worker_state"),
            func.count(col(Agent.id)).label("agent_count"),
            func.string_agg(col(Agent.id) + ":" + col(Agent.state), ",").label("agents"),
        )
        .outerjoin(
            Agent, (col(Agent.worker_id) == col(Worker.id)) & (col(Agent.state) != "offline")
        )
        .where(col(Worker.guild_id) == guild_pk_val, col(Worker.state) == "online")
        .group_by(col(Worker.id))
    )
    return [dict(r._mapping) for r in result.all()]


async def run_foreman_ai(
    guild_id: str,
    human_message: str,
    extra_context: str = "",
    user_id: str | None = None,
    task_id: str | None = None,
    *,
    is_human: bool = False,
    reply_channel_id: str | None = None,
    trigger: str | None = None,
    conversation_id: int | None = None,
) -> None:
    """Serialise per-context and delegate to ``_run_foreman_ai``.

    With default-off ``FOREMAN_SCOPE_ROUTING_ENABLED``, validate and pin the
    conversation/guild scope before locking. Actor identity remains separate.
    The legacy behavior below remains the default until rollout gates are met.

    ``conversation_id``, when given, pins the run to that exact
    :class:`Conversation` instead of letting ``_run_foreman_ai`` resolve one
    from *task_id*/*user_id* (see ``foreman.conversation_service.resolve_conversation_id``).
    Used by the conversation-scoped message endpoint (#1297), where the caller
    already knows precisely which conversation the message belongs to — a
    (guild, user) pair can have more than one ``Conversation`` (#1296), so
    falling back to "the user's most recent conversation" would be wrong here.

    Uses the ``busy`` flag on the ``_GuildRunLock`` stored in ``_guild_locks``.
    If a run is already in progress, GitHub webhook batches, worker lifecycle
    events, scheduled check-ins, and human invocations are queued. Other automated snapshots
    (periodic-check, task review escalations) are dropped; the poll loop
    re-triggers on the next tick.
    Dropping is preferred over queuing for these to avoid unbounded build-up
    of stale automated snapshots.

    Human-originated invocations (``is_human=True`` — Discord/web UI chat,
    user-requested follow-ups), GitHub batches, and worker availability events
    use the bounded FIFO rather than being discarded when busy. Worker events
    pin each target conversation, including those sharing the same owner.
    They are appended to ``_human_queues`` and drained in order once
    the in-flight run for that key finishes, before the slot is freed.

    Every run — whether or not it carries a ``task_id`` — keys its lock on
    ``(guild_id, user_id)``: the conversation is the Foreman context, and
    ``task_id`` is metadata about a referenced work item, not a separate
    context boundary (issue #1200). This also means a task-triggered event and
    that task owner's own chat naturally serialise against each other instead
    of racing on independent locks.

    See ``_GuildRunLock`` for why the busy-check and claim below are atomic.
    """
    # When user_id is None (system-triggered/poll runs), all such invocations
    # within the same guild share key (guild_id, None) and serialize against
    # each other.  This is intentional — system runs are per-guild work and
    # should not overlap with themselves.
    if _foreman_shutting_down:
        logger.info("guild=%s dropping Foreman invocation during shutdown", guild_id)
        return
    execution_scope = None
    if scope_routing_enabled():
        execution_scope = await resolve_execution_scope(
            guild_id,
            conversation_id=conversation_id,
            task_id=task_id,
            user_id=user_id,
            is_human=is_human,
            trigger=trigger,
        )
        conversation_id = execution_scope.conversation_id
    # Scope validation can suspend while shutdown closes admission.
    if _foreman_shutting_down:
        return
    lock_key = execution_scope.lock_key if execution_scope else (guild_id, user_id)
    state = _guild_locks.setdefault(lock_key, _GuildRunLock())
    if state.busy:
        if trigger == CHECK_IN_TRIGGER and len(_human_queues.get(lock_key, ())) >= _HUMAN_QUEUE_MAX:
            logger.info(
                "guild=%s key=%s queue full; skipping scheduled check-in", guild_id, lock_key[1]
            )
            return
        if (
            execution_scope is not None
            and trigger != "periodic-check"
            and len(_human_queues.get(lock_key, ())) >= _HUMAN_QUEUE_MAX
            and not _reconstructible_queued_event(lock_key, is_human)
        ):
            await _notify_queued_turn_failure(
                lock_key,
                _QueuedHumanTurn(
                    guild_id,
                    human_message,
                    extra_context,
                    user_id,
                    task_id,
                    datetime.now(UTC).isoformat(),
                    reply_channel_id,
                    trigger,
                    conversation_id,
                    execution_scope,
                    is_human,
                ),
                ValueError("Foreman scope queue is full; retry the request"),
            )
            return
        if (
            (execution_scope is not None and trigger != "periodic-check")
            or is_human
            or trigger
            in {
                "github-event",
                "github-event-observer",
                "worker-online",
                "worker-offline",
                CHECK_IN_TRIGGER,
            }
        ):
            _enqueue_human_turn(
                lock_key,
                guild_id,
                human_message,
                extra_context,
                user_id,
                task_id,
                reply_channel_id,
                trigger=trigger,
                conversation_id=conversation_id,
                execution_scope=execution_scope,
                is_human=is_human,
            )
        else:
            logger.info(
                "guild=%s key=%s run_foreman_ai: dropping concurrent invocation (already running)",
                guild_id,
                lock_key[1],
            )
        return
    state.busy = True
    task = asyncio.current_task()
    assert task is not None
    completion = asyncio.get_running_loop().create_future()
    _active_foreman_runs[completion] = task
    try:
        await _run_foreman_ai(
            guild_id,
            human_message,
            extra_context,
            user_id,
            task_id=task_id,
            reply_channel_id=reply_channel_id,
            trigger=trigger,
            conversation_id=conversation_id,
            **(
                {"execution_scope": execution_scope, "is_human": is_human}
                if execution_scope
                else {}
            ),
        )
    except Exception:
        # Context-loading errors must not strand human messages behind a released lock.
        await _drain_human_queue(lock_key)
        raise
    else:
        # Drain any human messages that queued up while this turn ran, before
        # going idle — each drained turn can itself queue further messages, so
        # loop until the queue for this key is empty.
        await _drain_human_queue(lock_key)
    finally:
        state.busy = False
        _guild_locks.pop(lock_key, None)
        _active_foreman_runs.pop(completion)
        completion.set_result(None)


def _reconstructible_queued_event(lock_key: RunLockKey, is_human: bool) -> _QueuedHumanTurn | None:
    if is_human:
        return next(
            (
                turn
                for turn in _human_queues.get(lock_key, ())
                if turn.trigger
                in {"worker-online", "worker-offline", "github-event-observer", CHECK_IN_TRIGGER}
            ),
            None,
        )
    return None


def _enqueue_human_turn(
    lock_key: RunLockKey,
    guild_id: str,
    human_message: str,
    extra_context: str,
    user_id: str | None,
    task_id: str | None,
    reply_channel_id: str | None = None,
    trigger: str | None = None,
    conversation_id: int | None = None,
    execution_scope: ExecutionScope | None = None,
    is_human: bool = False,
) -> None:
    """Append a message to the busy queue for *lock_key*, bounded and FIFO.

    Scoped queues coalesce reconstructible notices for human input, otherwise
    reject overflow without evicting work signals or humans. Legacy queues keep
    their existing oldest-automated-first (then oldest-human) eviction policy.
    """
    queue = _human_queues.setdefault(lock_key, deque())
    if len(queue) >= _HUMAN_QUEUE_MAX:
        if execution_scope is not None:
            dropped = _reconstructible_queued_event(lock_key, is_human)
            if dropped is None:
                raise ValueError("Foreman scope queue is full; retry the request")
            queue.remove(dropped)
            logger.info(
                "guild=%s coalescing reconstructible %s for human input", guild_id, dropped.trigger
            )
        elif not _evict_legacy_queued_turn(lock_key, queue, guild_id, trigger):
            return
    queue.append(
        _QueuedHumanTurn(
            guild_id=guild_id,
            human_message=human_message,
            extra_context=extra_context,
            user_id=user_id,
            task_id=task_id,
            queued_at=datetime.now(UTC).isoformat(),
            reply_channel_id=reply_channel_id,
            trigger=trigger,
            conversation_id=conversation_id,
            execution_scope=execution_scope,
            is_human=is_human,
        )
    )
    logger.info(
        "guild=%s key=%s run_foreman_ai: foreman busy, queued human message (queue_len=%d)",
        guild_id,
        lock_key[1],
        len(queue),
    )


def _evict_legacy_queued_turn(lock_key, queue, guild_id, trigger) -> bool:
    dropped = next(
        (
            turn
            for turn in queue
            if turn.trigger
            in {
                "github-event",
                "github-event-observer",
                "worker-online",
                "worker-offline",
                CHECK_IN_TRIGGER,
            }
        ),
        None,
    )
    if dropped is not None:
        queue.remove(dropped)
    elif trigger in {
        "github-event",
        "github-event-observer",
        "worker-online",
        "worker-offline",
    }:
        logger.warning(
            "guild=%s key=%s queue full of human input; dropping incoming automated event",
            guild_id,
            lock_key[1],
        )
        return False
    else:
        dropped = queue.popleft()
    logger.warning(
        "guild=%s key=%s human message queue full (max=%d); dropping oldest "
        "queued message (queued_at=%s)",
        guild_id,
        lock_key[1],
        _HUMAN_QUEUE_MAX,
        dropped.queued_at,
    )
    return True


async def _drain_human_queue(lock_key: RunLockKey) -> None:
    """Process every human message queued for *lock_key*, in FIFO order.

    Called while the caller still holds the lock for *lock_key*, so queued
    turns run back-to-back without an automated trigger (periodic-check,
    github-event) sneaking in between them.

    Each pass snapshots the current queue by swapping in a fresh deque before
    processing it, rather than popping from the live deque while iterating.
    Messages enqueued by ``_enqueue_human_turn`` while a snapshot is being
    processed (e.g. because a queued turn's own side effects send another
    human message) land in the new deque and are left for the next pass, so
    the drain never consumes a message that arrived after this pass started.
    """
    while not _foreman_shutting_down:
        queue = _human_queues.get(lock_key)
        if not queue:
            return
        pending = queue
        _human_queues[lock_key] = deque()
        while pending and not _foreman_shutting_down:
            turn = pending.popleft()
            logger.info(
                "guild=%s key=%s draining queued human message (queued_at=%s, remaining=%d)",
                turn.guild_id,
                lock_key[1],
                turn.queued_at,
                len(pending),
            )
            annotated_message = (
                f"[queued at {turn.queued_at} while Foreman was busy]\n{turn.human_message}"
            )
            try:
                await _run_foreman_ai(
                    turn.guild_id,
                    annotated_message,
                    turn.extra_context,
                    turn.user_id,
                    task_id=turn.task_id,
                    reply_channel_id=turn.reply_channel_id,
                    trigger=turn.trigger,
                    conversation_id=turn.conversation_id,
                    **(
                        {"execution_scope": turn.execution_scope, "is_human": turn.is_human}
                        if turn.execution_scope
                        else {}
                    ),
                )
            except Exception as exc:
                logger.exception(
                    "guild=%s key=%s error processing queued human message",
                    turn.guild_id,
                    lock_key[1],
                )
                await _notify_queued_turn_failure(lock_key, turn, exc)
        if not _human_queues.get(lock_key):
            _human_queues.pop(lock_key, None)
            return


async def _notify_queued_turn_failure(
    lock_key: RunLockKey, turn: "_QueuedHumanTurn", exc: Exception
) -> None:
    """Best-effort error reply to the human whose queued message failed to process.

    ``_drain_human_queue`` swallows exceptions from ``_run_foreman_ai`` so one
    bad queued turn doesn't abort the rest of the drain; without this, the
    human whose message failed would see no reply at all. Routed through a
    one-shot ``TurnJournal`` so it reaches both the WS chat stream and, when
    the queued turn concerned a task, that task's Discord thread. Failures
    here are only logged — a broken notification path must not crash the drain.
    """
    try:
        db = await get_db()
        try:
            guild_pk_val = await get_guild_pk(db, turn.guild_id)
            conversation_id = turn.conversation_id
            if (
                conversation_id is None
                and guild_pk_val is not None
                and turn.execution_scope is None
            ):
                conversation_id = await resolve_conversation_id(
                    db, guild_pk_val, task_id=turn.task_id, user_id=turn.user_id
                )
                await db.commit()
        finally:
            await db.close()
        journal = TurnJournal(
            guild_id=turn.guild_id,
            guild_pk=guild_pk_val,
            user_id=turn.user_id,
            reply=ForemanReply(
                guild_id=turn.guild_id,
                user_id=(
                    None if turn.execution_scope and conversation_id is None else turn.user_id
                ),
                task_id=turn.task_id,
                discord_task_id=turn.task_id,
                discord_channel_id=turn.reply_channel_id,
                conversation_id=conversation_id,
            ),
            events=RealEvents(),
            scheduler=RealScheduler(),
            clock=SystemClock(),
        )
        await journal.text(f"Sorry, something went wrong processing your message: {exc}")
    except Exception:
        logger.exception(
            "guild=%s key=%s failed to send error feedback for queued human message",
            turn.guild_id,
            lock_key[1],
        )


async def _run_foreman_ai(
    guild_id: str,
    human_message: str,
    extra_context: str = "",
    user_id: str | None = None,
    task_id: str | None = None,
    *,
    reply_channel_id: str | None = None,
    trigger: str | None = None,
    conversation_id: int | None = None,
    execution_scope: ExecutionScope | None = None,
    is_human: bool = False,
):
    """Process a human message (or system escalation) through the Claude foreman AI.

    Conversation runs load only their attached tasks and their own history.
    Periodic checks inspect the guild-wide board without resolving or replaying
    a human conversation. ``task_id`` identifies the work item this turn concerns.

    ``conversation_id``, when given, pins the run to that exact conversation
    instead of resolving one from *task_id*/*user_id* below — see
    ``run_foreman_ai``'s docstring for why an explicit id is sometimes needed.

    Builds this run's ports/collaborators here (context assembly — workers/
    tasks/thread lookups, prompt rendering — stays plain DB reads) and
    delegates the round loop itself to ``ForemanRun`` (see ``foreman.run``).
    """
    if execution_scope is not None:
        checked_scope = await resolve_execution_scope(
            guild_id,
            conversation_id=execution_scope.conversation_id,
            task_id=task_id,
            user_id=user_id,
            is_human=is_human,
            trigger=trigger,
        )
        if checked_scope != execution_scope:
            raise ValueError("Foreman execution scope changed while queued")
        conversation_id = execution_scope.conversation_id
    proxy_available = has_foreman_proxy(guild_id)
    if not HAS_ANTHROPIC and not proxy_available:
        now = datetime.now(UTC).isoformat()
        await broadcast_msg(
            guild_id,
            ChatMsg(
                from_="foreman",
                to="user",
                content="Foreman AI offline (install `anthropic` package or connect a foreman proxy).",
                createdAt=now,
                **(
                    {"conversationId": conversation_id, "taskId": task_id}
                    if execution_scope
                    else {}
                ),
            ),
        )
        return

    automated = trigger is not None and not is_human_event(trigger)
    guild_thread_id: int | None = None
    uses_fallback_user = not user_id and execution_scope is None
    if uses_fallback_user:
        user_id = await _get_guild_user_id(guild_id) or guild_id

    # Load per-guild foreman config; fall back to env-var defaults for any unset field.
    guild_cfg = await _load_foreman_config(guild_id)
    cfg_system_prompt_suffix: str | None = guild_cfg.get("system_prompt_suffix")
    cfg_max_rounds: int = int(guild_cfg.get("max_rounds", MAX_FOREMAN_ROUNDS))

    # Build live context for the system prompt. This session only lives for
    # the duration of these reads — ForemanRun's journal/history collaborators
    # (below) each manage their own short-lived sessions for every write.
    db = await get_db()
    try:
        guild_result = await db.exec(
            select(col(Guild.name), col(Guild.primary_repo)).where(col(Guild.slug) == guild_id)
        )
        guild_row = guild_result.one_or_none()
        primary_repo = guild_row.primary_repo if guild_row else None

        worker_rows = await _fetch_online_workers(db, guild_id)
        guild_pk_val = await get_guild_pk(db, guild_id)
        if guild_pk_val is None:
            raise ValueError(f"Guild not found: {guild_id}")
        # Maintenance has no conversation; all other runs resolve their scope first.
        if trigger == CHECK_IN_TRIGGER:
            if conversation_id is None:
                return
            conversation = await db.get(Conversation, conversation_id)
            if (
                conversation is None
                or conversation.guild_id != guild_pk_val
                or conversation.status != "active"
                or conversation.next_check_at is not None
            ):
                return
        elif execution_scope is not None:
            conversation_id = execution_scope.conversation_id
        elif trigger == "periodic-check" or (
            automated and task_id is None and conversation_id is None
        ):
            conversation_id = None
        elif conversation_id is None:
            conversation_id = await resolve_conversation_id(
                db, guild_pk_val, task_id=task_id, user_id=user_id
            )
            await db.commit()
        # Guild-wide automated runs keep the guild-wide board (conversation_id
        # None) but post their narration to the one shared Guild conversation,
        # instead of the guild owner's latest conversation.
        if conversation_id is None and execution_scope is None and automated:
            guild_thread_id = (await get_or_create_guild_conversation(db, guild_pk_val)).id
            await db.commit()

        task_result = await db.exec(
            select(
                col(Task.id),
                col(Task.worker_id),
                col(Task.name),
                col(Task.description),
                col(Task.state),
                col(Task.phase),
                col(Task.issue_repo),
                col(Task.branch),
                col(Task.pr_url),
                col(Task.pr_repo),
                col(Task.pr_number),
                col(Task.finished_at),
            )
            .where(
                col(Task.guild_id) == guild_pk_val,
                col(Task.finished_at).is_(None),
                task_in_conversation(conversation_id) if conversation_id is not None else True,
            )
            .order_by(col(Task.created_at).desc())
        )
        task_rows = [
            {**dict(r._mapping), "description": dict(r._mapping).get("description") or ""}
            for r in task_result.all()
        ]

        # Everything else this conversation owns — its tasks and GitHub
        # events — so the run sees the whole work item, not just its turns.
        conversation_block = await _load_conversation_context(db, conversation_id)
    finally:
        await db.close()

    try:
        if trigger == CHECK_IN_TRIGGER:
            pr_status_lines = await _fetch_pr_status_lines(
                guild_id,
                [
                    t
                    for t in task_rows
                    if (t.get("pr_url") or t.get("pr_number")) and t["state"] not in TERMINAL_STATES
                ],
            )
            if pr_status_lines:
                extra_context += "\n\nFresh GitHub PR status:\n" + "\n".join(pr_status_lines)
        workers_block = json.dumps(
            [
                {
                    "id": r["id"],
                    "state": r["worker_state"] or "idle",
                    "repos": json.loads(r["repos"] or "[]"),
                    **({"org": r["org"]} if r.get("org") else {}),
                    "agent_count": r["agent_count"] or 0,
                    "tools": json.loads(r["tools"] or "[]"),
                }
                for r in worker_rows
            ],
            indent=2,
            default=_json_default,
        )
        cutoff_ts = datetime.now(UTC).timestamp() - _24H_SECS
        summarized_tasks = [
            s for row in task_rows if (s := _summarize_task(row, cutoff_ts)) is not None
        ]
        tasks_block = json.dumps(summarized_tasks, indent=2, default=_json_default)
        system_blocks = build_system_blocks(
            primary_repo=primary_repo, system_prompt_suffix=cfg_system_prompt_suffix
        )
        state_preamble = build_state_preamble(
            workers_block, tasks_block, extra_context, conversation_block
        )
        # Legacy single-string render — persisted for audit only, not sent to the API.
        audit_system = build_system_prompt(
            workers_block,
            tasks_block,
            extra_context,
            primary_repo=primary_repo,
            system_prompt_suffix=cfg_system_prompt_suffix,
            conversation_block=conversation_block,
        )

        logger.info(
            "guild=%s run_foreman_ai: workers=%d tasks_in_context=%d "
            "system_chars=%d state_chars=%d extra_context_chars=%d "
            "conversation=%s conversation_chars=%d",
            guild_id,
            len(worker_rows),
            len(summarized_tasks),
            len(system_blocks[0]["text"]),
            len(state_preamble),
            len(extra_context),
            conversation_id,
            len(conversation_block),
        )
        logger.debug("guild=%s workers_block: %s", guild_id, workers_block)
        # logger.debug("guild=%s tasks_block: %s", guild_id, tasks_block)

        # Resolve the client/provider/model before building the client (and
        # before any task is dispatched) so a stale guild config — saved before
        # the #817 fix added save-time validation, with no model or a
        # placeholder ARN — fails here with a clear error instead of surfacing
        # deep inside the API call.
        client, effective_provider, foreman_model = await resolve_foreman_client(
            guild_id, guild_cfg
        )

        run = ForemanRun(
            RunConfig(
                guild_id=guild_id,
                user_id=user_id,
                task_id=task_id,
                trigger=trigger,
                max_rounds=cfg_max_rounds,
                conversation_id=conversation_id,
                guild_scope=execution_scope is not None and conversation_id is None,
                uses_fallback_user=uses_fallback_user,
                stateless_history=guild_thread_id is not None,
            ),
            llm=RealLLM(
                guild_id=guild_id,
                task_id=task_id,
                user_id=user_id,
                trigger=trigger,
                client=client,
                provider=effective_provider,
                model=foreman_model,
                conversation_id=conversation_id,
                guild_pk=guild_pk_val,
            ),
            tools=RealToolExecutor(),
            journal=TurnJournal(
                guild_id=guild_id,
                guild_pk=guild_pk_val,
                user_id=user_id,
                reply=ForemanReply(
                    guild_id=guild_id,
                    user_id=None
                    if guild_thread_id or (execution_scope and conversation_id is None)
                    else user_id,
                    task_id=task_id,
                    discord_task_id=task_id,
                    discord_channel_id=reply_channel_id,
                    conversation_id=guild_thread_id or conversation_id,
                    automated=automated,
                ),
                events=RealEvents(),
                scheduler=RealScheduler(),
                clock=SystemClock(),
            ),
            history=ConversationHistory(),
            run_guard=conversation_run_guard(guild_id, conversation_id),
        )
        await run.execute(
            human_message,
            system_blocks=system_blocks,
            state_preamble=state_preamble,
            audit_system=audit_system,
        )

    except Exception as exc:
        now = datetime.now(UTC).isoformat()
        await broadcast_msg(
            guild_id,
            ChatMsg(
                from_="foreman",
                to="user",
                content=f"Foreman error: {exc}",
                createdAt=now,
                **(
                    {"conversationId": conversation_id, "taskId": task_id}
                    if execution_scope
                    else {}
                ),
            ),
        )


async def clear_foreman_history(guild_id: str, user_id: str) -> int:
    """Delete this guild+user's turns and affected derived memory. Return turns removed."""
    db = await get_db()
    try:
        guild_pk_val = await get_guild_pk(db, guild_id)
        # DELETE's ROW EXCLUSIVE lock excludes checkpoint snapshots/publications until commit.
        removed = (
            await db.exec(
                delete(ForemanTurn)
                .where(
                    col(ForemanTurn.guild_id) == guild_pk_val,
                    col(ForemanTurn.user_id) == user_id,
                )
                .returning(col(ForemanTurn.conversation_id))
            )
        ).all()
        conversation_ids = {row[0] for row in removed if row[0] is not None}
        if conversation_ids:
            # Shared conversations may contain this user's turns without being owned by them.
            await db.exec(
                delete(ForemanCheckpoint).where(
                    col(ForemanCheckpoint.guild_id) == guild_pk_val,
                    col(ForemanCheckpoint.conversation_id).in_(conversation_ids),
                )
            )
        await db.commit()
        return len(removed)
    finally:
        await db.close()


async def clear_conversation_history(guild_id: str, conversation_id: int) -> int:
    """Delete one conversation's turns (every user's) and its checkpoints. Return turns removed."""
    db = await get_db()
    try:
        guild_pk_val = await get_guild_pk(db, guild_id)
        removed = (
            await db.exec(
                delete(ForemanTurn)
                .where(
                    col(ForemanTurn.guild_id) == guild_pk_val,
                    col(ForemanTurn.conversation_id) == conversation_id,
                )
                .returning(col(ForemanTurn.id))
            )
        ).all()
        await db.exec(
            delete(ForemanCheckpoint).where(
                col(ForemanCheckpoint.guild_id) == guild_pk_val,
                col(ForemanCheckpoint.conversation_id) == conversation_id,
            )
        )
        await db.commit()
        return len(removed)
    finally:
        await db.close()


async def get_foreman_history(
    guild_id: str, user_id: str, conversation_id: int | None = None
) -> dict:
    """Return stored turns structured for the debug view.

    Thin compatibility wrapper over ``ConversationHistory.load_for_debug`` —
    the same turn-loading implementation ``_load_history`` uses above, so
    the debug pane and the real LLM call can never drift apart (issue #1241).
    Scoped by ``conversation_id`` when given (#1271/#1279), else by
    ``(guild_id, user_id)`` — see ``ConversationHistory._load_turns``.

    Returns::

        {
            "system": <str | None>,   # most-recent audit system prompt text
            "messages": [...],        # windowed messages (what would be sent next)
            "total": <int>,           # total non-system turns stored (before windowing)
        }
    """
    return await ConversationHistory().load_for_debug(guild_id, user_id, conversation_id)
