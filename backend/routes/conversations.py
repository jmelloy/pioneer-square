"""Conversation-level lifecycle routes: rename, archive, reopen and close.

``Conversation.discord_thread_id`` is the source of truth for a
conversation's Discord binding (see its docstring in ``models.py``) — these
routes are the human/bot-triggered entry point for driving that binding
*from* the conversation, mirroring a rename/close straight onto the Discord
thread via ``foreman.conversation_service.rename_conversation``/
``close_conversation``, with no need to look up the conversation's current
``Thread`` row first. This complements ``routes/threads.py``'s
archive/close endpoints, which remain the Thread-instance-scoped
counterpart (a conversation can outlive many threads — see ``Thread``'s
docstring).
"""

from __future__ import annotations

import logging
import sys
import time
from collections import defaultdict
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

import discord_notifier
from auth_deps import get_guild_pk, require_member
from conversation_activity import CONVERSATION_ACTIVITY_LEVELS
from database import get_db_dep
from events import broadcast_msg
from fastapi import APIRouter, Depends, HTTPException, Query
from foreman import triggers
from foreman.checkins import schedule_check_in
from foreman.constants import FOREMAN_CONTEXT_TOKEN_BUDGET
from foreman.conversation_service import (
    close_conversation,
    create_conversation,
    name_from_message,
    reactivate_conversation,
    rename_conversation,
    set_conversation_status,
    touch_conversation,
)
from foreman.history import ConversationHistory
from foreman.message_utils import estimate_tokens
from foreman.runner import clear_conversation_history, get_foreman_history, reset_foreman_poll
from message_artifacts import message_payloads
from message_authors import user_authors
from models import (
    THREAD_STATUSES,
    Conversation,
    ConversationTask,
    Guild,
    Message,
    Task,
    TaskEvent,
    TaskLog,
    link_conversation_entity,
    link_conversation_task,
    task_conversation_id,
)
from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator
from routes.tasks import conversation_task_trees
from sqlalchemy import delete, func, literal_column, tuple_
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from ws_types import ChatMsg

logger = logging.getLogger(__name__)
router = APIRouter()


def _task_log_sender():
    return func.coalesce(
        func.nullif(col(TaskLog.agent_id), ""),
        func.nullif(col(TaskLog.worker_id), ""),
        "worker",
    )


def _visible_task_logs():
    """Select nonempty logs with conversation-visible levels."""
    return select(TaskLog).where(
        col(TaskLog.level).is_(None)
        | col(TaskLog.level).in_(CONVERSATION_ACTIVITY_LEVELS - {None}),
        func.btrim(col(TaskLog.line), " \t\n\r\v\f") != "",
    )


def _conversation_logs(guild_pk: int):
    return (
        _visible_task_logs()
        .join(Task, col(Task.id) == col(TaskLog.task_id))
        .where(col(Task.guild_id) == guild_pk)
    )


class LinkedIssueOut(BaseModel):
    repo: str
    issue_number: int


class ConversationOut(BaseModel):
    id: int
    guild_id: int
    user_id: str | None
    kind: str = "user"
    name: str | None
    status: str
    discord_thread_id: str | None
    created_at: datetime
    updated_at: datetime
    next_check_at: datetime | None = None
    linked_issues: list[LinkedIssueOut] = Field(default_factory=list)
    # List endpoint only: latest plain Foreman reply and distinct plain-chat senders.
    preview: str | None = None
    participants: list[str] = []
    # List endpoint only: unfinished task trees, as in /tasks/tree.
    tasks: list[dict[str, Any]] = []


def _to_out(conversation: Conversation) -> ConversationOut:
    return ConversationOut(
        id=conversation.id,
        guild_id=conversation.guild_id,
        user_id=conversation.user_id,
        kind=conversation.kind,
        name=conversation.name,
        status=conversation.status,
        discord_thread_id=conversation.discord_thread_id,
        created_at=conversation.created_at,
        updated_at=conversation.updated_at,
        next_check_at=conversation.next_check_at,
    )


