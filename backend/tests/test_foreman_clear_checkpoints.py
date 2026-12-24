"""Clear-context invalidates derived memory without broadening turn deletion (#1760)."""

import asyncio
import json
from datetime import UTC, datetime

import pytest
from database import get_db
from foreman.checkpoints import (
    SUMMARY_SECTIONS,
    CheckpointError,
    prepare_checkpoint,
    publish_checkpoint,
    read_checkpoint,
)
from foreman.runner import clear_foreman_history
from helpers import _sync_session, insert_conversation, insert_guild
from models import ForemanCheckpoint, ForemanTurn, Guild
from sqlalchemy import text
from sqlmodel import select


def _seed(db_url, guild, owner, *, shared=False):
    insert_guild(db_url, guild)
    conversation = insert_conversation(db_url, guild, owner)
    with _sync_session(db_url) as db:
        guild_pk = db.scalar(select(Guild.id).where(Guild.slug == guild))
        rows = [
            ForemanTurn(
                guild_id=guild_pk,
                conversation_id=conversation,
                user_id="alice" if shared and i == 6 else owner,
                role="user",
                content_json=json.dumps(f"Decision {i}: preserve access boundaries. " + "x" * 300),
                created_at=datetime.now(UTC),
            )
            for i in range(8)
        ]
        db.add_all(rows)
        db.commit()
    return conversation, rows


async def _publish(guild, source):
    summary = {section: [] for section in SUMMARY_SECTIONS}
    summary["goals"] = [
        {"text": "Preserve access boundaries", "source_ids": [source.source_ids[0]]}
    ]
    return await publish_checkpoint(
        guild, source, summary, model="offline-fixture", prompt_version="fixture-v1"
    )


async def test_clear_foreman_history_deletes_all_affected_generations_only(client):
    _, db_url = client
    guild = "clear-checkpoints-scope"
    shared, shared_rows = _seed(db_url, guild, "bob", shared=True)
    own, own_rows = _seed(db_url, guild, "alice")
    untouched, untouched_rows = _seed(db_url, guild, "bob")
    other_guild = "clear-checkpoints-other"
    elsewhere, elsewhere_rows = _seed(db_url, other_guild, "alice")
    for slug, conversation, rows in (
        (guild, shared, shared_rows),
        (guild, own, own_rows),
        (guild, untouched, untouched_rows),
        (other_guild, elsewhere, elsewhere_rows),
    ):
        await _publish(slug, await prepare_checkpoint(slug, conversation, cutoff_id=rows[2].id))
    # Every generation must go, not just the latest (including its predecessor FK).
    await _publish(guild, await prepare_checkpoint(guild, shared, cutoff_id=shared_rows[4].id))
    candidate = await prepare_checkpoint(guild, shared, cutoff_id=shared_rows[5].id)
    with _sync_session(db_url) as db:
        legacy = ForemanTurn(
            guild_id=own_rows[0].guild_id,
            user_id="alice",
            role="system",
            content_json=json.dumps("legacy audit"),
            created_at=datetime.now(UTC),
        )
        db.add(legacy)
        db.commit()

    assert await clear_foreman_history(guild, "alice") == len(own_rows) + 2
    assert await clear_foreman_history(guild, "alice") == 0
    assert await read_checkpoint(guild, shared) is None
    assert await read_checkpoint(guild, own) is None
    assert await read_checkpoint(guild, untouched) is not None
    assert await read_checkpoint(other_guild, elsewhere) is not None
    with pytest.raises(CheckpointError, match="compare-and-swap"):
        await _publish(guild, candidate)
    with _sync_session(db_url) as db:
        assert (
            db.scalars(
                select(ForemanCheckpoint).where(
                    ForemanCheckpoint.conversation_id.in_([shared, own])
                )
            ).all()
            == []
        )
        remaining = db.scalars(
            select(ForemanTurn)
            .where(ForemanTurn.conversation_id.in_([shared, own, untouched, elsewhere]))
            .order_by(ForemanTurn.id)
        ).all()
        assert [row.id for row in remaining] == [
            row.id
            for row in shared_rows + untouched_rows + elsewhere_rows
            if row.user_id != "alice" or row.guild_id != own_rows[0].guild_id
        ]
        assert db.get(ForemanTurn, legacy.id) is None


