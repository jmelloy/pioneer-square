"""Interrupted calls stay original evidence, not instructions to repeat external actions."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from foreman.checkpoints import CheckpointError, _check_pairs, project_tool_turns
from foreman.history import ConversationHistory, _closed_hour_cutoffs
from foreman.recovery import ConversationOwnershipError, conversation_run_guard
from helpers import _sync_session
from models import ForemanCheckpoint, ForemanTurn
from sqlmodel import select
from test_foreman_checkpoints import publish, seed, summary


@pytest.fixture(autouse=True)
def enable_tool_recovery(monkeypatch):
    monkeypatch.setenv("FOREMAN_TOOL_RECOVERY_ENABLED", "true")


def append(db_url, conversation, template, role, content, **kwargs):
    with _sync_session(db_url) as db:
        row = ForemanTurn(
            guild_id=template.guild_id,
            conversation_id=conversation,
            user_id="owner",
            role=role,
            content_json=json.dumps(content),
            created_at=datetime.now(UTC),
            **kwargs,
        )
        db.add(row)
        db.commit()
        return row


def call(tool_id="lost", name="create_github_issue"):
    return {"type": "tool_use", "id": tool_id, "name": name, "input": {}}


def source(db_url, conversation):
    with _sync_session(db_url) as db:
        return list(
            db.scalars(
                select(ForemanTurn)
                .where(ForemanTurn.conversation_id == conversation)
                .order_by(ForemanTurn.id)
            )
        )


@pytest.mark.parametrize("later_input", [False, True])
async def test_recovery_is_durable_preserves_originals_and_replays_unknown_results(
    client, later_input
):
    from foreman.checkpoints import prepare_checkpoint, read_checkpoint

    _, db_url = client
    guild = f"recovery-{later_input}"
    conversation, rows = seed(db_url, guild)
    checkpoint = await publish(
        guild, await prepare_checkpoint(guild, conversation, cutoff_id=rows[-3].id)
    )
    pending = append(
        db_url, conversation, rows[0], "assistant", [call(), call("lost-2", "get_pr_status")]
    )
    if later_input:
        append(db_url, conversation, rows[0], "system", "original audit prompt")
        human = append(db_url, conversation, rows[0], "user", "continue")
    before = [(r.id, r.content_json) for r in source(db_url, conversation)]
    async with conversation_run_guard(guild, conversation) as recovered:
        assert recovered == [pending.id]
    raw = source(db_url, conversation)
    assert [(r.id, r.content_json) for r in raw[:-1]] == before
    audit = raw[-1]
    assert audit.role == "system" and audit.parent_id == pending.id
    assert json.loads(audit.content_json)["outcome"] == "unknown"
    projected = project_tool_turns(raw)
    index = next(i for i, r in enumerate(projected) if r.id == pending.id)
    result = projected[index + 1]
    assert result.id == audit.id and result.is_tool_response and result.parent_id == pending.id
    results = json.loads(result.content_json)
    assert {r["tool_use_id"] for r in results} == {"lost", "lost-2"}
    assert all(r["is_error"] is True and "outcome is unknown" in r["content"] for r in results)
    assert "verify" in results[0]["content"].lower()
    if later_input:
        assert projected[index + 2].id == human.id
    _check_pairs(raw)
    async with conversation_run_guard(guild, conversation) as recovered:
        assert recovered == []
    assert len(source(db_url, conversation)) == len(raw)
    context = await read_checkpoint(guild, conversation)
    assert context.checkpoint.id == checkpoint.id
    assert context.checkpoint.source_digest == checkpoint.source_digest
    messages = await ConversationHistory().load_for_llm(guild, "owner", conversation)
    assert any(
        b.get("tool_use_id") == "lost"
        for m in messages
        if isinstance(m["content"], list)
        for b in m["content"]
    )
    debug = await ConversationHistory().load_for_debug(guild, "owner", conversation)
    assert any(m.get("interrupted") for m in debug["messages"])
    assert debug["system"] != audit.content_json


@pytest.mark.parametrize("effects_before_crash", [0, 1, 2])
async def test_crash_during_real_run_resumes_without_replaying_external_actions(
    client, effects_before_crash
):
    from foreman.run import ForemanRun, RunConfig
    from foreman.runner import _save_turn
    from test_foreman_run import FakeLLM, RecordingJournal, _text_block, _tool_use_block

    _, db_url = client
    guild = f"recovery-execution-{effects_before_crash}"
    conversation, rows = seed(db_url, guild)

    class StoredJournal(RecordingJournal):
        async def system(self, content):
            return await _save_turn(guild, "owner", "system", content, conversation_id=conversation)

        async def human(self, content):
            return await _save_turn(guild, "owner", "user", content, conversation_id=conversation)

        async def assistant_turn(self, blocks, *, api_log_id):
            return await _save_turn(
                guild, "owner", "assistant", blocks, conversation_id=conversation
            )

        async def tool_response_turn(self, results, *, parent_id):
            return await _save_turn(
                guild,
                "owner",
                "user",
                results,
                conversation_id=conversation,
                is_tool_response=True,
                parent_id=parent_id,
            )

    class InterruptedExecutor:
        effects = 0
        calls = 0

        async def exec(self, *args, **kwargs):
            self.calls += 1
            self.effects += effects_before_crash
            raise asyncio.CancelledError

    executor = InterruptedExecutor()
    journal = StoredJournal()
    cfg = RunConfig(
        guild_id=guild,
        user_id="owner",
        task_id=None,
        trigger=None,
        max_rounds=2,
        conversation_id=conversation,
    )
    initial = FakeLLM(
        [
            [
                _tool_use_block("create_github_issue", "lost", {}),
                _tool_use_block("create_task", "lost-2", {}),
            ]
        ]
    )
    with pytest.raises(asyncio.CancelledError):
        await ForemanRun(
            cfg,
            llm=initial,
            tools=executor,
            journal=journal,
            history=ConversationHistory(),
            run_guard=conversation_run_guard(guild, conversation),
        ).execute("do work", system_blocks=[], state_preamble="", audit_system="sys")
    resumed = FakeLLM([[_text_block("I will check whether those actions already happened.")]])
    await ForemanRun(
        cfg,
        llm=resumed,
        tools=executor,
        journal=journal,
        history=ConversationHistory(),
        run_guard=conversation_run_guard(guild, conversation),
    ).execute("continue", system_blocks=[], state_preamble="", audit_system="sys")
    assert executor.calls == 1 and executor.effects == effects_before_crash
    assert len(resumed.calls) == 1
    assert "outcome is unknown" in json.dumps(resumed.calls[0]["messages"])
    assert any(c[0] == "text" and "Recovered 1 interrupted" in c[1] for c in journal.calls)
    _check_pairs(source(db_url, conversation))


async def test_live_owner_blocks_recovery_until_its_result_is_saved(client):
    _, db_url = client
    guild = "recovery-owner"
    conversation, rows = seed(db_url, guild)
    entered = asyncio.Event()

    async def next_run():
        async with conversation_run_guard(guild, conversation) as recovered:
            entered.set()
            return recovered

    async with conversation_run_guard(guild, conversation):
        pending = append(db_url, conversation, rows[0], "assistant", [call()])
        waiter = asyncio.create_task(next_run())
        await asyncio.sleep(0.05)
        assert not entered.is_set()
        append(
            db_url,
            conversation,
            rows[0],
            "user",
            [{"type": "tool_result", "tool_use_id": "lost", "content": "created issue 123"}],
            parent_id=pending.id,
            is_tool_response=1,
        )
    assert await asyncio.wait_for(waiter, timeout=2) == []
    assert not any(r.role == "system" and r.parent_id for r in source(db_url, conversation))


async def test_cancelled_owner_releases_lock_and_next_run_recovers(client):
    _, db_url = client
    guild = "recovery-cancel"
    conversation, rows = seed(db_url, guild)
    entered = asyncio.Event()

    async def interrupted_run():
        async with conversation_run_guard(guild, conversation):
            append(db_url, conversation, rows[0], "assistant", [call()])
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(interrupted_run())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with asyncio.timeout(2):
        async with conversation_run_guard(guild, conversation) as recovered:
            assert len(recovered) == 1


@pytest.mark.parametrize(
    "bad_result", [[], [{"type": "tool_result", "tool_use_id": "wrong", "content": "bad"}]]
)
async def test_existing_malformed_results_are_not_repaired(client, bad_result):
    _, db_url = client
    guild = f"recovery-malformed-{len(bad_result)}"
    conversation, rows = seed(db_url, guild)
    pending = append(db_url, conversation, rows[0], "assistant", [call()])
    append(
        db_url, conversation, rows[0], "user", bad_result, parent_id=pending.id, is_tool_response=1
    )
    before = [(r.id, r.content_json) for r in source(db_url, conversation)]
    with pytest.raises(CheckpointError):
        async with conversation_run_guard(guild, conversation):
            pytest.fail("Malformed results must fail closed")
    assert [(r.id, r.content_json) for r in source(db_url, conversation)] == before


async def test_recovery_stays_off_until_explicitly_enabled_after_rollout(client, monkeypatch):
    _, db_url = client
    guild = "recovery-rollout"
    conversation, rows = seed(db_url, guild)
    append(db_url, conversation, rows[0], "assistant", [call()])
    monkeypatch.delenv("FOREMAN_TOOL_RECOVERY_ENABLED")
    before = [(r.id, r.content_json) for r in source(db_url, conversation)]
    async with conversation_run_guard(guild, conversation) as recovered:
        assert recovered == []
    assert [(r.id, r.content_json) for r in source(db_url, conversation)] == before


async def test_ownership_loss_has_its_own_user_message():
    from contextlib import asynccontextmanager

    from foreman.run import ForemanRun, RunConfig
    from test_foreman_run import FakeHistory, FakeLLM, RecordingJournal, _text_block

    @asynccontextmanager
    async def lost_guard():
        yield []
        raise ConversationOwnershipError("ownership was lost")

    journal = RecordingJournal()
    await ForemanRun(
        RunConfig(guild_id="g", user_id="u", task_id=None, trigger=None, max_rounds=1),
        llm=FakeLLM([[_text_block("done")]]),
        tools=None,
        journal=journal,
        history=FakeHistory(),
        run_guard=lost_guard(),
    ).execute("continue", system_blocks=[], state_preamble="", audit_system="sys")
    assert "database ownership" in journal.calls[-1][1]
    assert "failed validation" not in journal.calls[-1][1]


async def test_lost_database_ownership_stops_run_and_allows_next_run_to_recover(
    client, monkeypatch
):
    from foreman.recovery import _RUN_LOCK_NAMESPACE
    from sqlalchemy import text

    _, db_url = client
    guild = "recovery-lost-owner"
    conversation, rows = seed(db_url, guild)
    monkeypatch.setattr("foreman.recovery._OWNERSHIP_CHECK_INTERVAL", 0.01)
    entered = asyncio.Event()

    async def run():
        async with conversation_run_guard(guild, conversation):
            append(db_url, conversation, rows[0], "assistant", [call()])
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(run())
    await entered.wait()
    with _sync_session(db_url) as db:
        terminated = db.execute(
            text(
                "SELECT pg_terminate_backend(pid) FROM pg_locks "
                "WHERE locktype='advisory' AND classid=:namespace AND objid=:conversation AND granted"
            ),
            {"namespace": _RUN_LOCK_NAMESPACE, "conversation": conversation},
        ).scalar()
        assert terminated
    with pytest.raises(ConversationOwnershipError, match="ownership was lost"):
        await asyncio.wait_for(task, timeout=2)
    async with conversation_run_guard(guild, conversation) as recovered:
        assert len(recovered) == 1


async def test_old_owner_cannot_append_results_after_successor_has_recovered(client, monkeypatch):
    from foreman.recovery import _RUN_LOCK_NAMESPACE
    from foreman.runner import _save_turn
    from sqlalchemy import text

    _, db_url = client
    guild = "recovery-stale-writer"
    conversation, _ = seed(db_url, guild)
    monkeypatch.setattr("foreman.recovery._OWNERSHIP_CHECK_INTERVAL", 60)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def old_run():
        async with conversation_run_guard(guild, conversation):
            parent = await _save_turn(
                guild, "owner", "assistant", [call()], conversation_id=conversation
            )
            entered.set()
            await release.wait()
            await _save_turn(
                guild,
                "owner",
                "user",
                [{"type": "tool_result", "tool_use_id": "lost", "content": "late real result"}],
                conversation_id=conversation,
                parent_id=parent,
                is_tool_response=True,
            )

    task = asyncio.create_task(old_run())
    await entered.wait()
    try:
        with _sync_session(db_url) as db:
            assert db.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_locks "
                    "WHERE locktype='advisory' AND classid=:namespace AND objid=:conversation AND granted"
                ),
                {"namespace": _RUN_LOCK_NAMESPACE, "conversation": conversation},
            ).scalar()
        async with asyncio.timeout(2):
            async with conversation_run_guard(guild, conversation) as recovered:
                assert len(recovered) == 1
        before = [(r.id, r.content_json) for r in source(db_url, conversation)]
        release.set()
        with pytest.raises(ConversationOwnershipError):
            await asyncio.wait_for(task, timeout=2)
        assert [(r.id, r.content_json) for r in source(db_url, conversation)] == before
        _check_pairs(source(db_url, conversation))
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    "invalid", ["duplicate", "conflicting-result", "bad-outcome", "foreign-parent"]
)
async def test_invalid_recovery_evidence_fails_closed(client, invalid):
    from foreman.checkpoints import INTERRUPTION_RECORD

    _, db_url = client
    guild = f"recovery-invalid-{invalid}"
    conversation, rows = seed(db_url, guild)
    pending = append(db_url, conversation, rows[0], "assistant", [call()])
    record = dict(INTERRUPTION_RECORD)
    parent = pending.id
    if invalid == "bad-outcome":
        record["outcome"] = "success"
    if invalid == "foreign-parent":
        other, other_rows = seed(db_url, guild + "-other")
        parent = append(db_url, other, other_rows[0], "assistant", [call()]).id
    if invalid == "conflicting-result":
        append(
            db_url,
            conversation,
            rows[0],
            "user",
            [{"type": "tool_result", "tool_use_id": "lost", "content": "done"}],
            is_tool_response=1,
            parent_id=pending.id,
        )
    append(db_url, conversation, rows[0], "system", record, parent_id=parent)
    if invalid == "duplicate":
        append(db_url, conversation, rows[0], "system", record, parent_id=parent)
    before = [(r.id, r.content_json) for r in source(db_url, conversation)]
    with pytest.raises(CheckpointError):
        async with conversation_run_guard(guild, conversation):
            pytest.fail("Invalid recovery evidence must not activate")
    assert [(r.id, r.content_json) for r in source(db_url, conversation)] == before


async def test_compaction_cannot_cover_call_without_later_recovery_evidence(client):
    from foreman.checkpoints import prepare_checkpoint, publish_checkpoint, read_checkpoint

    _, db_url = client
    guild = "recovery-cutoff"
    conversation, rows = seed(db_url, guild)
    pending = append(db_url, conversation, rows[0], "assistant", [call()])
    human = append(db_url, conversation, rows[0], "user", "later input")
    async with conversation_run_guard(guild, conversation):
        pass
    audit = source(db_url, conversation)[-1]
    latest = append(db_url, conversation, rows[0], "user", "latest input")
    with pytest.raises(CheckpointError):
        await prepare_checkpoint(guild, conversation, cutoff_id=human.id)
    old = datetime.now(UTC) - timedelta(hours=2)
    with _sync_session(db_url) as db:
        for row in source(db_url, conversation):
            if row.id != latest.id:
                row.created_at = old
                db.merge(row)
        db.commit()
    cutoffs = _closed_hour_cutoffs(
        source(db_url, conversation), datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    )
    assert human.id not in cutoffs
    assert audit.id in cutoffs
    prepared = await prepare_checkpoint(guild, conversation, cutoff_id=audit.id)
    assert audit.id in prepared.source_ids
    assert any(
        t.id == audit.id and "outcome is unknown" in t.content_json for t in prepared.uncovered
    )
    checkpoint = await publish_checkpoint(
        guild, prepared, summary(audit.id), model="fixture", prompt_version="fixture"
    )
    assert (await read_checkpoint(guild, conversation)).checkpoint.id == checkpoint.id
    with _sync_session(db_url) as db:
        assert db.get(ForemanCheckpoint, checkpoint.id) is not None
    assert pending.id < human.id < audit.id
