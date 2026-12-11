"""PostgreSQL proof for durable timers, competing dispatchers, and lease fencing."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import database
import pytest
from _test_config import TEST_DATABASE_URL
from foreman import poll_schedule as schedules
from foreman import runner
from models import ForemanPollSchedule, Guild
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel.ext.asyncio.session import AsyncSession


@pytest.fixture
async def schedule_db(_setup_schema, monkeypatch):
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(database, "AsyncSessionLocal", sessions)
    slug = "poll-" + uuid.uuid4().hex
    async with sessions() as db:
        guild = Guild(slug=slug, created_at=datetime.now(UTC))
        db.add(guild)
        await db.commit()
        guild_id = guild.id
    yield sessions, slug, guild_id
    async with sessions() as db:
        await db.execute(delete(Guild).where(Guild.id == guild_id))
        await db.commit()
    await engine.dispose()


async def load(fixture):
    sessions, _, guild_id = fixture
    async with sessions() as db:
        return await db.get(ForemanPollSchedule, guild_id)


async def make_due(fixture, **values):
    sessions, slug, guild_id = fixture
    await schedules.ensure_schedule(slug, 300)
    async with sessions() as db:
        await db.execute(
            update(ForemanPollSchedule)
            .where(ForemanPollSchedule.guild_id == guild_id)
            .values(next_run_time=datetime.now(UTC) - timedelta(seconds=10), **values)
        )
        await db.commit()


async def test_restart_recovers_overdue_without_event(schedule_db, monkeypatch):
    await make_due(schedule_db, backoff_seconds=1200)
    # Startup seeding must not postpone overdue work or erase its backoff.
    await schedules.ensure_schedule(None, 300)
    monkeypatch.setattr(runner, "_POLL_INSTANCE_ID", "restarted-backend")
    cycle = AsyncMock(return_value=2400)
    broadcast = AsyncMock()
    monkeypatch.setattr(runner, "_poll_loop_once", cycle)
    monkeypatch.setattr(runner, "broadcast_msg", broadcast)
    assert await runner._dispatch_due_poll()
    cycle.assert_awaited_once_with(schedule_db[1], 1200)
    row = await load(schedule_db)
    assert row.backoff_seconds == 2400
    assert row.claimed_at is None
    assert row.next_run_time > datetime.now(UTC)
    assert broadcast.call_args.args[1].nextCheckIn > 2300


async def test_startup_dispatcher_recovers_without_events(schedule_db, monkeypatch):
    await make_due(schedule_db)
    cycle = AsyncMock(return_value=600)
    monkeypatch.setattr(runner, "_poll_loop_once", cycle)
    monkeypatch.setattr(runner, "broadcast_msg", AsyncMock())
    dispatcher = asyncio.create_task(runner._poll_loop())
    try:
        async with asyncio.timeout(2):
            while (await load(schedule_db)).backoff_seconds != 600:
                await asyncio.sleep(0.01)
    finally:
        dispatcher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dispatcher
    cycle.assert_awaited_once_with(schedule_db[1], 300)


async def test_shutdown_leaves_claim_for_expiry_recovery(schedule_db, monkeypatch):
    await make_due(schedule_db)
    monkeypatch.setattr(runner, "_poll_loop_once", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await runner._dispatch_due_poll()
    assert (await load(schedule_db)).claimed_at is not None
    assert await schedules.claim_due("new-backend") is None


async def test_competing_dispatchers_only_one_claims(schedule_db):
    await make_due(schedule_db)
    claims = await asyncio.gather(schedules.claim_due("one"), schedules.claim_due("two"))
    assert sum(claim is not None for claim in claims) == 1
    assert await schedules.claim_due("three") is None


async def test_expired_claim_recoverable_and_old_owner_fenced(schedule_db):
    await make_due(schedule_db)
    old, _ = await schedules.claim_due("crashed")
    await make_due(
        schedule_db,
        claimed_at=datetime.now(UTC) - timedelta(seconds=schedules.CLAIM_SECONDS + 1),
    )
    new, _ = await schedules.claim_due("replacement")
    assert await schedules.finish_poll(old, 9999) is None
    assert (await load(schedule_db)).claimed_by == "replacement"
    assert await schedules.finish_poll(new, 600) is not None


async def test_reset_and_ensure_persist_and_reset_wins_over_running_poll(schedule_db):
    await make_due(schedule_db, backoff_seconds=4800)
    claim, _ = await schedules.claim_due("running")
    before = await load(schedule_db)
    await schedules.ensure_schedule(schedule_db[1], 300)
    assert (await load(schedule_db)).next_run_time == before.next_run_time
    await schedules.ensure_schedule(schedule_db[1], 300, reset=True)
    reset = await load(schedule_db)
    assert reset.backoff_seconds == 300
    assert reset.claimed_by == "running"
    await schedules.finish_poll(claim, 9600)
    after = await load(schedule_db)
    assert after.next_run_time == reset.next_run_time
    assert after.backoff_seconds == 300
    assert after.claimed_by is None


async def test_failure_persists_backoff_and_countdown(schedule_db, monkeypatch):
    await make_due(schedule_db, backoff_seconds=600)
    monkeypatch.setattr(runner, "_poll_loop_once", AsyncMock(side_effect=RuntimeError("failure")))
    broadcast = AsyncMock()
    monkeypatch.setattr(runner, "broadcast_msg", broadcast)
    assert await runner._dispatch_due_poll()
    row = await load(schedule_db)
    assert row.backoff_seconds == 1200
    assert row.claimed_at is None
    assert row.next_run_time > datetime.now(UTC) + timedelta(seconds=1190)
    assert broadcast.await_count == 1
