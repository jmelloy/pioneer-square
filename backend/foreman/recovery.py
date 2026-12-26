"""Append explicit unknown outcomes; never rerun interrupted tools or rewrite their source."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime

from database import get_db
from foreman.checkpoints import (
    INTERRUPTION_RECORD,
    CheckpointError,
    _active_chain,
    _check_pairs,
    _latest,
    _scope,
    _source_rows,
    project_tool_turns,
)
from models import ForemanTurn
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel.ext.asyncio.session import AsyncSession

logger = logging.getLogger(__name__)
# Separate from other application advisory-lock namespaces.
_RUN_LOCK_NAMESPACE = 0x50534652
_OWNERSHIP_CHECK_INTERVAL = 5


class ConversationOwnershipError(RuntimeError):
    """Execution stopped because another run can now acquire the conversation."""


@dataclass
class _RunOwnership:
    guild_id: str
    conversation_id: int
    connection: AsyncConnection
    mutex: asyncio.Lock = field(default_factory=asyncio.Lock)
    closed: bool = False


_run_ownership: ContextVar[_RunOwnership | None] = ContextVar("foreman_run_ownership", default=None)


@asynccontextmanager
async def turn_write_session(guild_id: str, conversation_id: int | None, fallback=get_db):
    """Write source on the lock-owning connection, never reconnecting a stale owner."""
    ownership = _run_ownership.get()
    if ownership is None or ownership.conversation_id != conversation_id:
        db = await fallback()
        try:
            yield db
        finally:
            await db.close()
        return
    if ownership.guild_id != guild_id:
        raise CheckpointError("Turn write does not belong to the owned guild")
    async with ownership.mutex:
        connection = ownership.connection
        if ownership.closed or connection.closed or connection.invalidated:
            raise ConversationOwnershipError("Conversation run ownership was lost")
        try:
            async with AsyncSession(bind=connection, expire_on_commit=False) as db:
                yield db
        except SQLAlchemyError as exc:
            if connection.invalidated or connection.closed:
                ownership.closed = True
                raise ConversationOwnershipError("Conversation run ownership was lost") from exc
            raise


async def _record_interruptions(guild_id: str, conversation_id: int) -> list[int]:
    async with turn_write_session(guild_id, conversation_id) as db:
        # Serialize short source snapshots and inserts, not external tool execution.
        await db.exec(text("LOCK TABLE foreman_turns IN SHARE ROW EXCLUSIVE MODE"))
        guild_pk = await _scope(db, guild_id, conversation_id)
        rows = await _source_rows(db, guild_pk, conversation_id)
        latest = await _latest(db, guild_pk, conversation_id)
        if latest:
            await _active_chain(db, latest, rows)
        missing = []
        pending = None
        for row in project_tool_turns(rows):
            if pending is not None:
                if row.role == "user" and row.is_tool_response:
                    _check_pairs([pending, row])
                    pending = None
                    continue
                if row.role != "user" or row.is_tool_response:
                    raise CheckpointError("Interrupted tool call is followed by invalid history")
                missing.append(pending)
                pending = None
            if row.role == "assistant":
                try:
                    content = json.loads(row.content_json)
                except (TypeError, ValueError) as exc:
                    raise CheckpointError("Invalid source JSON") from exc
                if isinstance(content, list) and any(
                    isinstance(block, dict) and block.get("type") == "tool_use" for block in content
                ):
                    pending = row
        if pending is not None:
            missing.append(pending)
        records = []
        for call in missing:
            if latest and call.id <= latest.source_end_id:
                raise CheckpointError("Cannot recover a tool call inside committed summary memory")
            records.append(
                ForemanTurn(
                    guild_id=guild_pk,
                    conversation_id=conversation_id,
                    user_id=call.user_id,
                    role="system",
                    parent_id=call.id,
                    content_json=json.dumps(INTERRUPTION_RECORD),
                    created_at=datetime.now(UTC),
                )
            )
        db.add_all(records)
        await db.flush()
        _check_pairs([*rows, *records])
        await db.commit()
        recovered = [call.id for call in missing]
        if recovered:
            logger.warning(
                "guild=%s conversation=%s recorded interrupted tool calls %s; outcomes unknown",
                guild_id,
                conversation_id,
                recovered,
            )
        return recovered


@asynccontextmanager
async def conversation_run_guard(guild_id: str, conversation_id: int | None):
    """Own the conversation through result commit, including across backend replicas."""
    if conversation_id is None:
        yield []
        return
    # A dedicated connection avoids starving journal writes while multiple runs hold locks.
    # Session ownership survives each source-write commit; closing the connection releases it.
    engine = create_async_engine(os.environ["DATABASE_URL"], poolclass=NullPool)
    owner = asyncio.current_task()
    ownership_lost = False
    try:
        async with engine.connect() as connection:
            await connection.execute(
                text("SELECT pg_advisory_lock(:namespace, :conversation)"),
                {"namespace": _RUN_LOCK_NAMESPACE, "conversation": conversation_id},
            )
            await connection.commit()
            ownership = _RunOwnership(guild_id, conversation_id, connection)
            token = _run_ownership.set(ownership)

            async def monitor_ownership():
                nonlocal ownership_lost
                try:
                    while True:
                        await asyncio.sleep(_OWNERSHIP_CHECK_INTERVAL)
                        async with ownership.mutex:
                            await connection.execute(text("SELECT 1"))
                            await connection.commit()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    ownership_lost = True
                    ownership.closed = True
                    logger.exception("conversation=%s lost Foreman run ownership", conversation_id)
                    owner.cancel()

            monitor = asyncio.create_task(monitor_ownership())
            try:
                recovered = []
                if os.environ.get("FOREMAN_TOOL_RECOVERY_ENABLED", "false").lower() == "true":
                    recovered = await _record_interruptions(guild_id, conversation_id)
                yield recovered
            except asyncio.CancelledError:
                if ownership_lost:
                    raise ConversationOwnershipError(
                        "Conversation run ownership was lost; tool outcomes may be unknown"
                    ) from None
                raise
            finally:
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)
                ownership.closed = True
                _run_ownership.reset(token)
    finally:
        await engine.dispose()
