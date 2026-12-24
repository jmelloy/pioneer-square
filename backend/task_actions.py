"""Policy, replay protection and targeted dispatch for human task controls."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Literal
from uuid import UUID

from events import agent_owners, send_ws_message
from fastapi import HTTPException, WebSocket, WebSocketDisconnect
from foreman import triggers
from models import Agent, Task, TaskActionRequest
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from task_lifecycle import TERMINAL_STATES
from ws_types import TaskRedirectMsg, WorkerMessageMsg

TaskAction = Literal["retry", "redirect", "followup", "cancel", "message", "finalize"]


async def task_controls(
    db: AsyncSession, task: Task, *, legacy: bool = False
) -> tuple[list[TaskAction], WebSocket | None]:
    interactive = task.task_type == "interactive"
    if task.state in TERMINAL_STATES:
        if interactive:
            return [], None
        actions: list[TaskAction] = ["followup"]
        if task.state in {"failed", "error"}:
            actions.insert(0, "retry")
        return actions, None
    if task.finished_at is not None:
        return [], None

    actions = []
    ws = None
    can_resume = task.state == "awaiting-review" and task.branch and (interactive or legacy)
    if task.worker_id and (task.state == "working" or can_resume):
        ws = await _task_worker_socket(db, task)
        if ws is not None:
            actions.append("message" if interactive and task.state == "working" else "redirect")
    # Existing worker-pane callers can queue a follow-up mid-run and the legacy
    # finalize endpoint also closes pending or running tasks.
    if not interactive and (task.state == "awaiting-review" or legacy):
        actions.append("followup")
    actions.append("cancel")
    if task.state == "awaiting-review" or legacy:
        actions.append("finalize")
    return actions, ws


async def claim_task_request(
    db: AsyncSession,
    *,
    user_id: str,
    request_id: UUID,
    task_id: str,
    payload: dict,
    pending: bool = False,
) -> str | None:
    """Reserve in the caller's transaction, or return the original task ID on exact replay."""
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    inserted = await db.exec(
        insert(TaskActionRequest)
        .values(
            user_id=user_id,
            request_id=request_id,
            task_id=task_id,
            payload_hash=digest,
            pending=pending,
        )
        .on_conflict_do_nothing()
        .returning(TaskActionRequest.task_id)
    )
    if inserted.scalar_one_or_none() is not None:
        return None
    prior = await db.get(TaskActionRequest, (user_id, request_id))
    if prior is None or prior.payload_hash != digest:
        raise HTTPException(status_code=409, detail="Request ID already used for another action")
    if prior.pending:
        raise HTTPException(status_code=409, detail="Cannot confirm delivery of prior request")
    return prior.task_id


async def _task_worker_socket(db: AsyncSession, task: Task) -> WebSocket | None:
    """A paused session has relinquished its slot; target its original worker instead."""
    stmt = select(Agent.id).where(
        col(Agent.guild_id) == task.guild_id,
        col(Agent.worker_id) == task.worker_id,
        col(Agent.type) == "worker",
        col(Agent.state) != "offline",
    )
    if task.state == "working":
        stmt = stmt.where(col(Agent.current_task_id) == task.id)
    agents = await db.exec(stmt)
    return next((agent_owners[aid] for aid in agents if aid in agent_owners), None)


async def send_task_command(ws: WebSocket, task: Task, action: TaskAction, text: str) -> None:
    message = (
        WorkerMessageMsg(workerId=task.worker_id, taskId=task.id, message=text)
        if action == "message"
        else TaskRedirectMsg.from_task(task, text)
    )
    try:
        await asyncio.wait_for(send_ws_message(ws, message), timeout=5)
    except (WebSocketDisconnect, RuntimeError, OSError) as exc:
        raise HTTPException(status_code=409, detail="Task worker is disconnected") from exc


async def request_foreman_action(
    guild_id: str, user_id: str, task: Task, action: TaskAction, instructions: str
) -> None:
    if action == "retry":
        instructions = f"Retry the original task once: {task.description}\n{instructions}".strip()
    if not task.branch and task.state in TERMINAL_STATES:
        # send_followup requires a branch; failures before the first push have none.
        message = (
            f"[user-followup] Task {task.id} ({task.state}) has no branch. "
            f"Call assign_task with the existing task_id={task.id}, not a new task. "
            f"Instructions: {instructions}"
        )
    else:
        message = triggers.format_user_followup_message(
            task.id, task.state, task.branch, instructions
        )
    try:
        await triggers.trigger_foreman(
            guild_id,
            "user-followup",
            message,
            user_id=user_id,
            task_id=task.id,
            task_name=f"foreman.user-followup:{task.id}",
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="Unable to route task to Foreman") from exc