async def _with_linked_issues(
    db: AsyncSession, conversations: list[ConversationOut]
) -> list[ConversationOut]:
    by_id = {conversation.id: conversation for conversation in conversations}
    if by_id:
        # Archived bindings retain their links; only explicit issue bindings belong here.
        rows = await db.exec(
            select(ConversationTask)
            .where(
                col(ConversationTask.conversation_id).in_(by_id),
                col(ConversationTask.issue_number).is_not(None),
            )
            .order_by(col(ConversationTask.repo), col(ConversationTask.issue_number))
        )
        for binding in rows.all():
            by_id[binding.conversation_id].linked_issues.append(
                LinkedIssueOut(repo=binding.repo, issue_number=binding.issue_number)
            )
    return conversations


class IssueConversationsRequest(BaseModel):
    repo: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    issue_number: int = Field(gt=0)


@router.post("/api/guilds/{guild_id}/issue-conversations", response_model=list[ConversationOut])
async def ensure_issue_conversations(
    guild_id: str,
    body: IssueConversationsRequest,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Return explicit issue bindings, creating a shared conversation when missing."""
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    # Serialize get-or-create requests so simultaneous viewers cannot create duplicate threads.
    await db.exec(select(Guild.id).where(col(Guild.id) == guild_pk).with_for_update())
    conversations = (
        await db.exec(
            select(Conversation)
            .join(ConversationTask)
            .where(
                col(Conversation.guild_id) == guild_pk,
                col(ConversationTask.repo) == body.repo,
                col(ConversationTask.issue_number) == body.issue_number,
            )
            .order_by(col(Conversation.updated_at).desc(), col(Conversation.id).desc())
        )
    ).all()
    if not conversations:
        conversation = await create_conversation(
            db, guild_pk, None, name=f"[{body.repo}#{body.issue_number}]"
        )
        await db.execute(
            link_conversation_entity(
                conversation.id, repo=body.repo, issue_number=body.issue_number
            )
        )
        conversations = [conversation]
    await db.commit()
    return await _with_linked_issues(db, [_to_out(c) for c in conversations])


class ConversationRename(BaseModel):
    name: str

    @field_validator("name")
    @classmethod
    def validate_name(cls, name: str) -> str:
        name = " ".join(name.split())
        if not name or len(name) > 48:
            raise ValueError("Conversation names must contain 1–48 characters.")
        return name


class ConversationCheckInUpdate(BaseModel):
    next_check_at: AwareDatetime | None


class ConversationStatusUpdate(BaseModel):
    status: Literal["archived", "active"]


class ConversationBindingCreate(BaseModel):
    task_id: str | None = Field(default=None, min_length=1)
    pr_number: int | None = Field(default=None, gt=0)
    issue_number: int | None = Field(default=None, gt=0)
    repo: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

    @model_validator(mode="after")
    def validate_entity(self):
        if (
            sum(value is not None for value in (self.task_id, self.pr_number, self.issue_number))
            != 1
        ):
            raise ValueError("Exactly one of task_id, pr_number, issue_number is required")
        if (self.pr_number is not None or self.issue_number is not None) and not self.repo:
            raise ValueError("repo is required for PR and issue bindings")
        return self


async def _get_conversation_in_guild(
    db: AsyncSession, guild_id: str, conversation_id: int
) -> Conversation:
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    result = await db.exec(
        select(Conversation).where(
            col(Conversation.id) == conversation_id, col(Conversation.guild_id) == guild_pk
        )
    )
    conversation = result.first()
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conversation


@router.post("/api/guilds/{guild_id}/conversations/{conversation_id}/bindings", status_code=204)
async def create_conversation_binding(
    guild_id: str,
    conversation_id: int,
    body: ConversationBindingCreate,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Bind one entity to a conversation, without duplicating an existing link."""
    conversation = await _get_conversation_in_guild(db, guild_id, conversation_id)
    if body.task_id is not None:
        task = await db.get(Task, body.task_id)
        if task is None or task.guild_id != conversation.guild_id:
            raise HTTPException(status_code=404, detail="Task not found")
    await db.execute(link_conversation_entity(conversation_id, **body.model_dump()))
    await db.commit()


def _require_owner_or_shared(conversation: Conversation, github_user_id: str) -> None:
    if conversation.user_id is not None and conversation.user_id != github_user_id:
        raise HTTPException(status_code=403, detail="Not the owner of this conversation")


@router.patch(
    "/api/guilds/{guild_id}/conversations/{conversation_id}/check-in",
    response_model=ConversationOut,
)
async def update_conversation_check_in(
    guild_id: str,
    conversation_id: int,
    body: ConversationCheckInUpdate,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Replace or cancel the existing one-shot timer without posting a message."""
    conversation = await _get_conversation_in_guild(db, guild_id, conversation_id)
    _require_owner_or_shared(conversation, github_user_id)
    try:
        updated = await schedule_check_in(
            db, conversation.guild_id, conversation.id, body.next_check_at
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=409, detail="A check-in requires an active conversation")
    return (await _with_linked_issues(db, [_to_out(updated)]))[0]


class ConversationContextOut(BaseModel):
    tokens: int
    budget: int


@router.get(
    "/api/guilds/{guild_id}/conversations/{conversation_id}/context",
    response_model=ConversationContextOut,
)
async def get_conversation_context(
    guild_id: str,
    conversation_id: int,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Estimate how much of the Foreman's context budget this conversation's history uses.

    Counts the history the next run would load (after checkpoint compaction).
    System prompt and tools also count toward the budget, so this is a lower bound.
    """
    conversation = await _get_conversation_in_guild(db, guild_id, conversation_id)
    _require_owner_or_shared(conversation, github_user_id)
    messages = await ConversationHistory().load_for_llm(
        guild_id,
        conversation.user_id or github_user_id,
        conversation_id,
        # Measure only: the real budget check would raise instead of reporting.
        token_budget=sys.maxsize,
    )
    return ConversationContextOut(
        tokens=estimate_tokens(messages), budget=FOREMAN_CONTEXT_TOKEN_BUDGET
    )


@router.get("/api/guilds/{guild_id}/conversations/{conversation_id}/foreman-history")
async def get_conversation_foreman_history(
    guild_id: str,
    conversation_id: int,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Debug view: the history the Foreman's next run in this conversation would load."""
    conversation = await _get_conversation_in_guild(db, guild_id, conversation_id)
    _require_owner_or_shared(conversation, github_user_id)
    return await get_foreman_history(
        guild_id, conversation.user_id or github_user_id, conversation_id
    )


class ConversationClearOut(BaseModel):
    removed: int


@router.post(
    "/api/guilds/{guild_id}/conversations/{conversation_id}/clear-history",
    response_model=ConversationClearOut,
)
async def clear_conversation_foreman_history(
    guild_id: str,
    conversation_id: int,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Delete the Foreman's history for this conversation only. Chat messages stay."""
    conversation = await _get_conversation_in_guild(db, guild_id, conversation_id)
    _require_owner_or_shared(conversation, github_user_id)
    removed = await clear_conversation_history(guild_id, conversation_id)
    logger.info(
        "Foreman history cleared for guild %s conversation %s (%d turns)",
        guild_id,
        conversation_id,
        removed,
    )
    return {"removed": removed}


@router.patch(
    "/api/guilds/{guild_id}/conversations/{conversation_id}", response_model=ConversationOut
)
async def rename_conversation_route(
    guild_id: str,
    conversation_id: int,
    body: ConversationRename,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Rename a conversation, renaming its mirrored Discord thread to match."""
    conversation = await _get_conversation_in_guild(db, guild_id, conversation_id)
    _require_owner_or_shared(conversation, github_user_id)
    await rename_conversation(db, conversation, body.name)
    await db.refresh(conversation)
    return (await _with_linked_issues(db, [_to_out(conversation)]))[0]


@router.patch(
    "/api/guilds/{guild_id}/conversations/{conversation_id}/status", response_model=ConversationOut
)
async def update_conversation_status(
    guild_id: str,
    conversation_id: int,
    body: ConversationStatusUpdate,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Archive or reopen a conversation without posting a message."""
    conversation = await _get_conversation_in_guild(db, guild_id, conversation_id)
    _require_owner_or_shared(conversation, github_user_id)
    if conversation.status != body.status:
        await set_conversation_status(db, conversation, body.status)
    return (await _with_linked_issues(db, [_to_out(conversation)]))[0]


@router.patch(
    "/api/guilds/{guild_id}/conversations/{conversation_id}/close", response_model=ConversationOut
)
async def close_conversation_route(
    guild_id: str,
    conversation_id: int,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Close a conversation, archiving its mirrored Discord thread to match."""
    conversation = await _get_conversation_in_guild(db, guild_id, conversation_id)
    await close_conversation(db, conversation)
    await db.refresh(conversation)
    return (await _with_linked_issues(db, [_to_out(conversation)]))[0]


@router.get(
    "/api/guilds/{guild_id}/conversations/{conversation_id}", response_model=ConversationOut
)
async def get_conversation(
    guild_id: str,
    conversation_id: int,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    conversation = await _get_conversation_in_guild(db, guild_id, conversation_id)
    return (await _with_linked_issues(db, [_to_out(conversation)]))[0]


# Basic per-user rate limit for starts and replies (#1311): blunts accidental
# double-submits and naive spam. Per-process, in-memory only — fine for the
# single-backend-instance deployment today; move to a shared store if the
# backend ever runs replicated.
_RATE_LIMIT_WINDOW_SECONDS = 10.0
_RATE_LIMIT_MAX_MESSAGES = 5
_recent_message_times: dict[str, list[float]] = defaultdict(list)


def _check_rate_limit(user_id: str) -> None:
    now = time.monotonic()
    window_start = now - _RATE_LIMIT_WINDOW_SECONDS
    recent = [t for t in _recent_message_times[user_id] if t > window_start]
    if len(recent) >= _RATE_LIMIT_MAX_MESSAGES:
        _recent_message_times[user_id] = recent
        raise HTTPException(status_code=429, detail="Too many messages — please slow down")
    recent.append(now)
    _recent_message_times[user_id] = recent


class ConversationMessageCreate(BaseModel):
    content: str
    task_id: str | None = Field(default=None, pattern=r"\S")


class ConversationStart(ConversationMessageCreate):
    name: str | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, name: str | None) -> str | None:
        return ConversationRename.validate_name(name) if name and name.strip() else None


class ConversationMessageOut(BaseModel):
    id: str
    conversationId: int
    content: str
    createdAt: str
    authorName: str | None = None
    authorAvatar: str | None = None


def _prepare_message(content: str, github_user_id: str) -> str:
    content = content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="content must not be empty")
    _check_rate_limit(github_user_id)
    return content


@router.post("/api/guilds/{guild_id}/conversations", response_model=ConversationMessageOut)
async def start_conversation(
    guild_id: str,
    body: ConversationStart,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Start a fresh Foreman conversation, optionally for an unlinked task."""
    content = _prepare_message(body.content, github_user_id)
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")

    if body.task_id is not None:
        # Serialize competing starts before checking links in a fresh statement.
        task = (
            await db.exec(
                select(Task)
                .where(col(Task.id) == body.task_id, col(Task.guild_id) == guild_pk)
                .with_for_update()
            )
        ).one_or_none()
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        if task.user_id is not None and task.user_id != github_user_id:
            raise HTTPException(status_code=403, detail="Not the owner of this task")
        links = await db.exec(
            select(ConversationTask.id)
            .where(col(ConversationTask.task_id) == body.task_id)
            .limit(1)
        )
        if links.first() is not None:
            raise HTTPException(status_code=409, detail="Task already has a conversation")

    conversation = await create_conversation(
        db, guild_pk, github_user_id, name=body.name or name_from_message(content)
    )
    if body.task_id is not None:
        await db.exec(link_conversation_task(conversation.id, body.task_id))
    return await _send_conversation_message(
        db, guild_id, conversation, github_user_id, content, body.task_id
    )


@router.post(
    "/api/guilds/{guild_id}/conversations/{conversation_id}/messages",
    response_model=ConversationMessageOut,
)
async def post_conversation_message(
    guild_id: str,
    conversation_id: int,
    body: ConversationMessageCreate,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Post a user message into an existing conversation and trigger the Foreman (#1297).

    Scoped explicitly by ``conversation_id`` rather than the (guild, user)
    heuristic ``ensure_conversation_thread`` uses — a user can have more than
    one open ``Conversation`` (#1296), so this always lands the message (and
    the Foreman run it triggers) in the exact conversation the caller picked,
    never a different one for the same user. The triggered run sees this
    conversation's own tasks/events via the "This conversation" state block
    (``foreman.runner._load_conversation_context``) and decides whether to
    call ``send_followup`` on one of them or reply directly — the "followups
    inside a conversation" pattern from Epic #1271.
    """
    content = _prepare_message(body.content, github_user_id)
    conversation = await _get_conversation_in_guild(db, guild_id, conversation_id)
    return await _send_conversation_message(
        db, guild_id, conversation, github_user_id, content, body.task_id
    )


async def _send_conversation_message(
    db: AsyncSession,
    guild_id: str,
    conversation: Conversation,
    github_user_id: str,
    content: str,
    task_id: str | None,
) -> ConversationMessageOut:
    _require_owner_or_shared(conversation, github_user_id)

    if task_id is not None:
        linked = await db.exec(
            select(Task.id, Task.user_id)
            .join(ConversationTask, col(ConversationTask.task_id) == col(Task.id))
            .where(
                col(Task.id) == task_id,
                col(Task.guild_id) == conversation.guild_id,
                col(ConversationTask.conversation_id) == conversation.id,
            )
        )
        task = linked.one_or_none()
        if task is None:
            raise HTTPException(status_code=404, detail="Task not linked to this conversation")
        # An ordinary chat message must not dismiss every question in a shared thread.
        if task.user_id == github_user_id:
            await db.exec(
                delete(TaskEvent).where(
                    col(TaskEvent.task_id) == task_id,
                    col(TaskEvent.event_type) == "needs-input",
                )
            )

    created_at = datetime.now(UTC)
    message = Message(
        task_id=task_id,
        guild_id=conversation.guild_id,
        from_agent="user",
        to_agent="foreman",
        content=content,
        message_type="chat",
        created_at=created_at,
        user_id=github_user_id,
        conversation_id=conversation.id,
        source="api",
    )
    db.add(message)
    await db.commit()
    await db.refresh(message)

    # A new message revives an archived/closed conversation (also bumps updated_at).
    if conversation.status != "active":
        await reactivate_conversation(db, conversation)
    else:
        await touch_conversation(db, conversation)

    author = (await user_authors(db, [github_user_id])).get(github_user_id, {})
    await broadcast_msg(
        guild_id,
        ChatMsg.model_validate(
            {
                "from": "user",
                "to": "foreman",
                "content": content,
                "createdAt": created_at.isoformat(),
                "userId": github_user_id,
                "conversationId": conversation.id,
                "taskId": task_id,
                **author,
            }
        ),
    )

    await discord_notifier.notify_foreman_chat(
        guild_id, f"**User:** {content}", conversation_id=conversation.id
    )
    await triggers.trigger_foreman(
        guild_id,
        "conversation-message",
        triggers.format_conversation_message(
            conversation.id, f"[task {task_id}] {content}" if task_id else content
        ),
        user_id=github_user_id,
        conversation_id=conversation.id,
        task_name=f"foreman.conversation-message:{conversation.id}",
    )
    reset_foreman_poll(guild_id)

    return ConversationMessageOut(
        id=message.id,
        conversationId=conversation.id,
        content=content,
        createdAt=created_at.isoformat(),
        **author,
    )


@router.get(
    "/api/guilds/{guild_id}/conversations",
    operation_id="listConversations",
    response_model=list[ConversationOut],
)
async def list_conversations(
    guild_id: str,
    status: str | None = None,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
    q: str | None = None,
    updated_since: Annotated[AwareDatetime | None, Query()] = None,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    """List a guild's conversations, most recently active first (#1298, #1380).

    ``updated_since`` inclusively filters by last activity. An explicit ``limit``
    pages all matching rows with ``offset``, ordered by updated_at DESC, id DESC.
    Otherwise, preserve the legacy caps below (and ignore ``offset``).

    Without a search, include every active conversation and up to 200 recent
    inactive conversations. Explicit archived/closed filters and searches retain
    the 200-row cap. Old active work must not disappear behind newer history.

    ``q`` searches names and individual message bodies using English full-text
    matching (ANDed words, stemming, no substring matching). Blank queries do
    not filter; stop-word-only queries return no matches. See
    ``docs/conversation-search.md`` for search and deployment semantics (#1531).
    """
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    latest_reply = (
        select(func.left(col(Message.content), 200))
        .where(
            col(Message.conversation_id) == col(Conversation.id),
            col(Message.guild_id) == guild_pk,
            col(Message.from_agent) == "foreman",
            col(Message.role).is_(None),
        )
        .order_by(col(Message.created_at).desc(), col(Message.id).desc())
        .limit(1)
        .correlate(Conversation)
        .scalar_subquery()
    )
    stmt = (
        select(Conversation, latest_reply.label("preview"))
        .where(col(Conversation.guild_id) == guild_pk)
        .order_by(col(Conversation.updated_at).desc(), col(Conversation.id).desc())
    )
    if updated_since is not None:
        stmt = stmt.where(col(Conversation.updated_at) >= updated_since)
    if status is not None:
        if status not in THREAD_STATUSES:
            raise HTTPException(status_code=400, detail=f"Invalid status: {status!r}")
        stmt = stmt.where(col(Conversation.status) == status)
    if q and (query := q.strip()):
        # A literal configuration keeps these expressions identical to the GIN indexes.
        config = literal_column("'english'::regconfig")
        terms = func.plainto_tsquery(config, query)
        matching_conversations = select(Message.conversation_id).where(
            col(Message.guild_id) == guild_pk,
            col(Message.conversation_id).is_not(None),
            func.to_tsvector(config, col(Message.content)).bool_op("@@")(terms),
        )
        matching_names = select(Conversation.id).where(
            col(Conversation.guild_id) == guild_pk,
            func.to_tsvector(
                config, func.coalesce(col(Conversation.name), literal_column("''"))
            ).bool_op("@@")(terms),
        )
        matching_logs = (
            _conversation_logs(guild_pk)
            .with_only_columns(task_conversation_id(), maintain_column_froms=True)
            .where(func.to_tsvector(config, col(TaskLog.line)).bool_op("@@")(terms))
        )
        stmt = stmt.where(
            col(Conversation.id).in_(matching_names.union(matching_conversations, matching_logs))
        )
    if limit is not None:
        # shortcut: live updates can shift offset pages; use cursors if stable paging is needed.
        stmt = stmt.offset(offset).limit(limit)
    elif (q and q.strip()) or status in {"archived", "closed"}:
        stmt = stmt.limit(200)
    elif status is None:
        recent_history = (
            select(Conversation.id)
            .where(
                col(Conversation.guild_id) == guild_pk,
                col(Conversation.status) != "active",
            )
            .order_by(col(Conversation.updated_at).desc(), col(Conversation.id).desc())
            .limit(200)
        )
        stmt = stmt.where(
            (col(Conversation.status) == "active") | col(Conversation.id).in_(recent_history)
        )
    out = []
    for conversation, preview in (await db.exec(stmt)).all():
        item = _to_out(conversation)
        item.preview = preview
        out.append(item)
    by_id = {c.id: c for c in out}
    if by_id:
        # Keep first-seen participant order without transferring message histories.
        first_senders = (
            select(
                Message.conversation_id,
                Message.from_agent,
                Message.user_id,
                Message.created_at,
                Message.id,
            )
            .where(
                col(Message.conversation_id).in_(by_id),
                col(Message.guild_id) == guild_pk,
                col(Message.role).is_(None),
            )
            .distinct(Message.conversation_id, Message.from_agent, Message.user_id)
            .order_by(
                Message.conversation_id,
                Message.from_agent,
                Message.user_id,
                Message.created_at,
                Message.id,
            )
            .subquery()
        )
        rows = await db.exec(
            select(
                first_senders.c.conversation_id,
                first_senders.c.from_agent,
                first_senders.c.user_id,
                first_senders.c.created_at,
                first_senders.c.id,
            )
        )
        log_senders = (
            _conversation_logs(guild_pk)
            .with_only_columns(
                task_conversation_id().label("conversation_id"),
                _task_log_sender().label("sender"),
                TaskLog.timestamp,
                TaskLog.id,
                maintain_column_froms=True,
            )
            .where(task_conversation_id().in_(by_id))
            .subquery()
        )
        first_log_senders = (
            await db.exec(
                select(
                    log_senders.c.conversation_id,
                    log_senders.c.sender,
                    log_senders.c.timestamp,
                    log_senders.c.id,
                )
                .distinct(log_senders.c.conversation_id, log_senders.c.sender)
                .order_by(
                    log_senders.c.conversation_id,
                    log_senders.c.sender,
                    log_senders.c.timestamp,
                    log_senders.c.id,
                )
            )
        ).all()
        senders = [
            *rows.all(),
            *(
                (cid, sender, None, timestamp, id_)
                for cid, sender, timestamp, id_ in first_log_senders
            ),
        ]
        for conversation_id, from_agent, user_id, _, _ in sorted(
            senders, key=lambda row: (row[3], row[4])
        ):
            conv = by_id[conversation_id]
            sender = from_agent or user_id
            if sender and sender not in conv.participants:
                conv.participants.append(sender)
        for conversation_id, tasks in (
            await conversation_task_trees(db, guild_pk, list(by_id))
        ).items():
            by_id[conversation_id].tasks = tasks
    return await _with_linked_issues(db, out)


@router.get("/api/guilds/{guild_id}/conversations/{conversation_id}/messages")
async def list_conversation_messages(
    guild_id: str,
    conversation_id: int,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
    *,
    since: Annotated[AwareDatetime | None, Query()] = None,
    before: Annotated[AwareDatetime | None, Query()] = None,
    before_id: Annotated[str | None, Query(pattern=r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
):
    """Page Messages newest first, then merge visible logs and return oldest first.

    Date bounds are exclusive. Pair ``before`` with a Message ``before_id`` to
    traverse timestamp ties; logs at that boundary overlap for client deduplication.
    The limit counts Messages, not logs. Every nonempty page bounds logs by its
    oldest Message; log-only windows retain the explicit date bounds.
    """
    if before_id is not None and before is None:
        raise HTTPException(status_code=422, detail="before_id requires before")
    conversation = await _get_conversation_in_guild(db, guild_id, conversation_id)
    message_query = select(Message).where(
        col(Message.conversation_id) == conversation.id,
        col(Message.guild_id) == conversation.guild_id,
    )
    log_query = (
        _visible_task_logs()
        .join(Task, col(Task.id) == col(TaskLog.task_id))
        .where(
            col(Task.guild_id) == conversation.guild_id,
            task_conversation_id() == conversation.id,
        )
    )
    if since is not None:
        message_query = message_query.where(col(Message.created_at) > since)
        log_query = log_query.where(col(TaskLog.timestamp) > since)
    if before is not None:
        if before_id is None:
            message_query = message_query.where(col(Message.created_at) < before)
            log_query = log_query.where(col(TaskLog.timestamp) < before)
        else:
            message_query = message_query.where(
                tuple_(col(Message.created_at), col(Message.id)) < tuple_(before, before_id)
            )
            # Logs precede all Messages at a tie; replay them rather than lose any.
            log_query = log_query.where(col(TaskLog.timestamp) <= before)
    messages = (
        await db.exec(
            message_query.order_by(col(Message.created_at).desc(), col(Message.id).desc()).limit(
                limit + 1
            )
        )
    ).all()
    has_previous = len(messages) > limit
    messages = messages[:limit]
    if messages:
        log_query = log_query.where(col(TaskLog.timestamp) >= messages[-1].created_at)
    logs = (await db.exec(log_query)).all()
    entries = sorted(
        [*messages, *logs],
        key=lambda row: (
            row.timestamp if isinstance(row, TaskLog) else row.created_at,
            0 if isinstance(row, TaskLog) else 1,
            row.id,
        ),
    )
    return {
        "messages": await message_payloads(
            entries, db, guild_id, conversation.guild_id, conversation_id=conversation.id
        ),
        "has_previous": has_previous,
    }
