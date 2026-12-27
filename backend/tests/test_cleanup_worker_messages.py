"""Safety checks for the operator-run scripts/cleanup_worker_messages.py."""

from __future__ import annotations

import asyncio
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
from models import Conversation, ConversationTask, ExternalA2ARequest, Guild, Message, Task, TaskLog
from sqlalchemy import delete, text, update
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


async def test_dry_run_apply_removes_duplicate_entries_and_is_idempotent(seeded, capsys):
    test_client, url, factory, guild, conversation = seeded
    await _pair(seeded)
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
    before = test_client.get(endpoint, headers=headers).json()["messages"]

    await cleanup.main("g-cleanup", False)
    assert "would delete 3" in capsys.readouterr().out
    assert await _snapshot(factory, Message) == messages
    assert await _snapshot(factory, TaskLog) == logs
    # Force multiple bounded commits, not just the default single-batch case.
    async with factory() as db:
        assert await cleanup.cleanup_guild(db, guild, apply=True, batch_size=1) == (3, 3)
    assert await _snapshot(factory, Message) == [m for m in messages if m["guild_id"] != guild]
    assert await _snapshot(factory, TaskLog) == logs
    after = test_client.get(endpoint, headers=headers).json()["messages"]
    assert [row["id"] for row in after] == [
        f"log:{row['id']}" for row in logs if row["task_id"] == "t-cleanup"
    ]
    assert len(before) == 2 * len(after)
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
    assert [
        {key: row.get(key) for key in keys} for row in before if row["id"].startswith("log:")
    ] == [{key: row.get(key) for key in keys} for row in after]
    assert (
        test_client.get(
            endpoint, headers=headers, params={"since": before[-1]["created_at"]}
        ).json()["messages"]
        == []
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
                # Cleanup conservatively retains pairs with another matching Message.
                original.content = "Artifact: file"
                log = await db.get(TaskLog, log_id)
                log.line = "Artifact: file"
                values.update(source="api", content="Artifact: file")
            db.add(Message(**values))
        await db.commit()
    async with factory() as db:
        assert (await cleanup.cleanup_guild(db, guild, apply=True))[1] == 0
        assert await db.get(Message, message_id) is not None


async def test_apply_rechecks_after_dry_run(seeded):
    _, _, factory, guild, _ = seeded
    message_id, log_id = await _pair(seeded)
    async with factory() as db:
        assert await cleanup.cleanup_guild(db, guild, apply=False) == (1, 1)
    async with factory() as db:
        await db.exec(update(TaskLog).where(col(TaskLog.id) == log_id).values(line="changed"))
        await db.commit()
    async with factory() as db:
        assert await cleanup.cleanup_guild(db, guild, apply=True) == (1, 0)
        assert await db.get(Message, message_id) is not None


async def test_unrelated_writes_succeed_during_cleanup(seeded, monkeypatch):
    _, _, factory, guild, conversation = seeded
    await _pair(seeded)
    other_message, other_log = await _pair(seeded, offset=1, message_fields={"source": "api"})
    original = cleanup._replacement

    async def checked_replacement(db, message):
        log = await original(db, message)
        assert log is not None
        async with factory() as concurrent:
            await concurrent.exec(text("SET LOCAL lock_timeout = '100ms'"))
            await concurrent.exec(
                update(Message).where(col(Message.id) == other_message).values(content="updated")
            )
            await concurrent.exec(
                update(TaskLog).where(col(TaskLog.id) == other_log).values(line="updated")
            )
            await concurrent.exec(
                update(Task).where(col(Task.id) == "t-cleanup").values(description="updated")
            )
            await concurrent.exec(
                update(ConversationTask)
                .where(col(ConversationTask.task_id) == "t-cleanup")
                .values(last_message_at=datetime.now(UTC))
            )
            await concurrent.exec(
                update(Conversation)
                .where(col(Conversation.id) == conversation)
                .values(name="updated")
            )
            concurrent.add(
                ExternalA2ARequest(
                    guild_id=guild,
                    replay_key="unrelated",
                    external_message_id="unrelated",
                    sender_fqdn="example.com",
                    governance_id="gov",
                    dnssec_state="secure",
                    dnsid_status="valid",
                    verified_at=datetime.now(UTC),
                    skill="work",
                    message_id=other_message,
                )
            )
            await concurrent.commit()
        return log

    monkeypatch.setattr(cleanup, "_replacement", checked_replacement)
    async with factory() as db:
        assert await cleanup.cleanup_guild(db, guild, apply=True) == (1, 1)


async def test_locked_message_is_skipped_until_rerun(seeded):
    _, _, factory, guild, _ = seeded
    locked_id, _ = await _pair(seeded)
    await _pair(seeded, offset=1)
    await _pair(seeded, offset=2)
    async with factory() as locked:
        await locked.exec(select(Message).where(col(Message.id) == locked_id).with_for_update())
        async with factory() as db, asyncio.timeout(2):
            assert await cleanup.cleanup_guild(db, guild, apply=True, batch_size=1) == (2, 2)
        assert [m["id"] for m in await _snapshot(factory, Message)] == [locked_id]
        await locked.rollback()
    async with factory() as db:
        assert await cleanup.cleanup_guild(db, guild, apply=True) == (1, 1)
        assert await cleanup.cleanup_guild(db, guild, apply=True) == (0, 0)


@pytest.mark.parametrize(
    "mutation",
    [
        "line",
        "data",
        "level",
        "sender",
        "timestamp",
        "log-id",
        "extra-log",
        "binding",
        "task-guild",
        "conversation-guild",
        "worker-suppressor",
        "api-suppressor",
        "reference",
    ],
)
async def test_guarded_delete_preserves_changed_replacement(seeded, monkeypatch, mutation, capsys):
    _, url, factory, guild, conversation = seeded
    message_id, log_id = await _pair(
        seeded, message_fields={"content": "Artifact: file"}, log_fields={"line": "Artifact: file"}
    )
    rebound = insert_conversation(url, "g-cleanup")
    insert_guild(url, "g-foreign")
    with _sync_session(url) as sync:
        foreign = sync.scalar(select(Guild.id).where(col(Guild.slug) == "g-foreign"))
    original = cleanup._replacement

    async def changed_replacement(db, message):
        log = await original(db, message)
        assert log is not None
        if mutation == "reference":
            # A concurrent FK insert waits on the locked Message; inject in this transaction.
            db.add(
                ExternalA2ARequest(
                    guild_id=guild,
                    replay_key="racing-ref",
                    external_message_id="racing-ref",
                    sender_fqdn="example.com",
                    governance_id="gov",
                    dnssec_state="secure",
                    dnsid_status="valid",
                    verified_at=datetime.now(UTC),
                    skill="work",
                    message_id=message_id,
                )
            )
            await db.flush()
            return log
        async with factory() as concurrent:
            await concurrent.exec(text("SET LOCAL lock_timeout = '100ms'"))
            log_changes = {
                "line": {"line": "changed"},
                # Even equivalent JSON must not bypass the validated raw-data guard.
                "data": {"data": '{"b":true,"a":1}'},
                "level": {"level": "warning"},
                "sender": {"agent_id": "changed"},
                "timestamp": {"timestamp": log.timestamp + timedelta(seconds=1)},
            }
            if mutation in log_changes:
                await concurrent.exec(
                    update(TaskLog).where(col(TaskLog.id) == log_id).values(**log_changes[mutation])
                )
            elif mutation in ("log-id", "extra-log"):
                if mutation == "log-id":
                    await concurrent.exec(delete(TaskLog).where(col(TaskLog.id) == log_id))
                concurrent.add(TaskLog(**{**log.model_dump(), "id": None}))
            elif mutation == "binding":
                await concurrent.exec(
                    update(ConversationTask)
                    .where(col(ConversationTask.task_id) == "t-cleanup")
                    .values(conversation_id=rebound)
                )
            elif mutation == "task-guild":
                await concurrent.exec(
                    update(Task).where(col(Task.id) == "t-cleanup").values(guild_id=foreign)
                )
            elif mutation == "conversation-guild":
                await concurrent.exec(
                    update(Conversation)
                    .where(col(Conversation.id) == conversation)
                    .values(guild_id=foreign)
                )
            elif mutation in ("worker-suppressor", "api-suppressor"):
                concurrent.add(
                    Message(
                        **{
                            **message.model_dump(),
                            "id": None,
                            "source": "api" if mutation == "api-suppressor" else "worker",
                        }
                    )
                )
            await concurrent.commit()
        return log

    monkeypatch.setattr(cleanup, "_replacement", changed_replacement)
    async with factory() as db:
        assert await cleanup.cleanup_guild(db, guild, apply=True) == (1, 0)
        assert await db.get(Message, message_id) is not None
    assert "batch scanned=1 deleted=0 skipped=1" in capsys.readouterr().out


@pytest.mark.parametrize(
    "changes",
    [
        {"meta": '{"level":"info"}'},
        {"content": "changed"},
        {"role": "tool_result"},
        {"source": "api"},
    ],
)
async def test_guarded_delete_rechecks_validated_message(seeded, changes):
    _, _, factory, _, _ = seeded
    message_id, _ = await _pair(seeded)
    async with factory() as db:
        message = await db.get(Message, message_id)
        log = await cleanup._replacement(db, message)
        assert log is not None
        # Message row locking prevents concurrent edits; exercise its guard directly.
        await db.exec(
            update(Message)
            .where(col(Message.id) == message_id)
            .values(**changes)
            .execution_options(synchronize_session=False)
        )
        assert not await cleanup._delete_replacement(db, message, log)
        await db.commit()
    assert len(await _snapshot(factory, Message)) == 1


@pytest.mark.parametrize("binding_offset", [-1, 0, 1])
async def test_joined_owner_only_accepts_primary_conversation(seeded, binding_offset):
    _, url, factory, guild, conversation = seeded
    secondary = insert_conversation(url, "g-cleanup")
    async with factory() as db:
        original = (
            await db.exec(
                select(ConversationTask).where(col(ConversationTask.task_id) == "t-cleanup")
            )
        ).one()
        db.add(
            ConversationTask(
                conversation_id=secondary,
                task_id="t-cleanup",
                created_at=original.created_at + timedelta(seconds=binding_offset),
            )
        )
        await db.commit()
    first, _ = await _pair(seeded)
    second, _ = await _pair(seeded, offset=1, message_fields={"conversation_id": secondary})
    retained = first if binding_offset < 0 else second
    async with factory() as db:
        assert await cleanup.cleanup_guild(db, guild, apply=True) == (2, 1)
        assert (await db.exec(select(Message.id))).all() == [retained]


async def test_guarded_delete_uses_primary_key_lookup(seeded, monkeypatch):
    _, _, factory, _, _ = seeded
    message_id, _ = await _pair(seeded)
    async with factory() as db:
        message = await db.get(Message, message_id)
        log = await cleanup._replacement(db, message)
        assert log is not None
        # Make index eligibility deterministic even for this one-row fixture.
        await db.exec(text("SET LOCAL enable_seqscan = off"))
        await db.exec(text("SET LOCAL jit = off"))
        original_exec = db.exec

        async def check_plan(statement):
            sql = str(statement.compile(db.get_bind(), compile_kwargs={"literal_binds": True}))
            connection = await db.connection()
            plan = (await connection.exec_driver_sql("EXPLAIN (FORMAT JSON) " + sql)).scalar_one()[
                0
            ]

            def nodes(node):
                yield node
                for child in node.get("Plans", []):
                    yield from nodes(child)

            target_scans = [
                node
                for node in nodes(plan["Plan"])
                if node.get("Relation Name") == "messages"
                and node.get("Alias") == "messages"
                and node["Node Type"].endswith("Scan")
            ]
            assert target_scans
            assert all(
                f"id = '{message_id}'" in node.get("Index Cond", "").replace("(id)::text", "id")
                for node in target_scans
            ), target_scans
            return await original_exec(statement)

        monkeypatch.setattr(db, "exec", check_plan)
        assert await cleanup._delete_replacement(db, message, log)
        await db.commit()


async def test_batches_cap_candidates_and_commit_before_progress(seeded, monkeypatch, capsys):
    _, _, factory, guild, _ = seeded
    for offset in range(205):
        await _pair(seeded, offset=offset)
    commits = []
    calls = 0
    original = cleanup._replacement

    async def counted_replacement(db, message):
        nonlocal calls
        calls += 1
        return await original(db, message)

    monkeypatch.setattr(cleanup, "_replacement", counted_replacement)
    async with factory() as db:
        commit = db.commit

        async def checked_commit():
            await commit()
            commits.append(calls - sum(commits))
            remaining = await _snapshot(factory, Message)
            assert len(remaining) == 205 - calls
            # Only previous committed batches have been reported at this point.
            assert capsys.readouterr().out.count("batch scanned=") == (
                0 if len(commits) == 1 else 1
            )

        monkeypatch.setattr(db, "commit", checked_commit)
        assert await cleanup.cleanup_guild(db, guild, apply=True, batch_size=1000) == (205, 205)
    assert commits == [100, 100, 5]
    assert (
        "batch scanned=5 deleted=5 skipped=0 total_scanned=205 total_deleted=205"
        in capsys.readouterr().out
    )


async def test_scan_does_not_include_new_messages_above_initial_upper_id(seeded, monkeypatch):
    _, _, factory, guild, _ = seeded
    await _pair(seeded)
    original = cleanup._replacement
    added_id = None

    async def appending_replacement(db, message):
        nonlocal added_id
        added_id, _ = await _pair(seeded, offset=1)
        return await original(db, message)

    monkeypatch.setattr(cleanup, "_replacement", appending_replacement)
    async with factory() as db:
        assert await cleanup.cleanup_guild(db, guild, apply=True, batch_size=1) == (1, 1)
        assert await db.get(Message, added_id) is not None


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


@pytest.mark.parametrize("batch_size", [1, 100])
async def test_apply_error_rolls_back_current_batch(seeded, monkeypatch, batch_size, capsys):
    _, _, factory, guild, _ = seeded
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
    async with factory() as db:
        with pytest.raises(RuntimeError, match="injected verification failure"):
            await cleanup.cleanup_guild(db, guild, apply=True, batch_size=batch_size)
        # The caller can reuse the session after the failed batch was rolled back.
        remaining = (await db.exec(select(Message.id).order_by(Message.id))).all()
    assert calls == 2
    expected = before[1:] if batch_size == 1 else before
    assert remaining == [message["id"] for message in expected]
    assert await _snapshot(factory, Message) == expected
    assert await _snapshot(factory, TaskLog) == logs
    output = capsys.readouterr().out
    assert output.count("batch scanned=") == (1 if batch_size == 1 else 0)
