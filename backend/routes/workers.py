"""Worker registration, container spawn, task assignment, and worker messaging.

Note: a ``Worker`` row is the persistent identity for one running worker
process; an ``Agent`` row is its live WebSocket presence, created only when
the worker process connects via WebSocket (``join`` message in ws_handlers.py).
"""

from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import secrets
import string
from datetime import UTC, datetime
from typing import Literal

import worker_runtime
from auth_deps import get_guild_pk, http_bearer, require_member
from database import get_db_dep
from db.github_events import link_task_context
from events import broadcast_msg, emit_terminal_line
from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from foreman.conversation_service import resolve_conversation_id
from guild_settings import get_guild_pre_agents_prompt
from models import ConversationTask, Task, Worker, WorkerEnrollment
from pydantic import BaseModel, field_serializer, field_validator
from spawn_config import SpawnLayer, get_spawn_row, resolve_spawn, row_to_layer, upsert_spawn_row
from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from util.tasks import spawn
from utils import (
    build_spawn_worker_env,
    mask_secret,
    row_to_dict,
    worker_display_name,
)
from worker_lifecycle import (
    check_worker_spawn_cooldown,
    force_kill_worker_if_unresponsive,
    generate_worker_id,
    record_worker_spawn,
)
from ws_handlers import _resolve_user_identifier
from ws_types import TaskAssignedMsg, WorkerMessageMsg, WorkerShutdownMsg

logger = logging.getLogger(__name__)
router = APIRouter()


class WorkerRegistrationResponse(BaseModel):
    id: str
    name: str | None
    repos: list[str]
    org: str | None
    created_at: datetime
    auth_token: str

    @field_serializer("created_at")
    def serialize_created_at(self, value: datetime) -> str:
        # Keep the dict response's ISO offset rather than changing UTC to Z.
        return value.isoformat()


class WorkerEnrollmentConfigResponse(BaseModel):
    issuer: str
    audience: str


class PendingWorkerEnrollmentResponse(BaseModel):
    id: str
    status: Literal["pending"]


class ApprovedWorkerEnrollmentResponse(WorkerRegistrationResponse):
    status: Literal["approved"]


class WorkerEnrollmentResponse(BaseModel):
    id: str
    guild_id: int
    issuer: str
    subject: str
    status: str
    repos: str
    org: str | None
    hostname: str | None
    created_at: datetime
    approved_by: str | None
    worker_id: str | None


class WorkerEnrollmentDecisionResponse(BaseModel):
    id: str
    status: Literal["approved", "rejected"]


class SpawnWorkerResponse(BaseModel):
    worker_id: str
    container_id: str
    runtime: str


class MaskedSpawnEnvVar(BaseModel):
    key: str
    masked_value: str


class SpawnCredentialsResponse(BaseModel):
    guild_env_vars: list[MaskedSpawnEnvVar]
    guild_tool_env_vars: dict[str, list[MaskedSpawnEnvVar]]


class WorkerCapabilityModel(BaseModel):
    provider: str
    id: str
    name: str


class WorkerCapabilitiesResponse(BaseModel):
    tool: str | None
    tools: list[str]
    models: dict[str, list[WorkerCapabilityModel]]


class AssignedWorkerTaskResponse(BaseModel):
    id: str
    worker_id: str
    state: Literal["pending"]


class WorkerTaskResponse(BaseModel):
    id: str
    worker_id: str | None
    guild_id: int
    description: str
    tool: str
    task_type: str
    model: str | None
    provider: str | None
    issue_number: int | None
    issue_repo: str | None
    issue_state: str | None
    issue_title: str | None
    state: str
    completion_reason: str | None
    branch: str | None
    worktree_path: str | None
    pr_url: str | None
    pr_number: int | None
    pr_repo: str | None
    created_at: datetime
    finished_at: datetime | None
    name: str | None
    parent_task_id: str | None
    phase: str | None
    user_id: str | None
    model_tier: str | None
    session_id: str | None
    thread_id: str | None

    @field_serializer("created_at", "finished_at")
    def serialize_datetime(self, value: datetime | None) -> str | None:
        # row_to_dict used jsonable_encoder's isoformat, including the UTC offset.
        return value.isoformat() if value is not None else None


class SpawnDefaultsResponse(BaseModel):
    repos: list[str]
    tools: list[str]
    agent_count: int | None


