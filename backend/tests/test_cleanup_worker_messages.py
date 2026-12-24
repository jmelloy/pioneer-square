"""Safety checks for the operator-run scripts/cleanup_worker_messages.py."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from _test_config import TEST_DATABASE_URL
from helpers import (
    _sync_session,
    insert_conversation,
    insert_guild,
    insert_task,
    make_auth_token,
    truncate_all,
)
from models import ConversationTask, ExternalA2ARequest, Guild, Message, TaskLog
from sqlalchemy import delete, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "cleanup_worker_messages.py"
_spec = importlib.util.spec_from_file_location("cleanup_worker_messages", _SCRIPT)
cleanup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cleanup)


@pytest.fixture
def seeded(client, monkeypatch):
    test_client, url = client
    truncate_all(url)
    insert_guild(url, "g-cleanup")
    conversation = insert_conversation(url, "g-cleanup")
    insert_task(url, "g-cleanup", "t-cleanup", conversation_id=conversation)
    with _sync_session(url) as db:
        guild = db.scalar(select(Guild.id).where(col(Guild.slug) == "g-cleanup"))
    engine = create_async_engine(url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(cleanup, "AsyncSessionLocal", factory)
    return test_client, url, factory, guild, conversation


async def _pair(seeded, *, offset=0, message_fields=None, log_fields=None):
    _, _, factory, guild, conversation = seeded
    timestamp = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=offset)
    message_values = dict(
        guild_id=guild,
        conversation_id=conversation,
        task_id="t-cleanup",
        created_at=timestamp,
        from_agent="a-cleanup",
        to_agent="user",
        source="worker",
        message_type="activity",
        content=f"line {offset}",
        meta='{"level":"info","detail":{"b":true,"a":1},"authorName":null,"authorAvatar":null}',
    )
    log_values = dict(
        task_id="t-cleanup",
        timestamp=timestamp,
        agent_id="a-cleanup",
        worker_id="w-cleanup",
        line=f"line {offset}",
        level="info",
        data='{"a":1, "b":true}',
    )
    message_values.update(message_fields or {})
    log_values.update(log_fields or {})
    async with factory() as db:
        message, log = Message(**message_values), TaskLog(**log_values)
        db.add_all([message, log])
        await db.commit()
        return message.id, log.id


async def _snapshot(factory, model):
    async with factory() as db:
        return [row.model_dump() for row in (await db.exec(select(model).order_by(model.id))).all()]


async def test_dry_run_apply_endpoint_equivalence_and_idempotence(seeded, capsys):
    test_client, url, factory, guild, conversation = seeded
    first = await _pair(seeded)
    await _pair(
        seeded, offset=1, message_fields={"from_agent": "w-cleanup"}, log_fields={"agent_id": None}
    )
    await _pair(
        seeded,
        offset=2,
        message_fields={"from_agent": "worker", "meta": None},
        log_fields={"agent_id": "", "worker_id": "", "level": None, "data": None},
    )
    logs = await _snapshot(factory, TaskLog)
    messages = await _snapshot(factory, Message)
    token = make_auth_token(url)
    endpoint = f"/api/guilds/g-cleanup/conversations/{conversation}/messages"
    headers = {"Authorization": f"Bearer {token}"}
    before = test_client.get(endpoint, headers=headers).json()

    await cleanup.main("g-cleanup", False)
    assert "would delete 3" in capsys.readouterr().out
    assert await _snapshot(factory, Message) == messages
    assert await _snapshot(factory, TaskLog) == logs
    # Force multiple bounded commits, not just the default single-batch case.
    async with factory() as db:
        assert await cleanup.cleanup_guild(db, guild, apply=True, batch_size=1) == (3, 3)
    assert await _snapshot(factory, Message) == [m for m in messages if m["guild_id"] != guild]
    assert await _snapshot(factory, TaskLog) == logs
    after = test_client.get(endpoint, headers=headers).json()
    assert [row["id"] for row in after] == [
        -row["id"] for row in logs if row["task_id"] == "t-cleanup"
    ]
    # Storage identifiers/meta serialization change, not visible conversation semantics.
    keys = [
        "from_agent",
        "to_agent",
        "content",
        "message_type",
        "created_at",
        "user_id",
        "role",
        "taskId",
        "source",
        "conversationId",
        "detail",
        "level",
        "authorName",
        "authorAvatar",
    ]
    assert [{key: row.get(key) for key in keys} for row in before] == [
        {key: row.get(key) for key in keys} for row in after
    ]
    assert (
        test_client.get(endpoint, headers=headers, params={"before_id": first[0]}).status_code
        == 404
    )
    async with factory() as db:
        assert await cleanup.cleanup_guild(db, guild, apply=True) == (0, 0)


@pytest.mark.parametrize(
    ("message_fields", "log_fields"),
    [
        ({"source": "api"}, {}),
        ({"source": "web"}, {}),
        ({"from_agent": "foreman"}, {}),
        ({"from_agent": "user"}, {}),
        ({"message_type": "chat"}, {}),
        ({"to_agent": "foreman"}, {}),
        ({"role": "tool_result"}, {}),
        ({"user_id": "human"}, {}),
        ({"task_id": None}, {}),
        ({"conversation_id": None}, {}),
        ({"content": "different"}, {}),
        ({}, {"timestamp": datetime(2025, 1, 1, tzinfo=UTC)}),
        ({}, {"agent_id": "another-agent"}),
        ({}, {"task_id": None}),
        ({}, {"level": "auth"}),
        ({"content": " \n"}, {"line": " \n"}),
        ({"meta": "not json"}, {}),
        ({"meta": "[]"}, {}),
        ({"meta": "null"}, {}),
        ({"meta": '{"detail": {"a": 1, "b": 1}, "level":"info"}'}, {}),
        ({"meta": '{"detail": {"a": 1, "b": true}, "level":"warning"}'}, {}),
        ({"meta": '{"extra":null}'}, {}),
        ({"meta": '{"authorName":"Alice"}'}, {}),
        ({"meta": '{"authorAvatar":"https://example.com/a.png"}'}, {}),
        ({"meta": '{"content":"override"}'}, {}),
        ({"meta": '{"detail":null,"detail":{}}'}, {}),
        ({}, {"data": '{"a":1,"a":1,"b":true}'}),
        ({}, {"data": "not json"}),
        ({}, {"data": "[]"}),
        ({}, {"data": '{"a":NaN,"b":true}'}),
        ({}, {"data": '{"a":1e9999,"b":true}'}),
    ],
)
async def test_unsupported_or_unmatched_rows_survive(seeded, message_fields, log_fields):
    _, _, factory, guild, _ = seeded
    message_id, _ = await _pair(seeded, message_fields=message_fields, log_fields=log_fields)
    logs = await _snapshot(factory, TaskLog)
    async with factory() as db:
        _, eligible = await cleanup.cleanup_guild(db, guild, apply=True)
        assert eligible == 0
        assert await db.get(Message, message_id) is not None
    assert await _snapshot(factory, TaskLog) == logs


async def test_foreign_guild_rebound_reference_and_missing_logs_survive(seeded):
    _, url, factory, guild, conversation = seeded
    insert_guild(url, "g-cleanup-foreign")
    foreign = insert_conversation(url, "g-cleanup-foreign")
    rebound = insert_conversation(url, "g-cleanup")
    insert_task(url, "g-cleanup-foreign", "t-cleanup-foreign", conversation_id=foreign)
    first, _ = await _pair(seeded)
    second, _ = await _pair(seeded, offset=1, message_fields={"conversation_id": foreign})
    third, _ = await _pair(
        seeded,
        offset=2,
        message_fields={"task_id": "t-cleanup-foreign"},
        log_fields={"task_id": "t-cleanup-foreign"},
    )
    fourth, _ = await _pair(seeded, offset=3)
    fifth, missing_log = await _pair(seeded, offset=4)
    async with factory() as db:
        # Rebinding the task must not clean messages in its former primary conversation.
        await db.exec(
            update(ConversationTask)
            .where(col(ConversationTask.task_id) == "t-cleanup")
            .values(conversation_id=rebound)
        )
        db.add(
            ExternalA2ARequest(
                guild_id=guild,
                replay_key="cleanup-ref",
                external_message_id="cleanup",
                sender_fqdn="example.com",
                governance_id="gov",
                dnssec_state="secure",
                dnsid_status="valid",
                verified_at=datetime.now(UTC),
                skill="work",
                message_id=fourth,
            )
        )
        await db.exec(delete(TaskLog).where(col(TaskLog.id) == missing_log))
        await db.commit()
    async with factory() as db:
        assert (await cleanup.cleanup_guild(db, guild, apply=True))[1] == 0
        for message_id in (first, second, third, fourth, fifth):
            assert await db.get(Message, message_id) is not None


async def test_reference_alone_and_guild_filter_survive(seeded):
    _, url, factory, guild, _ = seeded
    message_id, _ = await _pair(seeded)
    async with factory() as db:
        db.add(
            ExternalA2ARequest(
                guild_id=guild,
                replay_key="cleanup-ref-alone",
                external_message_id="cleanup-alone",
                sender_fqdn="example.com",
                governance_id="gov",
                dnssec_state="secure",
                dnsid_status="valid",
                verified_at=datetime.now(UTC),
                skill="work",
                message_id=message_id,
            )
        )
        await db.commit()
    await cleanup.main("not-a-guild", True)
    async with factory() as db:
        assert (await cleanup.cleanup_guild(db, guild, apply=True))[1] == 0
        assert await db.get(Message, message_id) is not None
    insert_guild(url, "g-cleanup-other")
    await cleanup.main("g-cleanup-other", True)
    async with factory() as db:
        assert await db.get(Message, message_id) is not None


@pytest.mark.parametrize("kind", ["log", "worker-suppressor", "api-suppressor"])
async def test_ambiguous_or_still_suppressed_replacement_survives(seeded, kind):
    _, _, factory, guild, _ = seeded
    message_id, log_id = await _pair(seeded)
    async with factory() as db:
        if kind == "log":
            original = await db.get(TaskLog, log_id)
            db.add(TaskLog(**{**original.model_dump(), "id": None, "line": "another line"}))
        else:
            original = await db.get(Message, message_id)
            values = {**original.model_dump(), "id": None, "meta": '{"unsupported":true}'}
            if kind == "api-suppressor":
                # API artifact Messages also suppress the current endpoint's log projection.
                original.content = "Artifact: file"
                log = await db.get(TaskLog, log_id)
                log.line = "Artifact: file"
                values.update(source="api", content="Artifact: file")
            db.add(Message(**values))
        await db.commit()
    async with factory() as db:
        assert (await cleanup.cleanup_guild(db, guild, apply=True))[1] == 0
        assert await db.get(Message, message_id) is not None


async def test_apply_rechecks_after_dry_run_and_excludes_concurrent_writes(seeded, monkeypatch):
    _, _, factory, guild, _ = seeded
    message_id, log_id = await _pair(seeded)
    async with factory() as db:
        assert await cleanup.cleanup_guild(db, guild, apply=False) == (1, 1)
    async with factory() as db:
        await db.exec(update(TaskLog).where(col(TaskLog.id) == log_id).values(line="changed"))
        await db.commit()
    original = cleanup._replacement

    async def checked_replacement(db, message):
        for table in (
            "messages",
            "task_logs",
            "tasks",
            "conversation_tasks",
            "conversations",
            "external_a2a_requests",
        ):
            async with factory() as concurrent:
                await concurrent.exec(text("SET LOCAL lock_timeout = '50ms'"))
                with pytest.raises(DBAPIError, match="lock timeout"):
                    await concurrent.exec(text(f"LOCK TABLE {table} IN ROW EXCLUSIVE MODE"))
                await concurrent.rollback()
        return await original(db, message)

    monkeypatch.setattr(cleanup, "_replacement", checked_replacement)
    async with factory() as db:
        assert await cleanup.cleanup_guild(db, guild, apply=True) == (1, 0)
        assert await db.get(Message, message_id) is not None


@pytest.mark.parametrize("args", [["--unknown"], ["--guild"], ["--guild", ""], ["--apply=true"]])
def test_invalid_cli_arguments(args):
    result = subprocess.run(
        [sys.executable, str(_SCRIPT), *args],
        capture_output=True,
        text=True,
        env={**os.environ, "DATABASE_URL": TEST_DATABASE_URL},
        check=False,
    )
    assert result.returncode == 2
    assert "error:" in result.stderr


def test_message_references_are_accounted_for():
    from sqlmodel import SQLModel

    references = {
        (table.name, fk.parent.name)
        for table in SQLModel.metadata.tables.values()
        for fk in table.foreign_keys
        if fk.target_fullname == "messages.id"
    }
    assert references == {("external_a2a_requests", "message_id")}


@pytest.mark.parametrize("missing", ["log", "binding"])
async def test_missing_replacement_or_primary_binding_survives(seeded, missing):
    _, _, factory, guild, _ = seeded
    message_id, log_id = await _pair(seeded)
    async with factory() as db:
        if missing == "log":
            await db.exec(delete(TaskLog).where(col(TaskLog.id) == log_id))
        else:
            await db.exec(
                delete(ConversationTask).where(col(ConversationTask.task_id) == "t-cleanup")
            )
        await db.commit()
    async with factory() as db:
        assert (await cleanup.cleanup_guild(db, guild, apply=True))[1] == 0
        assert await db.get(Message, message_id) is not None


async def test_apply_error_rolls_back_current_batch(seeded, monkeypatch):
    _, _, factory, _, _ = seeded
    await _pair(seeded)
    await _pair(seeded, offset=1)
    before = await _snapshot(factory, Message)
    logs = await _snapshot(factory, TaskLog)
    original = cleanup._replacement
    calls = 0

    async def failing_replacement(db, message):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("injected verification failure")
        return await original(db, message)

    monkeypatch.setattr(cleanup, "_replacement", failing_replacement)
    with pytest.raises(RuntimeError, match="injected verification failure"):
        await cleanup.main("g-cleanup", True)
    assert calls == 2
    assert await _snapshot(factory, Message) == before
    assert await _snapshot(factory, TaskLog) == logs