@pytest.mark.parametrize("position", [0, 6], ids=["covered-source", "suffix-only"])
async def test_clear_foreman_history_rejects_first_generation_inflight_candidate(client, position):
    _, db_url = client
    guild = f"clear-checkpoints-inflight-{position}"
    conversation, rows = _seed(db_url, guild, "bob")
    with _sync_session(db_url) as db:
        row = db.get(ForemanTurn, rows[position].id)
        row.user_id = "alice"
        db.commit()
    candidate = await prepare_checkpoint(guild, conversation, cutoff_id=rows[4].id)
    assert candidate.previous_id is None

    assert await clear_foreman_history(guild, "alice") == 1
    with pytest.raises(CheckpointError):
        await _publish(guild, candidate)
    assert await read_checkpoint(guild, conversation) is None
    # Clearing one actor does not disable future checkpoints for the remaining shared history.
    fresh = await prepare_checkpoint(guild, conversation, cutoff_id=rows[4].id)
    await _publish(guild, fresh)
    assert (await read_checkpoint(guild, conversation)).total == len(rows) - 1


async def test_clear_foreman_history_rolls_back_turns_if_checkpoint_deletion_fails(
    client, monkeypatch
):
    _, db_url = client
    guild = "clear-checkpoints-rollback"
    conversation, rows = _seed(db_url, guild, "alice")
    checkpoint = await _publish(
        guild, await prepare_checkpoint(guild, conversation, cutoff_id=rows[4].id)
    )
    db = await get_db()
    original_exec = db.exec

    async def fail_checkpoint_delete(statement, *args, **kwargs):
        if getattr(statement, "is_delete", False) and statement.table.name == "foreman_checkpoints":
            raise RuntimeError("checkpoint delete failed")
        return await original_exec(statement, *args, **kwargs)

    async def clear_db():
        return db

    monkeypatch.setattr(db, "exec", fail_checkpoint_delete)
    monkeypatch.setattr("foreman.runner.get_db", clear_db)
    with pytest.raises(RuntimeError, match="checkpoint delete failed"):
        await clear_foreman_history(guild, "alice")
    assert (await read_checkpoint(guild, conversation)).checkpoint.id == checkpoint.id
    with _sync_session(db_url) as session:
        assert len(
            session.scalars(
                select(ForemanTurn).where(ForemanTurn.conversation_id == conversation)
            ).all()
        ) == len(rows)


async def test_clear_foreman_history_waits_for_checkpoint_snapshot_lock(client):
    _, db_url = client
    guild = "clear-checkpoints-lock"
    conversation, rows = _seed(db_url, guild, "alice")
    await _publish(guild, await prepare_checkpoint(guild, conversation, cutoff_id=rows[4].id))
    snapshot_db = await get_db()
    observer_db = await get_db()
    clear_task = None
    try:
        await snapshot_db.exec(text("LOCK TABLE foreman_turns IN SHARE MODE"))
        clear_task = asyncio.create_task(clear_foreman_history(guild, "alice"))
        # Observe an actual blocked lock rather than relying on an arbitrary sleep.
        async with asyncio.timeout(5):
            while not (
                await observer_db.exec(
                    text(
                        "SELECT 1 FROM pg_locks WHERE relation = 'foreman_turns'::regclass "
                        "AND mode = 'RowExclusiveLock' AND NOT granted"
                    )
                )
            ).first():
                await asyncio.sleep(0.01)
        assert not clear_task.done()
        await snapshot_db.rollback()
        assert await asyncio.wait_for(clear_task, timeout=5) == len(rows)
        assert await read_checkpoint(guild, conversation) is None
    finally:
        await snapshot_db.close()
        await observer_db.close()
        if clear_task is not None and not clear_task.done():
            clear_task.cancel()
            await asyncio.gather(clear_task, return_exceptions=True)
