"""Task lifecycle routes: list, logs, follow-up, finalize, cancel, redirect.

A task is active while ``finished_at`` is NULL.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import UTC, datetime
from typing import Annotated

from auth_deps import ensure_membership, get_guild_pk, require_member, require_user
from database import get_db_dep
from events import broadcast, broadcast_msg
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from foreman import triggers
from foreman.github_url_parser import parse_github_urls
from github_labels import finalize_issue_phase
from lock_service import LockService
from models import (
    Agent,
    Conversation,
    ConversationTask,
    GithubPullRequest,
    Guild,
    GuildMember,
    Task,
    TaskEvent,
    TaskLog,
    TaskNotification,
    Worker,
    task_conversation_id,
    task_in_conversation,
)
from pydantic import BaseModel
from sqlalchemy import JSON, and_, cast, func, true, tuple_, update
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from task_lifecycle import TERMINAL_STATES, finalize_task
from ws_types import (
    TaskCancelMsg,
    TaskRedirectMsg,
    TaskUpdateMsg,
    WorkerMessageMsg,
)

router = APIRouter()

LogCursor = Annotated[int, Query(ge=0, le=9223372036854775807)]
LogLimit = Annotated[int, Query(ge=1, le=1000)]


class FollowupCreate(BaseModel):
    instructions: str


class RedirectCreate(BaseModel):
    instructions: str


class TaskMessageCreate(BaseModel):
    message: str


async def _fetch_log_rows(db: AsyncSession, task_id: str, cursor: int, limit: int) -> dict:
    """Return one insertion-ordered page with decoded log details."""
    return await _fetch_log_page(
        db,
        select(
            col(TaskLog.id),
            col(TaskLog.timestamp),
            col(TaskLog.line),
            col(TaskLog.worker_id),
            col(TaskLog.agent_id),
            col(TaskLog.data),
            col(TaskLog.level),
        ).where(col(TaskLog.task_id) == task_id),
        cursor,
        limit,
    )


async def _fetch_log_page(db: AsyncSession, stmt, cursor: int, limit: int) -> dict:
    result = await db.exec(
        stmt.where(col(TaskLog.id) > cursor).order_by(col(TaskLog.id).asc()).limit(limit + 1)
    )
    fetched = result.all()
    rows = []
    for r in fetched[:limit]:
        row = dict(r._mapping)
        row.pop("id")
        raw = row.pop("data", None)
        if raw:
            try:
                row["detail"] = json.loads(raw)
            except Exception:
                pass
        rows.append(row)
    return {"logs": rows, "next_cursor": fetched[limit - 1].id if len(fetched) > limit else None}


@router.get("/guilds/{guild_id}/tasks")
async def list_guild_tasks(
    guild_id: str,
    issue_number: int | None = None,
    issue_repo: str | None = None,
    conversation_id: int | None = None,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """List all tasks for a guild, most recent first.

    Optionally filter by ``issue_number`` and/or ``issue_repo`` to return only
    tasks linked to a specific GitHub issue. A ``conversation_id`` filter returns
    its complete task history, including finished tasks and secondary links.
    """
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    stmt = (
        select(
            col(Task.id),
            col(Task.worker_id),
            col(Task.name),
            col(Task.description),
            col(Task.tool),
            col(Task.task_type),
            col(Task.completion_reason),
            col(Task.state),
            col(Task.phase),
            col(Task.parent_task_id),
            col(Task.branch),
            col(Task.pr_url),
            col(Task.issue_number),
            col(Task.issue_repo),
            task_conversation_id().label("conversation_id"),
            # Every linked conversation (N:N, #1431/#1455), not just the primary.
            select(func.array_agg(col(ConversationTask.conversation_id)))
            .where(col(ConversationTask.task_id) == col(Task.id))
            .correlate(Task)
            .scalar_subquery()
            .label("conversation_ids"),
            col(Task.created_at),
            col(Task.finished_at),
        )
        .where(col(Task.guild_id) == guild_pk)
        .order_by(col(Task.created_at).desc())
    )
    if issue_number is not None:
        stmt = stmt.where(col(Task.issue_number) == issue_number)
    if issue_repo is not None:
        stmt = stmt.where(col(Task.issue_repo) == issue_repo)
    if conversation_id is not None:
        stmt = stmt.add_columns(
            col(Task.pr_repo), col(Task.pr_number), col(Task.issue_state)
        ).where(task_in_conversation(conversation_id))
    else:
        stmt = stmt.where(col(Task.finished_at).is_(None)).limit(100)
    result = await db.exec(stmt)
    tasks = [dict(r._mapping) for r in result.all()]
    if conversation_id is not None:
        await _add_cached_pr_states(db, tasks)
    return tasks


async def _add_cached_pr_states(db: AsyncSession, tasks: list[dict]) -> None:
    keys = {}
    for task in tasks:
        repo, number = task.pop("pr_repo"), task.pop("pr_number")
        if repo and number:
            keys[task["id"]] = (repo, number)
        elif task["pr_url"]:
            # Some older tasks only stored the PR URL.
            for ref in parse_github_urls(task["pr_url"]):
                if ref.ref_type == "pull":
                    keys[task["id"]] = (ref.slug, ref.number)
                    break
    if not keys:
        return
    pr = GithubPullRequest
    result = await db.exec(
        select(col(pr.repo), col(pr.number), col(pr.state), col(pr.merged)).where(
            tuple_(col(pr.repo), col(pr.number)).in_(set(keys.values()))
        )
    )
    states = {
        (repo, number): "merged" if merged else state for repo, number, state, merged in result
    }
    for task in tasks:
        if state := states.get(keys.get(task["id"])):
            task["pr_state"] = state


async def _inbox_member(
    guild_id: str,
    github_user_id: str = Depends(require_user),
    db: AsyncSession = Depends(get_db_dep),
) -> tuple[int, str]:
    # Only live memberships count, even if a guild slug or membership has been reused.
    result = await db.exec(
        select(Guild.id, GuildMember.id)
        .outerjoin(
            GuildMember,
            and_(
                col(GuildMember.guild_id) == col(Guild.id),
                col(GuildMember.user_id) == github_user_id,
                col(GuildMember.deleted_at).is_(None),
            ),
        )
        .where(col(Guild.slug) == guild_id, col(Guild.deleted_at).is_(None))
    )
    row = result.one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    if row[1] is None:
        raise HTTPException(status_code=403, detail="Not a member of this guild")
    return row[0], github_user_id


@router.get("/guilds/{guild_id}/tasks/inbox")
async def get_task_inbox(
    member: tuple[int, str] = Depends(_inbox_member),
    db: AsyncSession = Depends(get_db_dep),
):
    """Guild work and the last 100 results, plus the member's older unread results."""
    return await _inbox_rows(db, *member)


