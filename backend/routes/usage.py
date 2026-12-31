"""LLM usage reporting from workers' headless runs.

Workers parse tool output (e.g. ``claude --output-format stream-json``) and
POST per-API-call usage (one record per assistant message) plus a single
``result`` record per run. Rows are stored in ``llm_usage`` and a summary is
broadcast so the frontend can surface live token/cost figures per task.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Literal

from auth_deps import get_guild_pk, require_member, require_worker_or_member_path
from database import get_db_dep
from events import broadcast_msg
from fastapi import APIRouter, Depends, HTTPException
from models import ApiRequestLog, Conversation, ConversationTask, LlmUsage, Task
from pydantic import BaseModel, Field, ValidationError, field_serializer
from sqlmodel import col, or_, select
from sqlmodel.ext.asyncio.session import AsyncSession
from utils import row_to_dict
from ws_types import ClaudeUsageMsg

router = APIRouter()
logger = logging.getLogger(__name__)


class UsageRecord(BaseModel):
    kind: str  # "run_start" | "api_call" | "result"
    call_index: int | None = None
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cost_usd: float | None = None
    num_turns: int | None = None
    stop_reason: str | None = None


class UsageReport(BaseModel):
    task_id: str | None = None
    worker_id: str | None = None
    session_id: str | None = None
    # Tool runner that produced this usage (e.g. "claude", "pi", "codex").
    tool: str = "claude"
    repo: str | None = None
    reporter: str | None = None
    records: list[UsageRecord]


def _summarize(records: list[UsageRecord]) -> dict:
    """Aggregate a batch into a compact summary for the WS broadcast."""
    calls = [r for r in records if r.kind == "api_call"]
    result = next((r for r in records if r.kind == "result"), None)
    summed_input = sum(r.input_tokens for r in calls)
    summed_output = sum(r.output_tokens for r in calls)
    summed_cache_read = sum(r.cache_read_input_tokens for r in calls)
    summed_cache_creation = sum(r.cache_creation_input_tokens for r in calls)
    return {
        "apiCalls": len(calls),
        "summedInputTokens": summed_input,
        "summedOutputTokens": summed_output,
        "summedCacheReadTokens": summed_cache_read,
        "summedCacheCreationTokens": summed_cache_creation,
        # Claude's self-reported result figures (may disagree with the sums above).
        "reportedInputTokens": result.input_tokens if result else None,
        "reportedOutputTokens": result.output_tokens if result else None,
        "reportedCacheReadTokens": result.cache_read_input_tokens if result else None,
        "reportedCacheCreationTokens": result.cache_creation_input_tokens if result else None,
        "costUsd": result.cost_usd if result else None,
        "numTurns": result.num_turns if result else None,
        "stopReason": result.stop_reason if result else None,
    }


class UsageStoredResponse(BaseModel):
    stored: int


class UsageRow(UsageRecord):
    id: int
    guild_id: int
    task_id: str | None
    worker_id: str | None
    session_id: str | None
    tool: str
    repo: str | None
    reporter: str | None
    created_at: datetime

    @field_serializer("created_at")
    def serialize_created_at(self, value: datetime) -> str:
        # Preserve jsonable_encoder's UTC offset rather than changing it to Z.
        return value.isoformat()


@router.post("/guilds/{guild_id}/usage", response_model=UsageStoredResponse)
async def report_usage(
    guild_id: str,
    data: UsageReport,
    principal: str = Depends(require_worker_or_member_path),
    db: AsyncSession = Depends(get_db_dep),
):
    """Persist a batch of usage records for a task run and broadcast a summary."""
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    if not data.records:
        return {"stored": 0}

    created_at = datetime.now(UTC)
    for rec in data.records:
        db.add(
            LlmUsage(
                guild_id=guild_pk,
                task_id=data.task_id,
                worker_id=data.worker_id,
                session_id=data.session_id,
                tool=data.tool,
                kind=rec.kind,
                call_index=rec.call_index,
                model=rec.model,
                input_tokens=rec.input_tokens,
                output_tokens=rec.output_tokens,
                cache_read_input_tokens=rec.cache_read_input_tokens,
                cache_creation_input_tokens=rec.cache_creation_input_tokens,
                cost_usd=rec.cost_usd,
                num_turns=rec.num_turns,
                stop_reason=rec.stop_reason,
                repo=data.repo,
                reporter=data.reporter,
                created_at=created_at,
            )
        )
    await db.commit()

    try:
        usage_msg = ClaudeUsageMsg(
            taskId=data.task_id,
            workerId=data.worker_id,
            sessionId=data.session_id,
            tool=data.tool,
            model=next((r.model for r in data.records if r.model), None),
            repo=data.repo,
            reporter=data.reporter,
            **_summarize(data.records),
        )
    except ValidationError as exc:
        logger.error("Failed to construct ClaudeUsageMsg for guild %s: %s", guild_id, exc)
        return {"stored": len(data.records)}
    await broadcast_msg(guild_id, usage_msg)
    return {"stored": len(data.records)}


@router.get("/guilds/{guild_id}/usage", response_model=list[UsageRow])
async def list_usage(
    guild_id: str,
    task_id: str | None = None,
    limit: int = 500,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """List usage rows for a guild, most recent first (optionally one task)."""
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    query = select(LlmUsage).where(col(LlmUsage.guild_id) == guild_pk)
    if task_id is not None:
        query = query.where(col(LlmUsage.task_id) == task_id)
    query = query.order_by(col(LlmUsage.id).desc()).limit(min(limit, 2000))
    result = await db.exec(query)
    return [row_to_dict(r) for r in result.all()]


class UsageContribution(BaseModel):
    id: str
    source: Literal["worker", "foreman"]
    task_id: str | None
    session_id: str | None
    model: str | None
    models: list[str] = Field(default_factory=list)
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    estimated_cost: float | None
    pricing_complete: bool
    usage_complete: bool


class UsageSummary(BaseModel):
    currency: Literal["USD"] = "USD"
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    estimated_cost: float | None
    known_cost: float | None
    pricing_complete: bool
    usage_complete: bool
    contributions: list[UsageContribution]


def _worker_contribution(rows: list[LlmUsage]) -> UsageContribution:
    calls = [row for row in rows if row.kind == "api_call"]
    result = rows[-1] if rows[-1].kind == "result" else None
    token_rows = calls or ([result] if result else [])
    models = sorted({row.model for row in token_rows if row.model})
    input_tokens = sum(row.input_tokens for row in token_rows)
    output_tokens = sum(row.output_tokens for row in token_rows)
    cache_read = sum(row.cache_read_input_tokens for row in token_rows)
    cache_write = sum(row.cache_creation_input_tokens for row in token_rows)
    cost = result.cost_usd if result else None
    return UsageContribution(
        id=f"worker:{rows[0].id}",
        source="worker",
        task_id=rows[0].task_id,
        session_id=rows[0].session_id,
        model=models[0] if len(models) == 1 else None,
        models=models,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        estimated_cost=cost,
        pricing_complete=cost is not None,
        # Historical reports lack invocation boundaries and may contain partial Pi totals.
        usage_complete=rows[0].kind == "run_start"
        and result is not None
        and result.stop_reason != "usage_incomplete"
        and bool(calls or input_tokens + output_tokens + cache_read + cache_write or cost == 0),
    )


def _worker_contributions(rows: list[LlmUsage]) -> list[UsageContribution]:
    # POST stamps a batch once; session IDs persist across follow-ups, not just one run.
    batches: dict[tuple, list[LlmUsage]] = {}
    for row in rows:
        key = (row.task_id, row.worker_id, row.session_id, row.tool, row.created_at)
        batches.setdefault(key, []).append(row)
    contributions = []
    for batch in batches.values():
        run: list[LlmUsage] = []
        for row in batch:
            if row.kind == "run_start":
                if run:
                    contributions.append(_worker_contribution(run))
                run = [row]
                continue
            if row.kind not in {"api_call", "result"}:
                continue
            run.append(row)
            # Retries can put several runs (each ending in a result) in one batch.
            if row.kind == "result":
                contributions.append(_worker_contribution(run))
                run = []
        if run:
            contributions.append(_worker_contribution(run))
    return contributions


@router.get("/guilds/{guild_id}/usage/summary", response_model=UsageSummary)
async def usage_summary(
    guild_id: str,
    task_id: str | None = None,
    conversation_id: int | None = None,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """Return a full stored snapshot, selecting exactly one task or conversation.

    Calls supply worker tokens; the run result supplies cost (never added to call
    tokens). Result-only runs fall back to result tokens. Mixed-model runs retain
    their model list without allocating the result's cost to individual models.
    Run-start markers preserve interrupted invocations; historical unmarked runs
    remain incomplete because their aggregate coverage cannot be established.
    Foreman uses normalized audit columns; no server pricing source exists, so
    its cost is unknown. known_cost retains priced worker subtotals even when
    estimated_cost is withheld for incomplete pricing or usage.
    """
    if (task_id is None) == (conversation_id is None):
        raise HTTPException(
            status_code=422, detail="Provide exactly one task_id or conversation_id"
        )
    guild_pk = await get_guild_pk(db, guild_id)
    if guild_pk is None:
        raise HTTPException(status_code=404, detail="Guild not found")
    tasks = select(col(Task.id)).where(col(Task.guild_id) == guild_pk)
    if task_id is not None:
        tasks = tasks.where(col(Task.id) == task_id)
        if (await db.exec(tasks)).first() is None:
            raise HTTPException(status_code=404, detail="Task not found")
        foreman_scope = col(ApiRequestLog.task_id) == task_id
    else:
        conversation = await db.exec(
            select(col(Conversation.id)).where(
                col(Conversation.id) == conversation_id, col(Conversation.guild_id) == guild_pk
            )
        )
        if conversation.first() is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        # IN avoids multiplying usage by shared/duplicate conversation-task links.
        tasks = tasks.where(
            col(Task.id).in_(
                select(col(ConversationTask.task_id)).where(
                    col(ConversationTask.conversation_id) == conversation_id
                )
            )
        )
        foreman_scope = or_(
            col(ApiRequestLog.conversation_id) == conversation_id,
            col(ApiRequestLog.task_id).in_(tasks),
        )
    worker_rows = await db.exec(
        select(LlmUsage)
        .where(col(LlmUsage.guild_id) == guild_pk, col(LlmUsage.task_id).in_(tasks))
        .order_by(col(LlmUsage.id))
    )
    contributions = _worker_contributions(list(worker_rows.all()))
    foreman_rows = await db.exec(
        select(ApiRequestLog)
        .where(col(ApiRequestLog.guild_id) == guild_pk, foreman_scope)
        .order_by(col(ApiRequestLog.id))
    )
    for row in foreman_rows.all():
        contributions.append(
            UsageContribution(
                id=f"foreman:{row.id}",
                source="foreman",
                task_id=row.task_id,
                session_id=None,
                model=row.model,
                models=[row.model] if row.model else [],
                input_tokens=row.input_tokens or 0,
                output_tokens=row.output_tokens or 0,
                cache_read_tokens=row.cache_read_tokens or 0,
                cache_write_tokens=row.cache_write_tokens or 0,
                estimated_cost=None,
                pricing_complete=False,
                usage_complete=row.completed_at is not None
                and row.input_tokens is not None
                and row.output_tokens is not None,
            )
        )
    pricing_complete = bool(contributions) and all(c.pricing_complete for c in contributions)
    usage_complete = bool(contributions) and all(c.usage_complete for c in contributions)
    costs = [c.estimated_cost for c in contributions if c.estimated_cost is not None]
    known_cost = sum(costs) if costs else None
    return UsageSummary(
        input_tokens=sum(c.input_tokens for c in contributions),
        output_tokens=sum(c.output_tokens for c in contributions),
        cache_read_tokens=sum(c.cache_read_tokens for c in contributions),
        cache_write_tokens=sum(c.cache_write_tokens for c in contributions),
        estimated_cost=known_cost if pricing_complete and usage_complete else None,
        known_cost=known_cost,
        pricing_complete=pricing_complete,
        usage_complete=usage_complete,
        contributions=contributions,
    )
