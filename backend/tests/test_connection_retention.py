"""Exercise connection lifetimes with a real, deliberately constrained pool."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import database
import github_sync
import httpx
import pytest
from db import github_cache
from models import GithubRepositorySync, Guild, Task, Worker
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession


@pytest.fixture
async def pooled_sessions(client):
    _, url = client
    engine = create_async_engine(url, pool_size=1, max_overflow=0, pool_timeout=0.25)
    sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    try:
        yield engine.pool, sessions
    finally:
        await engine.dispose()


@pytest.mark.parametrize("upsert", [github_cache.upsert_issue, github_cache.upsert_pr])
async def test_cache_upsert_releases_connection_and_refreshes_row(pooled_sessions, upsert):
    pool, sessions = pooled_sessions
    repo = f"retention/{uuid4().hex}"
    async with sessions() as db:
        row = await upsert(db, repo, {"number": 1, "title": "Original", "state": "open"})
        assert not db.in_transaction()
        assert pool.checkedout() == 0
        assert row.title == "Original"

        updated = await upsert(db, repo, {"number": 1, "title": "Updated", "state": "closed"})
        assert updated is row
        assert updated.title == "Updated"
        assert updated.state == "closed"
        assert not db.in_transaction()
        assert pool.checkedout() == 0


async def test_pagination_does_not_hold_connection_during_http(pooled_sessions, monkeypatch):
    pool, sessions = pooled_sessions
    calls = []

    async def get(self, url, params):
        calls.append((url.rsplit("/", 1)[-1], params["page"]))
        assert pool.checkedout() == 0
        headers = {"Link": f'<{url}?page=2>; rel="next"'} if params["page"] == 1 else {}
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            headers=headers,
            json=[{"number": params["page"], "title": "Item", "state": "open"}],
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    async with sessions() as db, httpx.AsyncClient() as http:
        await github_sync.sync_repo(db, http, f"retention/{uuid4().hex}")
    assert calls == [("issues", 1), ("issues", 2), ("pulls", 1), ("pulls", 2)]
    assert pool.checkedout() == 0


@pytest.mark.parametrize("app_auth", [False, True])
async def test_repository_sync_releases_setup_before_external_io(
    pooled_sessions, monkeypatch, app_auth
):
    pool, sessions = pooled_sessions
    slug = f"retention-{uuid4().hex}"
    repo = f"retention/{uuid4().hex}"
    async with sessions() as db:
        guild = Guild(slug=slug, name="Retention", created_at=datetime.now(UTC), primary_repo=repo)
        db.add(guild)
        await db.commit()
        guild_pk = guild.id

    observations = []

    async def installations(db, pk):
        return ["retention-installation"] if app_auth and pk == guild_pk else []

    async def credentials(guild_slug):
        if guild_slug != slug:
            return None
        observations.append(("credentials", pool.checkedout()))
        # Model the credential helper's independent session: this must be able
        # to acquire the only pool connection while the sync session is alive.
        async with sessions() as db:
            await db.exec(select(Guild.id).where(Guild.id == guild_pk))
        return "token", "user"

    async def installation(db, requested_repo, ids):
        await db.exec(select(Guild.id).where(Guild.id == guild_pk))
        return ids[0]

    def app_token(installation_id):
        observations.append(("app token", pool.checkedout()))
        return "token"

    async def sync(db, http, requested_repo, **kwargs):
        observations.append(("GitHub", pool.checkedout()))

    monkeypatch.setattr(database, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(github_sync, "list_installation_ids", installations)
    monkeypatch.setattr(github_sync, "_guild_github_token", credentials)
    monkeypatch.setattr(github_sync, "resolve_repo_installation", installation)
    monkeypatch.setattr(github_sync, "get_app_installation_token", app_token)
    monkeypatch.setattr(github_sync, "sync_repo", sync)
    try:
        await github_sync.sync_all_repos_once()

        assert observations == [("app token" if app_auth else "credentials", 0), ("GitHub", 0)]
        assert pool.checkedout() == 0
        async with sessions() as db:
            checkpoint = await db.get(GithubRepositorySync, repo)
            assert checkpoint is not None
            assert checkpoint.last_synced_at is not None
    finally:
        # Other sync tests assert the complete checkpoint set in the shared test DB.
        async with sessions() as db:
            await db.exec(delete(GithubRepositorySync).where(GithubRepositorySync.repo == repo))
            await db.commit()


async def test_join_replay_releases_connection_before_prompt_lookup(pooled_sessions, monkeypatch):
    import ws_handlers
    from events import agent_owners
    from ws_types import JoinMsg

    pool, sessions = pooled_sessions
    suffix = uuid4().hex
    slug, worker_id, agent_id = f"retention-{suffix}", f"w-{suffix}", f"a-{suffix}"
    async with sessions() as db:
        guild = Guild(slug=slug, name="Retention", created_at=datetime.now(UTC))
        db.add(guild)
        await db.commit()
        guild_pk = guild.id
        db.add(Worker(id=worker_id, guild_id=guild_pk, created_at=datetime.now(UTC)))
        await db.commit()
        db.add(
            Task(
                id=f"t-{suffix}",
                guild_id=guild_pk,
                worker_id=worker_id,
                name="Replay",
                description="Replay",
                created_at=datetime.now(UTC),
            )
        )
        await db.commit()

    async def prompt(guild_slug):
        assert pool.checkedout() == 0
        async with sessions() as db:
            return (
                await db.exec(select(Guild.pre_agents_prompt).where(Guild.id == guild_pk))
            ).one()

    send = AsyncMock()
    monkeypatch.setattr(ws_handlers, "get_guild_pre_agents_prompt", prompt)
    monkeypatch.setattr(ws_handlers, "send_ws_message", send)
    monkeypatch.setattr(ws_handlers, "broadcast_msg", AsyncMock())
    monkeypatch.setattr(ws_handlers, "ensure_poll_loop", Mock())
    monkeypatch.setattr(ws_handlers, "signal_stale_worker_on_join", AsyncMock())
    try:
        async with sessions() as db:
            ctx = ws_handlers.WSContext(
                websocket=AsyncMock(), guild_id=slug, guild_pk=guild_pk, db=db
            )
            await ws_handlers.handle_join(ctx, JoinMsg(agentId=agent_id, workerId=worker_id))
        replay = send.await_args_list[0].args[1]
        assert replay.taskId == f"t-{suffix}"
        assert pool.checkedout() == 0
    finally:
        agent_owners.pop(agent_id, None)