@router.get("/guilds/{guild_id}/tasks/{task_id}/alert")
async def get_alert_task(
    task_id: str,
    member: tuple[int, str] = Depends(_inbox_member),
    db: AsyncSession = Depends(get_db_dep),
):
    """Resolve a notification against the current member, not the device's previous owner."""
    rows = await _inbox_rows(db, *member, task_id)
    if rows:
        return rows[0]
    raise HTTPException(status_code=404, detail="Task not found")


@router.post("/guilds/{guild_id}/tasks/{task_id}/notifications/{notification_id}/read")
async def read_task_notification(
    guild_id: str,
    task_id: str,
    notification_id: Annotated[int, Path(ge=1, le=2147483647)],
    member: tuple[int, str] = Depends(_inbox_member),
    db: AsyncSession = Depends(get_db_dep),
):
    guild_pk, github_user_id = member
    result = await db.exec(
        select(TaskNotification)
        .join(Task)
        .where(
            col(TaskNotification.id) == notification_id,
            col(TaskNotification.task_id) == task_id,
            col(TaskNotification.user_id) == github_user_id,
            col(Task.guild_id) == guild_pk,
            col(Task.user_id) == github_user_id,
        )
        .with_for_update(of=TaskNotification)
    )
    notification = result.one_or_none()
    if notification is None:
        raise HTTPException(status_code=404, detail="Notification not found")
    if notification.read_at is None:
        notification.read_at = datetime.now(UTC)
        await db.commit()
        await broadcast(guild_id, TaskUpdateMsg(taskId=task_id).model_dump(exclude_none=True))
    return {"status": "ok"}


