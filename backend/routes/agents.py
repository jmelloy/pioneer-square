"""One-off/interactive agent routes (``/guilds/{gid}/agents/{aid}/run``).

The Run button now creates an interactive task assigned to the selected agent's
worker. The worker owns the Pi process, worktree, logs, cancellation, and
message injection just like normal tasks.
"""

from __future__ import annotations

import random
import string
from datetime import UTC, datetime
from typing import Literal

from agent_runner import RunAgentRequest
from auth_deps import get_guild_pk, require_member
from database import get_db_dep
from events import agent_owners, broadcast_msg, send_ws_message
from fastapi import APIRouter, Depends, HTTPException, WebSocketDisconnect
from foreman.conversation_service import create_conversation
from github_labels import finalize_issue_phase
from guild_settings import get_guild_pre_agents_prompt
from models import Agent, Conversation, Task, link_conversation_task
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, model_validator
from sqlalchemy import update
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from task_actions import claim_task_request
from task_lifecycle import TERMINAL_STATES
from ws_types import PiUiResponseMsg, TaskAssignedMsg, TaskCancelMsg, TaskUpdateMsg

router = APIRouter()


class PiUiQueuedResponse(BaseModel):
    status: Literal["queued"]


class AgentRunStartedResponse(BaseModel):
    status: Literal["started"]
    agentId: str
    taskId: str
    tool: str


class AgentRunStoppedResponse(BaseModel):
    status: Literal["stopped"]
    agentId: str
    taskId: str


class PiUiResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=256)
    value: StrictStr | None = Field(default=None, max_length=1_000_000)
    confirmed: StrictBool | None = None
    cancelled: StrictBool | None = None

    @model_validator(mode="after")
    def validate_response(self):
        if sum(v is not None for v in (self.value, self.confirmed, self.cancelled)) != 1:
            raise ValueError("Supply exactly one of value, confirmed, or cancelled")
        if self.cancelled is False:
            raise ValueError("Cancellation must be true")
        return self


@router.post("/guilds/{guild_id}/tasks/{task_id}/pi-ui-response", response_model=PiUiQueuedResponse)
async def reply_pi_ui(
    guild_id: str,
    task_id: str,
    req: PiUiResponse,
    github_user_id: str = Depends(require_member("owner", "member")),
    db: AsyncSession = Depends(get_db_dep),
):
    guild_pk = await get_guild_pk(db, guild_id)
    task = (
        await db.exec(select(Task).where(col(Task.id) == task_id, col(Task.guild_id) == guild_pk))
    ).one_or_none()
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.tool != "pi" or task.state != "working":
        raise HTTPException(status_code=409, detail="No running Pi task")
    agent = (
        await db.exec(
            select(Agent).where(
                col(Agent.current_task_id) == task_id,
                col(Agent.guild_id) == guild_pk,
                col(Agent.worker_id) == task.worker_id,
            )
        )
    ).first()
    ws = agent_owners.get(agent.id) if agent else None
    if ws is None:
        raise HTTPException(status_code=409, detail="Pi worker is disconnected")
    try:
        # Dialog input can be sensitive: send only to the owning worker, never broadcast/log it.
        await send_ws_message(
            ws,
            PiUiResponseMsg(
                workerId=task.worker_id,
                taskId=task_id,
                response=req.model_dump(exclude_none=True),
            ),
        )
    except (WebSocketDisconnect, RuntimeError, OSError) as exc:
        raise HTTPException(status_code=409, detail="Pi worker is disconnected") from exc
    return {"status": "queued"}