class SpawnSettingsSavedResponse(BaseModel):
    status: Literal["saved"]


class WorkerMessageResponse(BaseModel):
    status: Literal["sent"]


class WorkerShutdownResponse(BaseModel):
    status: Literal["shutdown-signalled"]


class WorkerCreate(BaseModel):
    repos: list[str] = []  # ["owner/repo", ...]
    # Optional GitHub org. When set the worker accepts any task for <org>/* and
    # clones repos lazily. May be used alongside or instead of repos.
    org: str | None = None
    github_token: str | None = None
    hostname: str | None = None
    # Legacy registration attribution hint; DNSid enrollment uses the approving owner.
    user: str | None = None


class WorkerEnrollmentRequest(WorkerCreate):
    worker_id: str | None = None
    dnsid_domain: str | None = None


_MAX_ENV_VARS = 20
_MAX_ENV_VALUE_LEN = 4096


class SpawnWorkerRequest(BaseModel):
    repos: list[str] = []
    name: str | None = None
    tools: list[str] | None = None
    agent_count: int | None = None
    env_vars: dict[str, str] | None = None
    # Guild-level foreman_config.env_vars keys to drop from this spawn only (the
    # guild's stored credentials are unchanged). Lets an operator see what a
    # worker would inherit and opt individual ones out for a single launch.
    exclude_env_keys: list[str] | None = None

    @field_validator("env_vars")
    @classmethod
    def validate_env_vars(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        if v is None:
            return v
        if len(v) > _MAX_ENV_VARS:
            raise ValueError(f"Too many env vars (max {_MAX_ENV_VARS})")
        for key, value in v.items():
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
                raise ValueError(
                    f"Invalid env var key: {key!r}. Keys must match ^[A-Za-z_][A-Za-z0-9_]*$"
                )
            if len(value) > _MAX_ENV_VALUE_LEN:
                raise ValueError(
                    f"Env var value for {key!r} exceeds max length ({_MAX_ENV_VALUE_LEN} chars)"
                )
        return v

    @field_validator("exclude_env_keys")
    @classmethod
    def validate_exclude_env_keys(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return v
        if len(v) > _MAX_ENV_VARS:
            raise ValueError(f"Too many excluded env keys (max {_MAX_ENV_VARS})")
        for key in v:
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
                raise ValueError(
                    f"Invalid env var key: {key!r}. Keys must match ^[A-Za-z_][A-Za-z0-9_]*$"
                )
        return v


class SaveSpawnDefaultsRequest(BaseModel):
    """Guild-level spawn baseline. A full-replace PUT (no partial semantics)."""

    repos: list[str] = []
    tools: list[str] = []
    agent_count: int | None = None

    @field_validator("agent_count")
    @classmethod
    def validate_agent_count(cls, v: int | None) -> int | None:
        if v is not None and not (1 <= v <= 16):
            raise ValueError("agent_count must be between 1 and 16")
        return v


class TaskCreate(BaseModel):
    description: str
    name: str | None = None
    tool: str = "pi"  # "claude" | "codex" | "pi"
    task_type: str = "standard"  # "standard" | "interactive"
    model: str | None = None
    provider: str | None = None
    issue_number: int | None = None
    issue_repo: str | None = None
    pr_number: int | None = None
    pr_repo: str | None = None
    repos: list[str] = []
    parent_task_id: str | None = None
    phase: str | None = "execute"


class WorkerMessage(BaseModel):
    message: str
    # Optional target task. A worker runs several agents at once, so a message
    # without one is only delivered when exactly one of them is running.
    task_id: str | None = None


@router.post("/guilds/{guild_id}/workers", response_model=WorkerRegistrationResponse)
async def create_worker(
    guild_id: str,
    data: WorkerCreate,
    db: AsyncSession = Depends(get_db_dep),
):
    """Register a worker agent. The actual worker process must connect via WebSocket
    using the returned id (see the standalone /worker package).

    The response includes an ``auth_token`` the worker must present as a Bearer
    credential when fetching guild secrets (Claude/GitHub creds). The token is
    only returned here — there is no read-after-create endpoint by design, so
    losing it means re-registering."""
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    user_id = await _resolve_user_identifier(db, data.user) if data.user else None
    worker = await _new_worker(db, guild_pk, data, user_id)
    await db.commit()
    return _registration_response(worker)


async def _new_worker(
    db: AsyncSession, guild_pk: int, data: WorkerCreate, user_id: str | None
) -> Worker:
    worker_id = await generate_worker_id(db)
    worker = Worker(
        id=worker_id,
        guild_id=guild_pk,
        repos=json.dumps(data.repos),
        org=data.org,
        state="offline",
        created_at=datetime.now(UTC),
        user_id=user_id,
        auth_token=secrets.token_urlsafe(32),
        name=worker_display_name(worker_id, data.hostname),
        hostname=data.hostname,
    )
    db.add(worker)
    return worker


def _registration_response(worker: Worker) -> dict:
    return {
        "id": worker.id,
        "name": worker.name,
        "repos": json.loads(worker.repos),
        "org": worker.org,
        "created_at": worker.created_at,
        "auth_token": worker.auth_token,
    }


@router.get(
    "/guilds/{guild_id}/worker-enrollment-config", response_model=WorkerEnrollmentConfigResponse
)
async def worker_enrollment_config(guild_id: str, db: AsyncSession = Depends(get_db_dep)):
    from worker_enrollment import enrollment_config

    config = enrollment_config(guild_id)
    if await get_guild_pk(db, guild_id) is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    return config


@router.post(
    "/guilds/{guild_id}/worker-enrollments",
    response_model=PendingWorkerEnrollmentResponse | ApprovedWorkerEnrollmentResponse,
)
async def enroll_worker(
    guild_id: str,
    data: WorkerEnrollmentRequest,
    credentials: HTTPAuthorizationCredentials | None = Depends(http_bearer),
    db: AsyncSession = Depends(get_db_dep),
):
    from worker_enrollment import verify_enrollment_token

    issuer, subject = await verify_enrollment_token(
        guild_id, credentials.credentials if credentials else None
    )
    if data.dnsid_domain is not None and (
        data.dnsid_domain.lower().rstrip(".") != subject.lower().rstrip(".")
    ):
        raise HTTPException(status_code=403, detail="Worker enrollment identity mismatch")
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    if data.worker_id is None:
        # A pending identity has no Worker row, token, or live agent identity.
        await db.exec(
            pg_insert(WorkerEnrollment)
            .values(
                id="en-" + secrets.token_hex(12),
                guild_id=guild_pk,
                issuer=issuer,
                subject=subject,
                status="pending",
                repos=json.dumps(data.repos),
                org=data.org,
                hostname=data.hostname,
                created_at=datetime.now(UTC),
            )
            .on_conflict_do_nothing(index_elements=["guild_id", "issuer", "subject"])
        )
    result = await db.exec(
        select(WorkerEnrollment)
        .where(
            col(WorkerEnrollment.guild_id) == guild_pk,
            col(WorkerEnrollment.issuer) == issuer,
            col(WorkerEnrollment.subject) == subject,
        )
        .with_for_update()
    )
    enrollment = result.one_or_none()
    # A configured ID asserts an existing claim; it never authorizes a new one.
    if data.worker_id is not None and (
        enrollment is None
        or enrollment.status != "approved"
        or enrollment.worker_id != data.worker_id
    ):
        raise HTTPException(status_code=403, detail="Worker enrollment does not match worker ID")
    if enrollment.status == "rejected":
        raise HTTPException(status_code=403, detail="Worker enrollment rejected")
    if enrollment.status == "approved":
        if enrollment.worker_id:
            worker = await db.get(Worker, enrollment.worker_id)
            if worker is None or worker.disabled or not worker.auth_token:
                raise HTTPException(status_code=403, detail="Enrolled worker is unavailable")
        else:
            worker = await _new_worker(
                db,
                guild_pk,
                WorkerCreate(
                    repos=json.loads(enrollment.repos),
                    org=enrollment.org,
                    hostname=enrollment.hostname,
                ),
                enrollment.approved_by,
            )
            await db.flush()
            enrollment.worker_id = worker.id
            db.add(enrollment)
        await db.commit()
        return {"status": "approved", **_registration_response(worker)}
    await db.commit()
    return {"id": enrollment.id, "status": "pending"}


@router.get("/guilds/{guild_id}/worker-enrollments", response_model=list[WorkerEnrollmentResponse])
async def list_worker_enrollments(
    guild_id: str,
    _owner: str = Depends(require_member("owner")),
    db: AsyncSession = Depends(get_db_dep),
):
    guild_pk = await get_guild_pk(db, guild_id)
    result = await db.exec(
        select(WorkerEnrollment).where(col(WorkerEnrollment.guild_id) == guild_pk)
    )
    return result.all()


class EnrollmentDecision(BaseModel):
    approve: bool


@router.post(
    "/guilds/{guild_id}/worker-enrollments/{enrollment_id}/decision",
    response_model=WorkerEnrollmentDecisionResponse,
)
async def decide_worker_enrollment(
    guild_id: str,
    enrollment_id: str,
    decision: EnrollmentDecision,
    owner: str = Depends(require_member("owner")),
    db: AsyncSession = Depends(get_db_dep),
):
    guild_pk = await get_guild_pk(db, guild_id)
    result = await db.exec(
        select(WorkerEnrollment)
        .where(
            col(WorkerEnrollment.id) == enrollment_id,
            col(WorkerEnrollment.guild_id) == guild_pk,
        )
        .with_for_update()
    )
    enrollment = result.one_or_none()
    if enrollment is None:
        raise HTTPException(status_code=404, detail="Enrollment not found")
    if enrollment.status != "pending":
        raise HTTPException(status_code=409, detail="Enrollment already decided")
    enrollment.status = "approved" if decision.approve else "rejected"
    enrollment.approved_by = owner if decision.approve else None
    db.add(enrollment)
    await db.commit()
    return {"id": enrollment.id, "status": enrollment.status}


@router.post("/guilds/{guild_id}/spawn-worker", response_model=SpawnWorkerResponse)
async def spawn_worker_container(
    guild_id: str,
    data: SpawnWorkerRequest,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Start a new worker container.

    Uses the runtime selected by ``worker_runtime``: the mounted Docker socket
    in docker-compose/local dev, or ECS RunTask when the backend runs on
    Fargate (ECS_CLUSTER_NAME + ECS_WORKER_TASK_DEFINITION set).
    """
    try:
        await worker_runtime.check_runtime_available()
    except worker_runtime.WorkerSpawnError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))

    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")

    remaining = await check_worker_spawn_cooldown(db, guild_pk)
    if remaining is not None:
        minutes = max(1, math.ceil(remaining.total_seconds() / 60))
        raise HTTPException(
            status_code=429,
            detail=(
                "Worker spawn cooldown active. Try again in "
                f"{minutes} minute{'s' if minutes != 1 else ''}."
            ),
        )

    # One resolution path (see spawn_config): request args override this user's
    # spawn_settings override over the guild baseline. The empty-value guard and
    # the guild/user env merge all live in resolve_spawn now.
    resolved = await resolve_spawn(
        db,
        guild_pk,
        github_user_id,
        SpawnLayer(
            repos=data.repos or None,
            tools=data.tools or None,
            agent_count=data.agent_count,
            env_vars=data.env_vars or None,
        ),
    )
    # exclude_env_keys drops specific keys from the resolved worker env for this
    # spawn only (the UI's per-spawn opt-out). A key the caller also set
    # explicitly in this request is a deliberate replacement, not an exclusion,
    # so it survives.
    excluded_keys = sorted(set(data.exclude_env_keys or []) - set(data.env_vars or {}))
    for k in excluded_keys:
        resolved.env_vars.pop(k, None)

    # Pre-register the worker so the container inherits a known worker_id and
    # can skip self-registration on startup.
    worker_id = await generate_worker_id(db)
    auth_token = secrets.token_urlsafe(32)
    worker_name = data.name or worker_display_name(worker_id, None)
    db.add(
        Worker(
            id=worker_id,
            guild_id=guild_pk,
            repos=json.dumps(resolved.repos),
            state="offline",
            created_at=datetime.now(UTC),
            auth_token=auth_token,
            name=worker_name,
            user_id=github_user_id,
            # Recorded so the worker's startup fetch of /foreman/env-vars can't
            # re-supply what this launch opted out of.
            excluded_env_keys=excluded_keys or None,
        )
    )
    await db.commit()
    # TODO: If the process crashes between this commit and the docker run below,
    # the row is left in "offline" state indefinitely (orphaned).  A background
    # job or TTL-based cleanup should set stale "offline"/"pending" rows older
    # than ~5 minutes to "spawn_failed".

    env = build_spawn_worker_env(
        guild_id=guild_id,
        repos=resolved.repos,
        worker_name=worker_name,
        source_env=dict(os.environ),
        worker_id=worker_id,
        auth_token=auth_token,
        agent_count=resolved.agent_count,
        tools=resolved.tools or None,
        extra_env=resolved.env_vars or None,
    )

    try:
        spawned = await worker_runtime.start_worker_container(env=env, guild_id=guild_id)
    except worker_runtime.WorkerSpawnError as e:
        await db.exec(
            update(Worker).where(col(Worker.id) == worker_id).values(state="spawn_failed")
        )
        await db.commit()
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except Exception as e:
        await db.exec(
            update(Worker).where(col(Worker.id) == worker_id).values(state="spawn_failed")
        )
        await db.commit()
        raise HTTPException(status_code=500, detail=f"Failed to start container: {e}")

    # Persist the spawn handle and version so the lifecycle module can
    # force-kill this container/task if the backend is redeployed at a
    # different version (or the worker idles past the reap timeout).
    await record_worker_spawn(
        db,
        worker_id,
        spawned.handle,
    )

    return {
        "worker_id": worker_id,
        "container_id": spawned.short_id,
        "runtime": spawned.runtime,
    }


@router.get("/guilds/{guild_id}/spawn-credentials", response_model=SpawnCredentialsResponse)
async def get_spawn_credentials(
    guild_id: str,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Return masked credential status for the spawn form — never raw values.

    Covers the guild's forwarded ``foreman_config.env_vars`` (only vars marked
    ``forward=True`` reach a worker; merged into every spawn unless excluded
    via ``exclude_env_keys`` on POST /spawn-worker). Lets an operator see,
    before launching, what a worker will have access to without exposing the
    underlying secret values.

    ``guild_env_vars`` is the **guild baseline only**, deliberately not the
    resolved merge: the spawn form shows the caller's own saved vars separately
    (in clear text, from /spawn-settings) so they stay editable, and needs the
    baseline on its own to mark which of them override a guild credential.
    ``guild_tool_env_vars`` is the same for the guild's per-tool scoped vars.
    """
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    baseline = row_to_layer(await get_spawn_row(db, guild_pk, None))
    guild_env_vars = [
        {"key": k, "masked_value": mask_secret(v or "")}
        for k, v in sorted(((baseline.env_vars if baseline else None) or {}).items())
    ]
    guild_tool_env_vars = {
        tool: [{"key": k, "masked_value": mask_secret(v or "")} for k, v in sorted(kv.items())]
        for tool, kv in sorted(((baseline.tool_env_vars if baseline else None) or {}).items())
        if kv
    }
    return {"guild_env_vars": guild_env_vars, "guild_tool_env_vars": guild_tool_env_vars}


@router.get(
    "/guilds/{guild_id}/workers/{worker_id}/capabilities", response_model=WorkerCapabilitiesResponse
)
async def get_worker_capabilities(
    guild_id: str,
    worker_id: str,
    _user: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    result = await db.exec(
        select(Worker).where(col(Worker.id) == worker_id, col(Worker.guild_id) == guild_pk)
    )
    worker = result.one_or_none()
    if worker is None:
        raise HTTPException(status_code=404, detail="Worker not found")
    return {
        "tool": worker.tool,
        "tools": json.loads(worker.tools),
        "models": {
            tool: [{**model, "name": model.get("name") or model["id"]} for model in models]
            for tool, models in (worker.available_models or {}).items()
        },
    }


@router.post(
    "/guilds/{guild_id}/workers/{worker_id}/tasks", response_model=AssignedWorkerTaskResponse
)
async def assign_task(
    guild_id: str,
    worker_id: str,
    data: TaskCreate,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Persist a task and broadcast a task-assigned event for the worker process."""
    task_id = "t-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    created_at = datetime.now(UTC)

    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    result = await db.exec(
        select(col(Worker.disabled), col(Worker.drain_requested_at)).where(
            col(Worker.id) == worker_id, col(Worker.guild_id) == guild_pk
        )
    )
    worker_row = result.one_or_none()
    if not worker_row:
        raise HTTPException(status_code=404, detail="Worker not found")
    if worker_row[0] or worker_row[1] is not None:
        raise HTTPException(status_code=409, detail="Worker is draining and cannot accept tasks")
    name = data.name or data.description[:60]
    # This is a manual, UI-driven assignment rather than a reply within an
    # existing conversation, so get-or-create the caller's conversation
    # (#1300) rather than leaving it unattributed.
    conversation_id = await resolve_conversation_id(db, guild_pk, user_id=github_user_id)
    db.add(
        Task(
            id=task_id,
            worker_id=worker_id,
            guild_id=guild_pk,
            name=name,
            description=data.description,
            tool=data.tool,
            task_type=data.task_type,
            model=data.model,
            provider=data.provider,
            issue_number=data.issue_number,
            issue_repo=data.issue_repo,
            pr_number=data.pr_number,
            pr_repo=data.pr_repo,
            state="pending",
            phase=data.phase or "execute",
            parent_task_id=data.parent_task_id,
            created_at=created_at,
            user_id=github_user_id,
        )
    )
    await db.flush()  # task row must exist before its link (FK)
    if conversation_id is not None:
        db.add(ConversationTask(conversation_id=conversation_id, task_id=task_id))
    await db.flush()
    await link_task_context(db, task_id)  # also link the issue/PR's conversation (#1455)
    await db.commit()

    await broadcast_msg(
        guild_id,
        TaskAssignedMsg(
            workerId=worker_id,
            taskId=task_id,
            name=name,
            description=data.description,
            tool=data.tool,
            taskType=data.task_type,
            model=data.model,
            provider=data.provider,
            phase=data.phase or "execute",
            parentTaskId=data.parent_task_id,
            conversationId=conversation_id,
            issueNumber=data.issue_number,
            issueRepo=data.issue_repo,
            prNumber=data.pr_number,
            prRepo=data.pr_repo,
            repos=data.repos,
            guildPreAgentsPrompt=await get_guild_pre_agents_prompt(guild_id),
        ),
    )

    return {"id": task_id, "worker_id": worker_id, "state": "pending"}


@router.get("/guilds/{guild_id}/workers/{worker_id}/tasks", response_model=list[WorkerTaskResponse])
async def list_tasks(
    guild_id: str,
    worker_id: str,
    db: AsyncSession = Depends(get_db_dep),
):
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    result = await db.exec(
        select(Task)
        .where(
            col(Task.worker_id) == worker_id,
            col(Task.guild_id) == guild_pk,
            col(Task.finished_at).is_(None),
        )
        .order_by(col(Task.created_at).desc())
    )
    return [row_to_dict(t) for t in result.all()]


_MAX_SETTINGS_ENV_VARS = 50
_MAX_SETTINGS_ENV_KEY_LEN = 256
_MAX_SETTINGS_ENV_VALUE_LEN = 1024


class EnvVarPair(BaseModel):
    key: str
    value: str


# The worker tools that can carry a per-tool env override, mirroring the guild
# settings Worker Tools tabs. Unknown tool keys are rejected so the stored map
# can't grow unbounded from a malformed payload.
_SPAWN_TOOLS = ("pi", "claude", "codex")


def _validate_env_pairs(pairs: list[EnvVarPair]) -> list[EnvVarPair]:
    if len(pairs) > _MAX_SETTINGS_ENV_VARS:
        raise ValueError(f"Too many env vars (max {_MAX_SETTINGS_ENV_VARS})")
    for pair in pairs:
        if len(pair.key) > _MAX_SETTINGS_ENV_KEY_LEN:
            raise ValueError(f"Env var key exceeds max length ({_MAX_SETTINGS_ENV_KEY_LEN} chars)")
        if len(pair.value) > _MAX_SETTINGS_ENV_VALUE_LEN:
            raise ValueError("An env var value exceeds the maximum allowed length")
        if pair.key and not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", pair.key):
            raise ValueError(
                f"Invalid env var key: {pair.key!r}. Must match ^[A-Za-z_][A-Za-z0-9_]*$"
            )
    return pairs


class SaveSpawnSettingsRequest(BaseModel):
    # All fields default to empty so a PUT always replaces the full settings object
    # (no partial-update / PATCH semantics).
    repos: list[str] = []
    tools: list[str] = []
    envVars: list[EnvVarPair] = []
    # Default worker-tool provider/model (currently used by Pi when task assignment
    # omits explicit provider/model). Stored in spawn_settings, not foreman_config,
    # because it affects spawned worker behavior.
    provider: str | None = None
    model: str | None = None
    toolDefaults: dict[str, dict[str, str | None]] = {}
    # Per-tool env overrides, {tool: [{key, value}, ...]}. Same shape as the guild
    # settings tool_env_vars; merged in only when that tool spawns for this user.
    toolEnvVars: dict[str, list[EnvVarPair]] = {}

    @field_validator("envVars")
    @classmethod
    def validate_env_var_keys(cls, v: list[EnvVarPair]) -> list[EnvVarPair]:
        return _validate_env_pairs(v)

    @field_validator("toolEnvVars")
    @classmethod
    def validate_tool_env_vars(cls, v: dict[str, list[EnvVarPair]]) -> dict[str, list[EnvVarPair]]:
        for tool, pairs in v.items():
            if tool not in _SPAWN_TOOLS:
                raise ValueError(f"Unknown tool {tool!r}; expected one of {_SPAWN_TOOLS}")
            _validate_env_pairs(pairs)
        return v


class SpawnSettingsResponse(BaseModel):
    repos: list[str] = []
    tools: list[str] = []
    envVars: list[EnvVarPair] = []
    provider: str | None = None
    model: str | None = None
    toolDefaults: dict[str, dict[str, str | None]] = {}
    toolEnvVars: dict[str, list[EnvVarPair]] = {}


@router.get(
    "/guilds/{guild_id}/spawn-settings",
    response_model=SpawnSettingsResponse,
    # No saved row returns {}, whereas a saved row includes explicit nulls.
    response_model_exclude_unset=True,
)
async def get_spawn_settings(
    guild_id: str,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Return the current user's saved spawn-worker settings for this guild."""
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    row = await get_spawn_row(db, guild_pk, github_user_id)
    if row is None:
        return {}
    return {
        "repos": json.loads(row.repos or "[]"),
        "tools": json.loads(row.tools or "[]"),
        "envVars": [{"key": k, "value": v} for k, v in (row.env_vars or {}).items()],
        "provider": row.provider,
        "model": row.model,
        "toolDefaults": row.tool_defaults or {},
        "toolEnvVars": {
            tool: [{"key": k, "value": v} for k, v in (kv or {}).items()]
            for tool, kv in (row.tool_env_vars or {}).items()
        },
    }


@router.put("/guilds/{guild_id}/spawn-settings", response_model=SpawnSettingsSavedResponse)
async def save_spawn_settings(
    guild_id: str,
    data: SaveSpawnSettingsRequest,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Persist the current user's spawn-worker settings for this guild."""
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    # Full-replace PUT semantics: every field is written, so this is the user's
    # complete override row for the guild.
    # TODO: encrypt env var values at rest before production use (tracked in GH issue #537).
    env_vars = {p.key: p.value for p in data.envVars if p.key}
    tool_env_vars = {
        tool: {p.key: p.value for p in pairs if p.key} for tool, pairs in data.toolEnvVars.items()
    }
    # Drop tools that resolved to no vars so the stored map stays clean.
    tool_env_vars = {t: kv for t, kv in tool_env_vars.items() if kv}
    tool_defaults = {
        tool: {k: str(v) for k, v in defaults.items() if v not in (None, "")}
        for tool, defaults in data.toolDefaults.items()
        if tool in _SPAWN_TOOLS
    }
    tool_defaults = {tool: defaults for tool, defaults in tool_defaults.items() if defaults}
    # Back-compat: older clients send generic provider/model for Pi defaults.
    if data.provider or data.model:
        tool_defaults.setdefault("pi", {})
        if data.provider:
            tool_defaults["pi"]["provider"] = data.provider
        if data.model:
            tool_defaults["pi"]["model"] = data.model
    await upsert_spawn_row(
        db,
        guild_pk,
        github_user_id,
        repos=json.dumps(data.repos),
        tools=json.dumps(data.tools),
        env_vars=env_vars,
        tool_env_vars=tool_env_vars,
        provider=data.provider or None,
        model=data.model or None,
        tool_defaults=tool_defaults,
    )
    return {"status": "saved"}


def _spawn_defaults_payload(row) -> dict:
    """Serialise a spawn_settings baseline row (or None) to the wire shape."""
    if row is None:
        return {"repos": [], "tools": [], "agent_count": None}
    return {
        "repos": json.loads(row.repos or "[]"),
        "tools": json.loads(row.tools or "[]"),
        "agent_count": row.agent_count,
    }


@router.get("/guilds/{guild_id}/spawn-defaults", response_model=SpawnDefaultsResponse)
async def get_spawn_defaults(
    guild_id: str,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Return the guild's default spawn parameters (repos, tools, agent_count).

    Readable by any guild member: the per-user spawn form uses these as the
    baseline it lets the caller override. Returns empty defaults when the guild
    has never recorded a spawn and no owner has set them explicitly.
    """
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    row = await get_spawn_row(db, guild_pk, None)
    return _spawn_defaults_payload(row)


@router.put("/guilds/{guild_id}/spawn-defaults", response_model=SpawnDefaultsResponse)
async def save_spawn_defaults(
    guild_id: str,
    data: SaveSpawnDefaultsRequest,
    github_user_id: str = Depends(require_member("owner")),
    db: AsyncSession = Depends(get_db_dep),
):
    """Set the guild's default spawn parameters (owner only).

    These become the baseline the foreman's ``spawn_worker`` tool falls back to
    (via ``resolve_spawn``) and the per-user spawn form pre-fills from. Worker
    spawns no longer write defaults back; this endpoint is the owner's curation
    path for the guild baseline row.
    """
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    row = await upsert_spawn_row(
        db,
        guild_pk,
        None,
        repos=json.dumps(data.repos),
        tools=json.dumps(data.tools),
        agent_count=data.agent_count,
    )
    return _spawn_defaults_payload(row)


@router.post("/guilds/{guild_id}/workers/{worker_id}/message", response_model=WorkerMessageResponse)
async def message_worker(
    guild_id: str,
    worker_id: str,
    data: WorkerMessage,
    github_user_id: str = Depends(require_member()),
):
    """Forward a message to a worker process via its guild WebSocket."""
    text_msg = data.message.strip()
    if not text_msg:
        raise HTTPException(status_code=400, detail="Empty message")

    await emit_terminal_line(guild_id, worker_id, f"[foreman → worker] {text_msg}")
    await broadcast_msg(
        guild_id,
        WorkerMessageMsg(workerId=worker_id, message=text_msg, taskId=data.task_id),
    )
    # "sent", not "delivered": the worker decides whether a running agent matches.
    return {"status": "sent"}


@router.post(
    "/guilds/{guild_id}/workers/{worker_id}/shutdown", response_model=WorkerShutdownResponse
)
async def shutdown_worker_endpoint(
    guild_id: str,
    worker_id: str,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Gracefully shut down a worker process (operator-initiated).

    Mirrors the foreman ``shutdown_worker`` tool so the frontend button drives the
    real shutdown path instead of injecting an English message into a running
    agent: broadcast the ``worker-shutdown`` signal (which the worker turns into a
    graceful ``_initiate_shutdown`` — idle agents stop, busy agents finish their
    current task, then the process exits), mark the worker ``disabled`` so it is
    not respawned on the next backend restart, and schedule a force-kill backstop
    in case the worker never goes offline on its own.
    """
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")

    worker = (
        await db.exec(
            select(col(Worker.id)).where(
                col(Worker.id) == worker_id, col(Worker.guild_id) == guild_pk
            )
        )
    ).one_or_none()
    if worker is None:
        raise HTTPException(status_code=404, detail="Worker not found")

    await broadcast_msg(
        guild_id,
        WorkerShutdownMsg(workerId=worker_id, reason="operator-initiated shutdown"),
    )
    await db.exec(update(Worker).where(col(Worker.id) == worker_id).values(disabled=True))
    await db.commit()
    await emit_terminal_line(guild_id, worker_id, "[operator] graceful shutdown signal sent")
    # Force-kill the container only if it's still not offline after the timeout —
    # see worker_lifecycle.force_kill_worker_if_unresponsive.
    spawn(
        force_kill_worker_if_unresponsive(worker_id),
        name=f"shutdown-escalate:{worker_id}",
    )
    return {"status": "shutdown-signalled"}