async def _inbox_rows(
    db: AsyncSession, guild_pk: int, github_user_id: str, task_id: str | None = None
):
    recent = (
        select(Task.id)
        .where(
            col(Task.guild_id) == guild_pk,
            col(Task.finished_at).is_not(None),
            col(Task.state).in_(TERMINAL_STATES - {"cancelled"}),
        )
        .order_by(col(Task.finished_at).desc(), col(Task.id))
        .limit(100)
    )
    question = (
        select(
            cast(col(TaskEvent.payload_json), JSON)["question"].as_string().label("question"),
            col(TaskEvent.created_at).label("question_at"),
        )
        .where(
            col(TaskEvent.task_id) == col(Task.id),
            col(TaskEvent.event_type) == "needs-input",
            col(Task.user_id) == github_user_id,
            col(Task.finished_at).is_(None),
            col(Task.state).not_in(TERMINAL_STATES),
        )
        .order_by(col(TaskEvent.id).desc())
        .limit(1)
        .correlate(Task)
        .lateral()
    )
    latest_output = (
        select(TaskLog.line)
        .where(col(TaskLog.task_id) == col(Task.id))
        .order_by(col(TaskLog.id).desc())
        .limit(1)
        .scalar_subquery()
    )
    stmt = (
        select(
            Task.id,
            Task.description,
            Task.completion_reason,
            Task.state,
            Task.name,
            Task.worker_id,
            Task.pr_url,
            Task.issue_repo,
            Task.created_at,
            Task.finished_at,
            Task.user_id,
            task_conversation_id().label("conversation_id"),
            question.c.question,
            question.c.question_at,
            col(TaskNotification.id).label("notification_id"),
            col(TaskNotification.created_at).label("notification_at"),
            latest_output.label("latest_output"),
        )
        .select_from(Task)
        .outerjoin(question, true())
        .outerjoin(
            TaskNotification,
            and_(
                col(TaskNotification.task_id) == col(Task.id),
                col(TaskNotification.user_id) == github_user_id,
                col(TaskNotification.read_at).is_(None),
                col(Task.user_id) == github_user_id,
                col(Task.state).in_(TERMINAL_STATES - {"cancelled"}),
                (col(Task.state) == "done") | col(Task.completion_reason).is_(None),
            ),
        )
        .where(col(Task.guild_id) == guild_pk)
        .order_by(
            col(Task.finished_at).desc().nulls_first(), col(Task.created_at).desc(), col(Task.id)
        )
    )
    if task_id is None:
        stmt = stmt.where(
            col(Task.finished_at).is_(None)
            | col(Task.id).in_(recent)
            | col(TaskNotification.id).is_not(None)
        )
    else:
        stmt = stmt.where(col(Task.id) == task_id, col(Task.user_id) == github_user_id)
    tasks = []
    for row in (await db.exec(stmt)).all():
        task = dict(row._mapping)
        owner = task.pop("user_id")
        task["can_start_conversation"] = (
            owner in (None, github_user_id) and task["conversation_id"] is None
        )
        question_at = task.pop("question_at")
        notification_at = task.pop("notification_at")
        notification_id = task.pop("notification_id")
        if task["question"]:
            task.update(inbox_kind="needs-input", inbox_at=question_at)
        elif notification_id is not None:
            task.update(
                inbox_kind="notification" if task["state"] == "done" else "needs-review",
                inbox_at=notification_at,
                notification_id=notification_id,
            )
        elif (
            owner == github_user_id
            and task["finished_at"] is None
            and (
                task["state"] == "blocked"
                or (task["state"] == "awaiting-review" and task["pr_url"])
            )
        ):
            task.update(inbox_kind="needs-review", inbox_at=task["created_at"])
        tasks.append(task)
    return tasks


