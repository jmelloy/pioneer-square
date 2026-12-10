"""The single per-guild WebSocket endpoint.

Each authenticated browser tab and each worker process opens one connection
to ``/ws/{guild_id}``.  Inbound frames are dispatched into ``ws_handlers``
keyed by the ``type`` field; outbound broadcasts go through ``events.broadcast``.
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import suppress
from datetime import UTC, datetime
from urllib.parse import urlsplit

import anyio
import ws_handlers
from auth_deps import resolve_websocket_principal
from database import get_db
from events import (
    agent_owner_lock,
    agent_owners,
    broadcast_msg,
    connections,
    foreman_connections,
    pending_worker_probes,
)
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from foreman import triggers
from foreman.proxy import fail_pending_for_websocket
from models import Agent, Worker
from sqlalchemy import update
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from ws_types import AgentStateMsg

router = APIRouter()
logger = logging.getLogger(__name__)


async def _touch_agent(
    db, guild_pk: int | None, agent_id: str | None, worker_id: str | None = None
) -> None:
    """Refresh ``last_seen`` for the sender named by an inbound WS frame.

    Agent-scoped frames refresh that agent and its parent worker. Worker-scoped
    frames refresh only the worker row; they do not imply that sibling agent
    slots emitted anything.
    """
    if not guild_pk:
        return
    if not agent_id and not worker_id:
        return
    now = datetime.now(UTC)
    if agent_id:
        if worker_id is None:
            res = await db.exec(
                select(col(Agent.worker_id)).where(
                    col(Agent.id) == agent_id, col(Agent.guild_id) == guild_pk
                )
            )
            worker_id = res.one_or_none()
        await db.exec(
            update(Agent)
            .where(
                col(Agent.id) == agent_id,
                col(Agent.guild_id) == guild_pk,
                col(Agent.worker_id) == worker_id,
            )
            .values(last_seen=now)
        )
    if worker_id:
        await db.exec(
            update(Worker)
            .where(col(Worker.id) == worker_id, col(Worker.guild_id) == guild_pk)
            .values(last_seen=now)
        )
        pending_worker_probes.pop((guild_pk, worker_id), None)
    await db.commit()


@router.websocket("/ws/{guild_id}")
async def websocket_endpoint(websocket: WebSocket, guild_id: str):
    authorization = websocket.headers.get("authorization")
    query_token = websocket.query_params.get("token")
    try:
        origin = websocket.headers.get("origin")
        trusted_origins = os.environ.get("PIONEER_WS_ORIGINS", "").split(",")
        if origin and (
            urlsplit(origin).netloc != websocket.headers.get("host")
            and origin not in trusted_origins
        ):
            raise ValueError("Untrusted origin")
        with anyio.CancelScope(shield=True):
            async with asyncio.timeout(5):
                principal = await resolve_websocket_principal(guild_id, authorization, query_token)
    except Exception:
        await websocket.close(code=4403)
        return

    _guild_pk = principal.guild_pk
    db: AsyncSession = await get_db()
    ctx = ws_handlers.WSContext(
        websocket=websocket,
        guild_id=guild_id,
        guild_pk=_guild_pk,
        db=db,
        ws_user_id=principal.user_id,
        principal=principal,
    )

    async def revalidate() -> None:
        # Bound revocation across backend processes, including idle subscribers.
        while True:
            await asyncio.sleep(5)
            try:
                async with asyncio.timeout(5):
                    current = await resolve_websocket_principal(
                        guild_id, authorization, query_token
                    )
                if current == principal:
                    continue
            except Exception:
                pass
            if websocket in connections.get(guild_id, []):
                connections[guild_id].remove(websocket)
            if foreman_connections.get(guild_id) is websocket:
                foreman_connections.pop(guild_id, None)
                fail_pending_for_websocket(websocket, "proxy authorization revoked")
            await websocket.close(code=4403)
            return

    validator = None
    joined_agents = ctx.joined_agents  # alias for the disconnect cleanup below
    try:
        await websocket.accept()
        connections.setdefault(guild_id, []).append(websocket)
        validator = asyncio.create_task(revalidate())
        while True:
            data = await websocket.receive_json()
            if not await ws_handlers.authorize_message(ctx, data):
                logger.warning(
                    "Security rejection: unauthorized WebSocket message guild=%s kind=%s worker=%s",
                    guild_id,
                    principal.kind,
                    principal.worker_id,
                )
                await websocket.close(code=4403)
                break

            # Refresh last_seen for the inbound frame's sender. Worker-scoped
            # messages only touch Worker.last_seen; agent-scoped messages touch
            # that agent and the parent worker.
            if principal.kind == "worker" and data["type"] != "join":
                await _touch_agent(db, ctx.guild_pk, data.get("agentId"), principal.worker_id)

            await ws_handlers.dispatch(ctx, data)

            # Safety net: a handler that returns with an open (uncommitted)
            # transaction — e.g. an early `return` after a SELECT — would pin
            # this connection's pooled DB connection for the socket's entire
            # lifetime, eventually exhausting the pool. Committed work is
            # already flushed, so this rollback is a no-op for well-behaved
            # handlers and releases the connection for leaky ones.
            await db.rollback()

    except WebSocketDisconnect:
        if guild_id in connections and websocket in connections[guild_id]:
            connections[guild_id].remove(websocket)
    except asyncio.CancelledError:
        # Deferred cancellation from the shielded setup phase (WS closed before
        # setup completed).  Clean up the connection slot and let the finally
        # block handle the rest; do NOT re-raise so sibling connections are not
        # cascade-cancelled by the anyio task group.
        if guild_id in connections and websocket in connections[guild_id]:
            connections[guild_id].remove(websocket)
    except Exception:
        logger.exception("WS handler crashed for guild %s", guild_id)
        if guild_id in connections and websocket in connections[guild_id]:
            connections[guild_id].remove(websocket)
        with suppress(Exception):
            await websocket.close(code=1008)
    finally:
        # Shield the cleanup from anyio cancel-scope cancellation so that
        # db operations and db.close() always run to completion.  Without
        # the shield, a cancelled cancel scope (e.g. TestClient teardown)
        # raises Cancelled inside the asyncpg layer, which then propagates
        # as an unhandled exception from this task and causes the anyio task
        # group to cancel sibling connections.
        with anyio.CancelScope(shield=True):
            if websocket in connections.get(guild_id, []):
                connections[guild_id].remove(websocket)
            if validator:
                validator.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await validator
            try:
                # If this socket was the active external Foreman API proxy,
                # fail any in-flight provider calls owned by it.
                if foreman_connections.get(guild_id) is websocket:
                    foreman_connections.pop(guild_id, None)
                    fail_pending_for_websocket(
                        websocket,
                        f"external foreman API proxy disconnected for guild {guild_id}",
                    )
                    logger.info(
                        "guild=%s external foreman API proxy WS closed (socket disconnect)",
                        guild_id,
                    )

                # Only mark agents offline if this WS is still the current owner.
                # The per-guild lock pairs with handle_join's ownership write so a
                # reconnect's just-installed agent can't be stamped offline by the
                # previous socket's cleanup running concurrently.
                async with agent_owner_lock(guild_id):
                    stale_agents = [
                        aid for aid in joined_agents if agent_owners.get(aid) is websocket
                    ]
                    # Release ownership first so a racing join/reconnect sees a
                    # clean slate even if the DB operations below fail.
                    for agent_id in stale_agents:
                        agent_owners.pop(agent_id, None)
                    # Look up the worker_ids for all stale agents *before* we
                    # modify their rows, so we can update the Worker table with
                    # the correct IDs (worker IDs are "w-…"; agent IDs are
                    # "a-…" — using agent_id as a Worker.id filter never
                    # matched and left zombie workers stuck in "online").
                    stale_worker_ids: set[str] = set()
                    try:
                        if stale_agents:
                            wid_rows = (
                                await db.exec(
                                    select(col(Agent.worker_id)).where(
                                        col(Agent.id).in_(stale_agents),
                                        col(Agent.guild_id) == _guild_pk,
                                        col(Agent.worker_id).isnot(None),
                                    )
                                )
                            ).all()
                            stale_worker_ids = set(wid_rows)
                        for agent_id in stale_agents:
                            await db.exec(
                                update(Agent)
                                .where(col(Agent.id) == agent_id, col(Agent.guild_id) == _guild_pk)
                                .values(state="offline", activity=None, current_task_id=None)
                            )
                        # Mirror into workers table using the real worker IDs.
                        for wid in stale_worker_ids:
                            await db.exec(
                                update(Worker)
                                .where(col(Worker.id) == wid, col(Worker.guild_id) == _guild_pk)
                                .values(state="offline")
                            )
                        if stale_agents:
                            await db.commit()
                    except Exception:
                        # The DB connection may have been closed by a
                        # CancelledError delivered during a handler (e.g.
                        # when a close frame races a db.commit() inside the
                        # message loop). Log and continue so the offline
                        # broadcast below still runs.
                        logger.warning(
                            "WS teardown: DB error for guild %s — stale agents/workers"
                            " may remain online in DB until sweeper runs",
                            guild_id,
                            exc_info=True,
                        )
                for agent_id in stale_agents:
                    await broadcast_msg(
                        guild_id,
                        AgentStateMsg(agentId=agent_id, state="offline"),
                    )
                # Batch all stale-worker notifications into a single foreman
                # trigger so a simultaneous mass-disconnect doesn't stampede
                # the foreman with N concurrent embedded-foreman tasks.
                # Skip workers that already sent reason=shutdown via a graceful
                # worker-disconnect message to avoid double-firing.
                abrupt_worker_ids = stale_worker_ids - ctx.gracefully_disconnected_workers
                if abrupt_worker_ids:
                    await triggers.trigger_foreman(
                        guild_id,
                        "worker-offline",
                        triggers.format_worker_offline_batch_message(abrupt_worker_ids),
                        task_name="foreman.worker-offline:disconnect-batch",
                    )
            finally:
                # If a cancellation was delivered inside a handler (e.g.
                # handle_worker_disconnect) the underlying asyncpg connection
                # may already be closed, making the implicit rollback inside
                # db.close() raise ValueError("Connection closed").  Swallow
                # that so the teardown error doesn't propagate to the test
                # client or the caller.
                try:
                    await db.close()
                except Exception:
                    logger.debug("WS db session close error during teardown", exc_info=True)
