"""Installation grant replacement serializes even when no bindings exist yet."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from _test_config import TEST_DATABASE_URL
from db.github_installations import list_installation_ids, replace_installation_bindings
from models import GithubAppInstallation, Guild
from sqlalchemy import text
from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel.ext.asyncio.session import AsyncSession


@pytest.fixture
async def sessions(_setup_schema):
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    yield async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    await engine.dispose()


async def test_replace_installation_bindings_serializes_initially_empty_grants(sessions):
    async with sessions() as setup:
        guild = Guild(slug=uuid4().hex, created_at=datetime.now(UTC))
        setup.add(guild)
        await setup.commit()
        guild_pk = guild.id

    first_id, second_id = uuid4().hex, uuid4().hex
    async with sessions() as first, sessions() as second, sessions() as control:
        first_pid = (await first.exec(text("SELECT pg_backend_pid()"))).scalar_one()
        second_pid = (await second.exec(text("SELECT pg_backend_pid()"))).scalar_one()
        assert await list_installation_ids(first, guild_pk) == []
        await replace_installation_bindings(first, guild_pk, [first_id])
        pending = asyncio.create_task(replace_installation_bindings(second, guild_pk, [second_id]))
        try:
            async with asyncio.timeout(5):
                while True:
                    blockers = (
                        await control.exec(
                            text("SELECT pg_blocking_pids(:pid)"), params={"pid": second_pid}
                        )
                    ).scalar_one()
                    if first_pid in blockers or pending.done():
                        break
                    await asyncio.sleep(0.01)
            if pending.done():
                await pending  # Surface an unexpected database error before the lock assertion.
            assert first_pid in blockers, "Second replacement completed without locking the guild"
            await first.commit()
            await asyncio.wait_for(pending, timeout=5)
            await second.commit()
            assert await list_installation_ids(control, guild_pk) == [second_id]
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def test_replace_installation_bindings_preserves_order_inventory_and_rollback(sessions):
    prefix = uuid4().hex
    existing_id, placeholder_id = f"{prefix}-a", f"{prefix}-z"
    async with sessions() as db, sessions() as observer:
        guild = Guild(slug=prefix, created_at=datetime.now(UTC))
        inventory = GithubAppInstallation(
            installation_id=existing_id,
            account="existing-account",
            permissions={"contents": "read"},
            active=False,
        )
        db.add_all([guild, inventory])
        await db.flush()
        guild_pk = guild.id
        await replace_installation_bindings(db, guild_pk, [existing_id])
        await db.commit()

        assert (
            await replace_installation_bindings(
                db, guild_pk, [placeholder_id, existing_id, placeholder_id]
            )
            is None
        )
        assert await list_installation_ids(db, guild_pk) == [placeholder_id, existing_id]
        await db.refresh(inventory)
        assert inventory.account == "existing-account"
        assert inventory.permissions == {"contents": "read"}
        assert not inventory.active
        placeholder = await db.get(GithubAppInstallation, placeholder_id)
        assert placeholder.account == ""
        assert placeholder.permissions == {}
        assert await list_installation_ids(observer, guild_pk) == [existing_id]
        assert await observer.get(GithubAppInstallation, placeholder_id) is None

        await db.rollback()
        assert await list_installation_ids(db, guild_pk) == [existing_id]
        assert await db.get(GithubAppInstallation, placeholder_id) is None
        await replace_installation_bindings(db, guild_pk, [])
        assert await list_installation_ids(db, guild_pk) == []
        assert await list_installation_ids(observer, guild_pk) == [existing_id]
        await db.rollback()
        assert await list_installation_ids(db, guild_pk) == [existing_id]


@pytest.mark.parametrize("soft_deleted", [False, True])
@pytest.mark.parametrize("with_installation", [False, True])
async def test_replace_installation_bindings_requires_persisted_live_guild(
    sessions, soft_deleted, with_installation
):
    installation_id = uuid4().hex
    async with sessions() as db:
        guild_pk = -1
        if soft_deleted:
            guild = Guild(
                slug=uuid4().hex, created_at=datetime.now(UTC), deleted_at=datetime.now(UTC)
            )
            db.add(guild)
            await db.commit()
            guild_pk = guild.id
        with pytest.raises(NoResultFound):
            await replace_installation_bindings(
                db, guild_pk, [installation_id] if with_installation else []
            )
        assert await db.get(GithubAppInstallation, installation_id) is None