@router.get("/guilds/{guild_id}/tasks/{task_id}/logs")
async def get_task_logs(
    guild_id: str,
    task_id: str,
    cursor: LogCursor = 0,
    limit: LogLimit = 1000,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Get saved log lines, including archived tasks, for guild members."""
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    result = await db.exec(
        select(col(Task.id)).where(
            col(Task.id) == task_id,
            col(Task.guild_id) == guild_pk,
        )
    )
    if not result.one_or_none():
        raise HTTPException(status_code=404, detail="Task not found")
    return await _fetch_log_rows(db, task_id, cursor, limit)


@router.get("/guilds/{guild_id}/logs")
async def get_guild_logs(
    guild_id: str,
    worker_id: str | None = None,
    agent_id: str | None = None,
    task_id: str | None = None,
    cursor: LogCursor = 0,
    limit: LogLimit = 1000,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Get logs for a guild-owned task, worker, or agent, including retained history."""
    if not (worker_id or agent_id or task_id):
        raise HTTPException(status_code=400, detail="Specify worker_id, agent_id, or task_id")
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    # Authorize only the effective filter, preserving task > worker > agent precedence.
    if task_id:
        result = await db.exec(
            select(col(Task.id)).where(col(Task.id) == task_id, col(Task.guild_id) == guild_pk)
        )
        if not result.one_or_none():
            raise HTTPException(status_code=404, detail="Task not found")
    elif worker_id:
        result = await db.exec(
            select(col(Worker.id)).where(
                col(Worker.id) == worker_id, col(Worker.guild_id) == guild_pk
            )
        )
        if not result.one_or_none():
            raise HTTPException(status_code=404, detail="Worker not found")
    else:
        result = await db.exec(
            select(col(Agent.id)).where(col(Agent.id) == agent_id, col(Agent.guild_id) == guild_pk)
        )
        if not result.one_or_none():
            raise HTTPException(status_code=404, detail="Agent not found")
    stmt = select(
        col(TaskLog.id),
        col(TaskLog.timestamp),
        col(TaskLog.line),
        col(TaskLog.worker_id),
        col(TaskLog.agent_id),
        col(TaskLog.task_id),
        col(TaskLog.data),
        col(TaskLog.level),
    )
    if task_id:
        stmt = stmt.where(col(TaskLog.task_id) == task_id)
    elif worker_id:
        stmt = stmt.where(col(TaskLog.worker_id) == worker_id, col(TaskLog.task_id).is_(None))
    else:
        stmt = stmt.where(col(TaskLog.agent_id) == agent_id)
    return await _fetch_log_page(db, stmt, cursor, limit)


@router.post("/guilds/{guild_id}/tasks/{task_id}/followup")
async def create_task_followup(
    guild_id: str,
    task_id: str,
    data: FollowupCreate,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Route a user-supplied follow-up to the foreman.

    Workers no longer hold tasks open for follow-ups — the foreman owns task
    lifecycle and decides which idle worker resumes the branch (the original
    worker reuses its worktree if it's still idle; otherwise any idle worker
    pulls the branch from GitHub). All follow-ups go through the foreman so
    the same routing logic applies in every case.
    """
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    result = await db.exec(
        select(col(Task.worker_id), col(Task.state), col(Task.branch)).where(
            col(Task.id) == task_id, col(Task.guild_id) == guild_pk
        )
    )
    row = result.one_or_none()
    if not row:
        raise HTTPException(status_code=404, detail="Task not found")
    _worker_id, state, branch = row

    await triggers.trigger_foreman(
        guild_id,
        "user-followup",
        triggers.format_user_followup_message(task_id, state, branch, data.instructions),
        user_id=github_user_id,
        task_id=task_id,
        task_name=f"foreman.user-followup:{task_id}",
    )
    return {"status": "queued_for_foreman", "taskId": task_id}


@router.post("/guilds/{guild_id}/tasks/{task_id}/finalize")
async def finalize_task_endpoint(
    guild_id: str,
    task_id: str,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Finalize a task from the UI — no more follow-ups.

    Delegates to ``task_lifecycle.finalize_task``, the same TOCTOU-safe path the
    foreman tool and the PR webhooks use: the task lock is released, queued
    follow-up events are discarded, and a ``phase='issue'`` root cascades
    ``finished_at`` to already-finished descendants.

    Stamps ``finished_at`` without closing the linked GitHub issue.
    """
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    res = await finalize_task(
        db, guild_pk=guild_pk, guild_id=guild_id, task_id=task_id, outcome="done"
    )
    if res.status == "not_found":
        raise HTTPException(status_code=404, detail="Task not found")
    if res.status == "already_terminal":
        raise HTTPException(status_code=409, detail=f"Task is already {res.task.state}")
    # Return raw datetime — FastAPI's jsonable_encoder handles ISO-8601 serialisation.
    return {"status": "finalized", "taskId": task_id, "finishedAt": res.finished_at}


@router.post("/guilds/{guild_id}/tasks/{task_id}/message")
async def message_task_endpoint(
    guild_id: str,
    task_id: str,
    data: TaskMessageCreate,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Inject a message into a running interactive task."""
    text_msg = data.message.strip()
    if not text_msg:
        raise HTTPException(status_code=400, detail="Empty message")
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    row = (
        await db.exec(
            select(col(Task.worker_id), col(Task.state)).where(
                col(Task.id) == task_id, col(Task.guild_id) == guild_pk
            )
        )
    ).one_or_none()
    if not row:
        raise HTTPException(status_code=404, detail="Task not found")
    worker_id, state = row
    if not worker_id:
        raise HTTPException(status_code=400, detail="Task is not assigned to a worker")
    if state != "working":
        raise HTTPException(status_code=409, detail=f"Task is {state}, not working")
    await broadcast_msg(
        guild_id, WorkerMessageMsg(workerId=worker_id, message=text_msg, taskId=task_id)
    )
    return {"status": "sent", "taskId": task_id}


@router.post("/guilds/{guild_id}/tasks/{task_id}/cancel")
async def cancel_task_endpoint(
    guild_id: str,
    task_id: str,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Cancel a running or pending task — terminates the worker's Claude subprocess."""
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    result = await db.exec(
        select(Task).where(col(Task.id) == task_id, col(Task.guild_id) == guild_pk)
    )
    row = result.one_or_none()
    if not row:
        raise HTTPException(status_code=404, detail="Task not found")
    worker_id, state = row.worker_id, row.state
    if state in TERMINAL_STATES:
        raise HTTPException(status_code=409, detail=f"Task is already {state}")
    finished_at = datetime.now(UTC)
    await db.exec(
        update(Task)
        .where(col(Task.id) == task_id)
        .values(state="cancelled", finished_at=finished_at)
    )
    await LockService(db).release(f"task:{task_id}")
    await db.commit()
    await finalize_issue_phase(guild_id, row.issue_repo, row.issue_number, row.phase, "cancelled")
    await broadcast_msg(guild_id, TaskCancelMsg(workerId=worker_id, taskId=task_id))
    await broadcast_msg(
        guild_id,
        TaskUpdateMsg(taskId=task_id, state="cancelled", finishedAt=finished_at.isoformat()),
    )
    return {"status": "cancelled", "taskId": task_id}


# ---------------------------------------------------------------------------
# Task tree endpoint helpers
# ---------------------------------------------------------------------------


def _nest_tasks(tasks: list[dict]) -> list[dict]:
    """Build a parent/child tree from a flat task list using parent_task_id.

    A ``phase='issue'`` task is the canonical root of its issue-rooted subtree.
    If it has no parent itself, any other parentless task in the same list
    (e.g. a plan/execute task whose parent_task_id wasn't set) is nested under
    it instead of surfacing as a second top-level root.
    """
    by_id = {t["id"]: dict(t, children=[]) for t in tasks}
    roots: list[dict] = []
    for t in by_id.values():
        parent_id = t.get("parent_task_id")
        if parent_id and parent_id in by_id:
            by_id[parent_id]["children"].append(t)
        else:
            roots.append(t)

    issue_roots = [t for t in roots if t.get("phase") == "issue"]
    if len(issue_roots) == 1:
        issue_root = issue_roots[0]
        other_roots = [t for t in roots if t is not issue_root]
        if other_roots:
            issue_root["children"].extend(other_roots)
            roots = [issue_root]

    return roots


def _tree_columns():
    return (
        col(Task.id),
        col(Task.worker_id),
        col(Task.name),
        col(Task.description),
        col(Task.phase),
        col(Task.completion_reason),
        col(Task.state),
        col(Task.parent_task_id),
        col(Task.branch),
        col(Task.pr_url),
        col(Task.pr_number),
        col(Task.pr_repo),
        col(Task.issue_number),
        col(Task.issue_repo),
        col(Task.issue_state),
        col(Task.issue_title),
        task_conversation_id().label("conversation_id"),
        col(Task.created_at),
        col(Task.finished_at),
    )


async def conversation_task_trees(
    db: AsyncSession, guild_pk: int, conversation_ids: list[int]
) -> dict[int, list[dict]]:
    """Unfinished task trees for each of *conversation_ids*.

    Same membership as ``/tasks/tree``: a task's primary conversation, plus
    unfinished relatives with no conversation of their own, joined through
    parent_task_id in both directions. Scoped to the given conversations, so
    the result has no guild-wide cap.
    """
    if not conversation_ids:
        return {}
    unfinished = (col(Task.guild_id) == guild_pk, col(Task.finished_at).is_(None))
    rows = await db.exec(
        select(*_tree_columns()).where(*unfinished, task_conversation_id().in_(conversation_ids))
    )
    tasks = {t["id"]: t for t in (dict(r._mapping) for r in rows.all())}

    frontier = set(tasks)
    while frontier:
        parents = {tasks[i]["parent_task_id"] for i in frontier} - set(tasks) - {None}
        rows = await db.exec(
            select(*_tree_columns()).where(
                *unfinished,
                task_conversation_id().is_(None),
                col(Task.id).not_in(list(tasks)),
                (col(Task.parent_task_id).in_(frontier)) | (col(Task.id).in_(parents)),
            )
        )
        found = [dict(r._mapping) for r in rows.all()]
        tasks.update((t["id"], t) for t in found)
        frontier = {t["id"] for t in found}

    links = [(t["id"], t["parent_task_id"]) for t in tasks.values() if t["parent_task_id"] in tasks]
    changed = True
    while changed:
        changed = False
        for tid, pid in links:
            child, parent = tasks[tid], tasks[pid]
            if child["conversation_id"] is None and parent["conversation_id"] is not None:
                child["conversation_id"] = parent["conversation_id"]
                changed = True
            elif parent["conversation_id"] is None and child["conversation_id"] is not None:
                parent["conversation_id"] = child["conversation_id"]
                changed = True

    groups: dict[int, list[dict]] = defaultdict(list)
    for t in sorted(tasks.values(), key=lambda t: t["created_at"]):
        if t["conversation_id"] is not None:
            groups[t["conversation_id"]].append(t)
    return {conv_id: _nest_tasks(group) for conv_id, group in groups.items()}


@router.get("/guilds/{guild_id}/tasks/tree")
async def get_guild_tasks_tree(
    guild_id: str,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Return tasks grouped by conversation.

    Each task's ``conversation_id`` is propagated through parent_task_id links
    in both directions so a task without a conversation joins its relatives'
    conversation. Tasks that still have none are returned in ``ungrouped``.
    Conversations with active status and non-terminal tasks sort first, then
    by most recent activity.
    """
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")

    result = await db.exec(
        select(*_tree_columns())
        .where(col(Task.guild_id) == guild_pk, col(Task.finished_at).is_(None))
        .order_by(col(Task.created_at).asc())
        .limit(200)
    )
    raw_tasks = [dict(r._mapping) for r in result.all()]

    # --- Propagate conversation_id through parent links, both directions.
    # Values never change once set, so each pass assigns at least one new
    # task and the loop terminates. ---
    task_conv: dict[str, int] = {
        t["id"]: t["conversation_id"] for t in raw_tasks if t["conversation_id"] is not None
    }
    ids = {t["id"] for t in raw_tasks}
    links = [(t["id"], t["parent_task_id"]) for t in raw_tasks if t["parent_task_id"] in ids]
    changed = True
    while changed:
        changed = False
        for tid, pid in links:
            if tid in task_conv and pid not in task_conv:
                task_conv[pid] = task_conv[tid]
                changed = True
            elif pid in task_conv and tid not in task_conv:
                task_conv[tid] = task_conv[pid]
                changed = True

    groups: dict[int, list[dict]] = defaultdict(list)
    ungrouped: list[dict] = []
    for task in raw_tasks:
        conv_id = task_conv.get(task["id"])
        if conv_id is not None:
            task["conversation_id"] = conv_id
            groups[conv_id].append(task)
        else:
            ungrouped.append(task)

    convs: dict[int, Conversation] = {}
    if groups:
        conv_result = await db.exec(
            select(Conversation).where(
                col(Conversation.id).in_(groups.keys()),
                col(Conversation.guild_id) == guild_pk,
            )
        )
        convs = {c.id: c for c in conv_result.all() if c.id is not None}

    entries = []
    for conv_id, group_tasks in groups.items():
        conv = convs.get(conv_id)
        if conv is None:
            # Conversation missing or in another guild: don't leak it.
            for t in group_tasks:
                t["conversation_id"] = None
            ungrouped.extend(group_tasks)
            continue
        has_live = any(t["state"] not in TERMINAL_STATES for t in group_tasks)
        activity = conv.updated_at or conv.created_at
        entries.append(
            (
                conv.status == "active" and has_live,
                activity,
                {
                    "id": conv.id,
                    "name": conv.name,
                    "status": conv.status,
                    "created_at": conv.created_at,
                    "updated_at": conv.updated_at,
                    "tasks": _nest_tasks(group_tasks),
                },
            )
        )

    # Active-with-live-tasks first, then most recent activity first.
    entries.sort(key=lambda e: e[1], reverse=True)
    entries.sort(key=lambda e: not e[0])
    ungrouped.sort(key=lambda t: t["created_at"])

    return {"conversations": [e[2] for e in entries], "ungrouped": _nest_tasks(ungrouped)}


@router.post("/guilds/{guild_id}/tasks/{task_id}/redirect")
async def redirect_task_endpoint(
    guild_id: str,
    task_id: str,
    data: RedirectCreate,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Redirect a running task: SIGTERM the Claude subprocess and resume it with new instructions."""
    instructions = data.instructions.strip()
    if not instructions:
        raise HTTPException(status_code=400, detail="instructions required")
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    result = await db.exec(
        select(Task).where(col(Task.id) == task_id, col(Task.guild_id) == guild_pk)
    )
    task = result.one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.state in TERMINAL_STATES:
        raise HTTPException(status_code=409, detail=f"Task is already {task.state}")
    await db.exec(update(Task).where(col(Task.id) == task_id).values(state="working"))
    await db.commit()
    await broadcast_msg(guild_id, TaskRedirectMsg.from_task(task, instructions))
    await broadcast_msg(guild_id, TaskUpdateMsg(taskId=task_id, state="working"))
    return {"status": "redirected", "taskId": task_id}


@router.get("/api/task/{task_id}/log")
async def get_task_log_page(
    task_id: str,
    cursor: LogCursor = 0,
    limit: LogLimit = 1000,
    github_user_id: str = Depends(require_user),
    db: AsyncSession = Depends(get_db_dep),
):
    """Task metadata + one log page for the shareable ``/task/{id}/log`` view.

    Guild-less on purpose: task ids are globally unique, so a commit message can
    link straight to ``/task/t-abc123/log`` without knowing the guild. Membership
    is still enforced — the guild is resolved from the task, then checked.
    Read-only; archival hides tasks from live lists, not from stable log links.
    """
    row = (
        await db.exec(
            select(Task, col(Guild.slug))
            .join(Guild, col(Task.guild_id) == col(Guild.id))
            .where(col(Task.id) == task_id)
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Task not found")
    task, guild_slug = row
    await ensure_membership(db, guild_slug, github_user_id)

    page = await _fetch_log_rows(db, task_id, cursor, limit)
    # Last activity must not depend on which page the viewer is reading.
    updated_at = (
        await db.exec(
            select(col(TaskLog.timestamp))
            .where(col(TaskLog.task_id) == task_id)
            .order_by(col(TaskLog.id).desc())
            .limit(1)
        )
    ).first() or task.created_at

    return {
        "task": {
            "id": task.id,
            "name": task.name,
            "description": task.description,
            "guild_id": guild_slug,
            "worker_id": task.worker_id,
            "state": task.state,
            "completion_reason": task.completion_reason,
            "phase": task.phase,
            "tool": task.tool,
            "model": task.model,
            "branch": task.branch,
            "created_at": task.created_at,
            "updated_at": updated_at,
            "issue_number": task.issue_number,
            "issue_repo": task.issue_repo,
            "issue_title": task.issue_title,
            "pr_url": task.pr_url,
        },
        **page,
    }