@router.post("/guilds/{guild_id}/agents/{agent_id}/run", response_model=AgentRunStartedResponse)
async def start_agent_run(
    guild_id: str,
    agent_id: str,
    req: RunAgentRequest,
    github_user_id: str = Depends(require_member("owner", "member")),
    db: AsyncSession = Depends(get_db_dep),
):
    """Create an interactive task for the selected agent's worker."""
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")

    agent = (
        await db.exec(
            select(Agent).where(col(Agent.id) == agent_id, col(Agent.guild_id) == guild_pk)
        )
    ).one_or_none()
    if agent is None or not agent.worker_id:
        raise HTTPException(status_code=404, detail="Worker-backed agent not found")
    if not req.prompt.strip():
        raise HTTPException(status_code=400, detail="A prompt is required")
    tool = req.tool.lower()
    if tool not in {"claude", "codex", "pi"}:
        raise HTTPException(status_code=400, detail="Unknown tool")

    task_id = "t-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    if req.request_id is not None:
        previous = await claim_task_request(
            db,
            user_id=github_user_id,
            request_id=req.request_id,
            task_id=task_id,
            payload={
                "guild": guild_pk,
                "agent": agent_id,
                "run": req.model_dump(exclude={"request_id"}),
            },
        )
        if previous:
            return {"status": "started", "agentId": agent_id, "taskId": previous, "tool": tool}
    if agent.state not in ("idle", "error") or agent.current_task_id:
        raise HTTPException(status_code=409, detail="Agent is already running")
    created_at = datetime.now(UTC)
    name = req.prompt[:60]
    if req.conversation_id is not None:
        conversation = (
            await db.exec(
                select(Conversation).where(
                    col(Conversation.id) == req.conversation_id,
                    col(Conversation.guild_id) == guild_pk,
                )
            )
        ).one_or_none()
        if conversation is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
    else:
        # Standalone runs must not inherit unrelated history from the user's latest conversation.
        conversation = await create_conversation(db, guild_pk, github_user_id)
    conversation_id = conversation.id
    db.add(
        Task(
            id=task_id,
            worker_id=agent.worker_id,
            guild_id=guild_pk,
            name=name,
            description=req.prompt,
            tool=tool,
            task_type="interactive",
            model=req.model,
            provider=req.provider,
            state="pending",
            phase="execute",
            created_at=created_at,
            user_id=github_user_id,
        )
    )
    await db.flush()  # task row must exist before its link (FK)
    await db.exec(link_conversation_task(conversation_id, task_id))
    await db.commit()

    await broadcast_msg(
        guild_id,
        TaskAssignedMsg(
            workerId=agent.worker_id,
            taskId=task_id,
            name=name,
            description=req.prompt,
            tool=tool,
            taskType="interactive",
            targetAgentId=agent_id,
            conversationId=conversation_id,
            model=req.model,
            provider=req.provider,
            phase="execute",
            guildPreAgentsPrompt=await get_guild_pre_agents_prompt(guild_id),
        ),
    )
    return {"status": "started", "agentId": agent_id, "taskId": task_id, "tool": tool}


@router.delete("/guilds/{guild_id}/agents/{agent_id}/run", response_model=AgentRunStoppedResponse)
async def stop_agent_run(
    guild_id: str,
    agent_id: str,
    github_user_id: str = Depends(require_member("owner", "member")),
    db: AsyncSession = Depends(get_db_dep),
):
    """Cancel the task currently attached to this agent."""
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    agent = (
        await db.exec(
            select(Agent).where(col(Agent.id) == agent_id, col(Agent.guild_id) == guild_pk)
        )
    ).one_or_none()
    if agent is None or not agent.worker_id or not agent.current_task_id:
        raise HTTPException(status_code=404, detail="No running task for this agent")

    finished_at = datetime.now(UTC)
    result = await db.exec(
        update(Task)
        .where(
            col(Task.id) == agent.current_task_id,
            col(Task.guild_id) == guild_pk,
            col(Task.worker_id) == agent.worker_id,
            col(Task.state).notin_(TERMINAL_STATES),
            col(Task.finished_at).is_(None),
        )
        .values(state="cancelled", finished_at=finished_at)
        .returning(Task)
    )
    task = result.scalar_one_or_none()
    if task is None:
        raise HTTPException(status_code=409, detail="Task is no longer running on this worker")
    await db.commit()
    await finalize_issue_phase(
        guild_id, task.issue_repo, task.issue_number, task.phase, "cancelled"
    )
    await broadcast_msg(
        guild_id,
        TaskCancelMsg(workerId=agent.worker_id, taskId=agent.current_task_id),
    )
    await broadcast_msg(
        guild_id,
        TaskUpdateMsg(
            taskId=agent.current_task_id,
            state="cancelled",
            finishedAt=finished_at.isoformat(),
        ),
    )
    return {"status": "stopped", "agentId": agent_id, "taskId": agent.current_task_id}
