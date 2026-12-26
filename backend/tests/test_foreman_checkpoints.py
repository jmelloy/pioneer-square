"""Offline checkpoint coverage, source integrity, pair safety and stable replay (#1678)."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from foreman.checkpoints import (
    SUMMARY_SECTIONS,
    CheckpointError,
    prepare_checkpoint,
    publish_checkpoint,
    read_checkpoint,
    summary_message,
)
from foreman.compaction import SYSTEM_PROMPT, generate_checkpoint
from foreman.history import ConversationHistory
from foreman.message_utils import estimate_tokens
from foreman.providers.bedrock import (
    anthropic_messages_to_converse,
    anthropic_messages_to_responses_input,
)
from helpers import _sync_session, insert_conversation, insert_guild
from models import ApiRequestLog, ForemanCheckpoint, ForemanTurn, Guild
from sqlmodel import select


def seed(db_url, guild, *, count=8):
    insert_guild(db_url, guild)
    conversation = insert_conversation(db_url, guild, "owner")
    with _sync_session(db_url) as db:
        guild_pk = db.scalar(select(Guild.id).where(Guild.slug == guild))
        rows = [
            ForemanTurn(
                guild_id=guild_pk,
                conversation_id=conversation,
                user_id="owner",
                role="user",
                content_json=json.dumps(f"decision {i}: preserve access boundaries. " + "x" * 200),
                created_at=datetime.now(UTC),
            )
            for i in range(count)
        ]
        db.add_all(rows)
        db.commit()
    return conversation, rows


def summary(ref):
    result = {section: [] for section in SUMMARY_SECTIONS}
    result["goals"] = [{"text": "Preserve access boundaries", "source_ids": [ref]}]
    result["constraints"] = [{"text": "Do not broaden access", "source_ids": [ref]}]
    return result


async def publish(guild, source):
    return await publish_checkpoint(
        guild,
        source,
        summary(source.source_ids[0]),
        model="offline-reviewed-fixture",
        prompt_version="fixture-v1",
    )


async def test_restart_after_tool_call_reports_invalid_history_without_discarding_it(client):
    from foreman.run import ForemanRun, RunConfig
    from test_foreman_run import FakeLLM, RecordingJournal

    _, db_url = client
    guild = "checkpoint-restart"
    conversation, rows = seed(db_url, guild)
    source = await prepare_checkpoint(guild, conversation, cutoff_id=rows[-3].id)
    await publish(guild, source)
    with _sync_session(db_url) as db:
        pending = ForemanTurn(
            guild_id=rows[0].guild_id,
            conversation_id=conversation,
            user_id="owner",
            role="assistant",
            created_at=datetime.now(UTC),
            content_json=json.dumps(
                [{"type": "tool_use", "id": "interrupted", "name": "get_pr_status", "input": {}}]
            ),
        )
        db.add(pending)
        db.commit()
        pending_id = pending.id
        # A shutdown left the call persisted but no result; the next run starts normally.
        for role in ("system", "user"):
            db.add(
                ForemanTurn(
                    guild_id=rows[0].guild_id,
                    conversation_id=conversation,
                    user_id="owner",
                    role=role,
                    created_at=datetime.now(UTC),
                    content_json=json.dumps("continue after restart"),
                )
            )
        db.commit()
        before = list(
            db.scalars(select(ForemanTurn).where(ForemanTurn.conversation_id == conversation))
        )
        before = [(row.id, row.content_json) for row in before]
    llm = FakeLLM([])
    journal = RecordingJournal()
    run = ForemanRun(
        RunConfig(
            guild_id=guild,
            user_id="owner",
            task_id=None,
            trigger=None,
            max_rounds=1,
            conversation_id=conversation,
        ),
        llm=llm,
        tools=None,
        journal=journal,
        history=ConversationHistory(),
    )
    await run.execute("continue", system_blocks=[], state_preamble="", audit_system="sys")
    message = journal.calls[-1][1]
    assert "saved conversation history failed validation" in message
    assert f"tool-call turn {pending_id}" in message
    assert "not a context-size limit" in message
    assert llm.calls == []
    with _sync_session(db_url) as db:
        after = list(
            db.scalars(select(ForemanTurn).where(ForemanTurn.conversation_id == conversation))
        )
        assert [(row.id, row.content_json) for row in after] == before
        assert (
            db.scalar(
                select(ForemanCheckpoint.id).where(
                    ForemanCheckpoint.conversation_id == conversation
                )
            )
            is not None
        )


async def test_full_range_beyond_prefetch_bound_and_scope_isolation(client):
    _, db_url = client
    guild = "checkpoint-pages"
    conversation, rows = seed(db_url, guild, count=2107)
    other, _ = seed(db_url, "checkpoint-other")
    with _sync_session(db_url) as db:
        # Keep arbitrary user-authored state-looking text; provenance is uncertain.
        rows[0].content_json = json.dumps("<state>human constraint: never deploy</state>")
        db.merge(rows[0])
        audit = rows[1]
        audit.role = "system"
        db.merge(audit)
        db.commit()
    source = await prepare_checkpoint(guild, conversation, cutoff_id=rows[-3].id)
    assert source.source_count == 2105
    assert len(source.uncovered) == 2104
    assert source.uncovered[0].id == rows[0].id
    assert source.uncovered[0].content_json == rows[0].content_json
    assert [row.id for row in source.uncovered] == [
        row.id for row in rows[:-2] if row.role != "system"
    ]
    assert source.source_start_id == rows[0].id
    assert source.source_end_id == rows[-3].id
    checkpoint = await publish(guild, source)
    context = await read_checkpoint(guild, conversation)
    assert context.checkpoint.id == checkpoint.id
    assert [row.id for row in context.suffix] == [row.id for row in rows[-2:]]
    with pytest.raises(CheckpointError, match="guild"):
        await prepare_checkpoint(guild, other, cutoff_id=rows[-3].id)
    with _sync_session(db_url) as db:
        assert len(
            db.scalars(select(ForemanTurn).where(ForemanTurn.conversation_id == conversation)).all()
        ) == len(rows)


async def test_off_and_shadow_do_not_change_history_and_no_legacy_pooling(client, monkeypatch):
    _, db_url = client
    guild = "checkpoint-off"
    conversation, rows = seed(db_url, guild)
    baseline = await ConversationHistory(checkpoint_mode="off").load_for_llm(
        guild, "owner", conversation
    )
    source = await prepare_checkpoint(guild, conversation, cutoff_id=rows[-3].id)
    await publish(guild, source)
    assert (
        await ConversationHistory(checkpoint_mode="off").load_for_llm(guild, "owner", conversation)
        == baseline
    )
    logger = Mock()
    monkeypatch.setattr("foreman.history.logger", logger)
    assert (
        await ConversationHistory(checkpoint_mode="shadow").load_for_llm(
            guild, "owner", conversation
        )
        == baseline
    )
    logger.info.assert_called_once_with(
        "conversation=%s shadow checkpoint generation=%s validated", conversation, 1
    )
    # Same actor in a fresh conversation and null-conversation history stay isolated.
    other = insert_conversation(db_url, guild, "owner")
    with pytest.raises(CheckpointError, match="requires a committed checkpoint"):
        await ConversationHistory(checkpoint_mode="read").load_for_llm(guild, "owner", other)
    with _sync_session(db_url) as db:
        db.add(
            ForemanTurn(
                guild_id=rows[0].guild_id,
                user_id="legacy-owner",
                role="user",
                content_json=json.dumps("legacy only"),
                created_at=datetime.now(UTC),
            )
        )
        db.commit()
    assert await ConversationHistory(checkpoint_mode="read").load_for_llm(
        guild, "legacy-owner"
    ) == [{"role": "user", "content": "legacy only"}]
    with pytest.raises(ValueError, match="mode"):
        ConversationHistory(checkpoint_mode="automatic")


async def test_stable_restart_replay_exact_suffix_and_provider_prefix(client):
    _, db_url = client
    guild = "checkpoint-prefix"
    conversation, rows = seed(db_url, guild)
    source = await prepare_checkpoint(guild, conversation, cutoff_id=rows[-3].id)
    checkpoint = await publish(guild, source)
    first = await ConversationHistory(checkpoint_mode="read").load_for_llm(
        guild, "owner", conversation
    )
    assert first == [summary_message(checkpoint)] + [
        {"role": row.role, "content": json.loads(row.content_json)} for row in rows[-2:]
    ]
    latest_state = [
        {"type": "text", "text": "<state>latest authoritative state</state>"},
        {"type": "text", "text": "new question"},
    ]
    with _sync_session(db_url) as db:
        db.add(
            ForemanTurn(
                guild_id=rows[0].guild_id,
                conversation_id=conversation,
                user_id="other-actor",
                role="user",
                content_json=json.dumps(latest_state),
                created_at=datetime.now(UTC),
            )
        )
        db.commit()
    # A fresh history object/session simulates restart; neither summary nor suffix is rewritten.
    restarted = await ConversationHistory(checkpoint_mode="read").load_for_llm(
        guild, "other-actor", conversation
    )
    assert restarted[:-1] == first
    assert restarted[-1]["content"] == latest_state
    _, first_wire = anthropic_messages_to_converse([], first)
    _, next_wire = anthropic_messages_to_converse([], restarted)
    assert next_wire[: len(first_wire)] == first_wire
    first_responses = anthropic_messages_to_responses_input([], first)
    next_responses = anthropic_messages_to_responses_input([], restarted)
    assert next_responses[: len(first_responses)] == first_responses
    debug = await ConversationHistory(checkpoint_mode="read").load_for_debug(
        guild, "owner", conversation
    )
    assert [{"role": m["role"], "content": m["content"]} for m in debug["messages"]] == restarted
    assert debug["total"] == len(rows) + 1
    assert debug["checkpoint"]["source_count"] == len(rows) - 2
    assert debug["messages"][0]["id"] is None


def tool_rows(db_url, rows, *, partial=False, wrong_parent=False):
    with _sync_session(db_url) as db:
        use = rows[2]
        use.role = "assistant"
        use.content_json = json.dumps(
            [
                {"type": "tool_use", "id": "tool-a", "name": "read", "input": {}},
                {"type": "tool_use", "id": "tool-b", "name": "read", "input": {}},
            ]
        )
        result = rows[3]
        result.is_tool_response = 1
        result.parent_id = rows[0].id if wrong_parent else use.id
        result.content_json = json.dumps(
            [
                {"type": "tool_result", "tool_use_id": tool_id, "content": "done"}
                for tool_id in (["tool-a"] if partial else ["tool-a", "tool-b"])
            ]
        )
        db.merge(use)
        db.merge(result)
        db.commit()


async def test_cutoff_cannot_split_tool_batch_and_recent_pair_is_exact(client):
    _, db_url = client
    guild = "checkpoint-pairs"
    conversation, rows = seed(db_url, guild)
    tool_rows(db_url, rows)
    with pytest.raises(CheckpointError, match="incomplete tool batch"):
        await prepare_checkpoint(guild, conversation, cutoff_id=rows[2].id)
    before_pair = await prepare_checkpoint(guild, conversation, cutoff_id=rows[1].id)
    await publish(guild, before_pair)
    messages = await ConversationHistory(checkpoint_mode="read").load_for_llm(
        guild, "owner", conversation
    )
    assert messages[1]["content"] == json.loads(rows[2].content_json)
    assert messages[2]["content"] == json.loads(rows[3].content_json)
    after_pair = await prepare_checkpoint(guild, conversation, cutoff_id=rows[3].id)
    assert after_pair.source_start_id == rows[2].id
    assert [row.id for row in after_pair.uncovered] == [rows[2].id, rows[3].id]


@pytest.mark.parametrize("partial,wrong_parent", [(True, False), (False, True)])
async def test_partial_batch_or_wrong_parent_is_rejected(client, partial, wrong_parent):
    _, db_url = client
    guild = f"checkpoint-bad-pairs-{partial}-{wrong_parent}"
    conversation, rows = seed(db_url, guild)
    tool_rows(db_url, rows, partial=partial, wrong_parent=wrong_parent)
    with pytest.raises(CheckpointError, match="split tool batch"):
        await prepare_checkpoint(guild, conversation, cutoff_id=rows[3].id)


async def test_append_during_build_generation_cas_and_incremental_coverage(client):
    _, db_url = client
    guild = "checkpoint-cas"
    conversation, rows = seed(db_url, guild)
    source = await prepare_checkpoint(guild, conversation, cutoff_id=rows[3].id)
    with _sync_session(db_url) as db:
        appended = ForemanTurn(
            guild_id=rows[0].guild_id,
            conversation_id=conversation,
            user_id="owner",
            role="user",
            content_json=json.dumps("arrived while builder was outside transaction"),
            created_at=datetime.now(UTC),
        )
        db.add(appended)
        db.commit()
    results = await asyncio.gather(
        publish(guild, source), publish(guild, source), return_exceptions=True
    )
    winners = [result for result in results if isinstance(result, ForemanCheckpoint)]
    losers = [result for result in results if isinstance(result, CheckpointError)]
    assert len(winners) == len(losers) == 1
    assert "compare-and-swap" in str(losers[0])
    assert (await read_checkpoint(guild, conversation)).suffix[-1].id == appended.id
    source2 = await prepare_checkpoint(guild, conversation, cutoff_id=rows[-2].id)
    assert source2.previous_generation == 1
    assert source2.source_start_id == rows[4].id
    assert [row.id for row in source2.uncovered] == [row.id for row in rows[4:-1]]
    second = await publish(guild, source2)
    assert second.generation == 2
    assert second.predecessor_id == winners[0].id
    with _sync_session(db_url) as db:
        assert (
            len(
                db.scalars(
                    select(ForemanCheckpoint).where(
                        ForemanCheckpoint.conversation_id == conversation
                    )
                ).all()
            )
            == 2
        )


@pytest.mark.parametrize("mutation", ["update", "delete", "reset"])
async def test_source_mutation_invalidates_build_and_restart_read(client, mutation, monkeypatch):
    _, db_url = client
    guild = "checkpoint-mutation-" + mutation
    conversation, rows = seed(db_url, guild)
    source = await prepare_checkpoint(guild, conversation, cutoff_id=rows[3].id)
    await publish(guild, source)
    next_source = await prepare_checkpoint(guild, conversation, cutoff_id=rows[-2].id)
    with _sync_session(db_url) as db:
        changed = db.get(ForemanTurn, rows[0].id)
        if mutation == "update":
            changed.content_json = json.dumps("changed decision")
        elif mutation == "delete":
            db.delete(changed)
        else:
            for row in db.scalars(
                select(ForemanTurn).where(ForemanTurn.conversation_id == conversation)
            ).all():
                db.delete(row)
        db.commit()
    with pytest.raises(CheckpointError, match="source changed"):
        await publish(guild, next_source)
    with pytest.raises(CheckpointError, match="source changed"):
        await ConversationHistory(checkpoint_mode="read").load_for_llm(guild, "owner", conversation)
    logger = Mock()
    monkeypatch.setattr("foreman.history.logger", logger)
    shadow = await ConversationHistory(checkpoint_mode="shadow").load_for_llm(
        guild, "owner", conversation
    )
    assert shadow == await ConversationHistory(checkpoint_mode="off").load_for_llm(
        guild, "owner", conversation
    )
    with pytest.raises(CheckpointError, match="source changed"):
        await ConversationHistory().load_for_llm(guild, "owner", conversation)
    logger.warning.assert_called_once_with(
        "conversation=%s shadow checkpoint rejected", conversation
    )


@pytest.mark.parametrize(
    "invalid", ["missing_section", "empty", "foreign_citation", "tool_block", "large"]
)
async def test_invalid_summary_never_publishes_or_rewrites_source(client, invalid):
    _, db_url = client
    guild = "checkpoint-summary-" + invalid
    conversation, rows = seed(db_url, guild)
    source = await prepare_checkpoint(guild, conversation, cutoff_id=rows[-3].id)
    candidate = summary(rows[0].id)
    if invalid == "missing_section":
        del candidate["constraints"]
    elif invalid == "empty":
        candidate = {section: [] for section in SUMMARY_SECTIONS}
    elif invalid == "foreign_citation":
        candidate["goals"][0]["source_ids"] = [rows[-1].id]
    elif invalid == "tool_block":
        candidate["goals"][0] = {"type": "tool_use", "id": "injected"}
    else:
        candidate["goals"][0]["text"] = "x" * 10_000
    with pytest.raises(CheckpointError):
        await publish_checkpoint(guild, source, candidate, model="fixture", prompt_version="1")
    assert await read_checkpoint(guild, conversation) is None
    with _sync_session(db_url) as db:
        actual = db.scalars(
            select(ForemanTurn)
            .where(ForemanTurn.conversation_id == conversation)
            .order_by(ForemanTurn.id)
        ).all()
        assert [row.content_json for row in actual] == [row.content_json for row in rows]


async def test_oversized_exact_suffix_fails_closed_instead_of_trimming(client, monkeypatch):
    _, db_url = client
    guild = "checkpoint-budget"
    conversation, rows = seed(db_url, guild)
    source = await prepare_checkpoint(guild, conversation, cutoff_id=rows[-3].id)
    await publish(guild, source)
    monkeypatch.setattr("foreman.checkpoints.FOREMAN_CONTEXT_TOKEN_BUDGET", 1)
    with pytest.raises(CheckpointError, match="exact suffix exceeds"):
        await ConversationHistory(checkpoint_mode="read").load_for_llm(guild, "owner", conversation)


async def test_abandoned_builder_never_activates_and_no_cutoff_policy_is_guessed(client):
    _, db_url = client
    guild = "checkpoint-abandoned"
    conversation, rows = seed(db_url, guild)
    await prepare_checkpoint(guild, conversation, cutoff_id=rows[3].id)
    assert await read_checkpoint(guild, conversation) is None
    with pytest.raises(CheckpointError, match="verbatim suffix"):
        await prepare_checkpoint(guild, conversation, cutoff_id=rows[-1].id)
    with pytest.raises(CheckpointError, match="verbatim suffix"):
        await prepare_checkpoint(guild, conversation, cutoff_id=rows[-1].id + 10000)


@pytest.fixture
def compaction_model(monkeypatch):
    """Exercise RealLLM request accounting, replacing only the provider boundary."""
    from foreman import runner

    monkeypatch.setattr(runner, "_load_foreman_config", AsyncMock(return_value={}))
    monkeypatch.setattr(
        runner, "resolve_foreman_client", AsyncMock(return_value=(None, "offline", "fixture"))
    )
    calls = []

    async def complete(*args, **kwargs):
        payload = json.loads(kwargs["messages"][0]["content"])
        calls.append(payload)
        assert kwargs["tools"] == []
        assert kwargs["tool_choice"] is None
        candidate = summary(payload["new_source"][0]["id"])
        raw = {
            "content": [{"type": "text", "text": json.dumps(candidate)}],
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 100,
                "output_tokens": 50,
                "cache_read_input_tokens": 20,
                "cache_creation_input_tokens": 10,
            },
        }
        return SimpleNamespace(
            response=runner._ProxyResponse(raw),
            response_dict=raw,
            request_id=f"offline-{uuid4().hex}",
            provider="offline",
            model="proxy-effective-model",
        )

    provider = AsyncMock(side_effect=complete)
    monkeypatch.setattr(runner, "_call_llm", provider)
    return provider, calls, complete


async def test_generation_incremental_full_coverage_and_separate_usage(client, compaction_model):
    _, db_url = client
    guild = "generation-incremental"
    conversation, rows = seed(db_url, guild, count=300)
    first_source = await prepare_checkpoint(guild, conversation, cutoff_id=rows[3].id)
    first = await publish(guild, first_source)
    _, calls, _ = compaction_model
    checkpoint = await generate_checkpoint(guild, conversation, cutoff_id=rows[-2].id)
    assert checkpoint.predecessor_id == first.id
    assert checkpoint.model == "proxy-effective-model"
    assert checkpoint.source_count == 295
    assert calls[0]["prior_summary"] is None
    assert [turn["id"] for call in calls for turn in call["new_source"]] == [
        row.id for row in rows[4:-1]
    ]
    assert len(calls) == 1
    assert (
        estimate_tokens(
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(calls[0])},
            ]
        )
        > 16000
    )
    with _sync_session(db_url) as db:
        logs = db.scalars(
            select(ApiRequestLog).where(ApiRequestLog.conversation_id == conversation)
        ).all()
        assert len(logs) == len(calls)
        assert all(log.trigger == "compaction" and log.outcome == "success" for log in logs)
        assert all(
            (log.input_tokens, log.output_tokens, log.cache_read_tokens, log.cache_write_tokens)
            == (100, 50, 20, 10)
            for log in logs
        )
        assert (
            len(
                db.scalars(
                    select(ForemanTurn).where(ForemanTurn.conversation_id == conversation)
                ).all()
            )
            == 300
        )


async def test_generation_submits_large_tool_exchange_whole(client, compaction_model):
    _, db_url = client
    guild = "generation-pairs"
    conversation, rows = seed(db_url, guild, count=20)
    tool_rows(db_url, rows)
    with _sync_session(db_url) as db:
        result = json.loads(rows[3].content_json)
        result[0]["content"] = "x" * 80000
        rows[3].content_json = json.dumps(result)
        db.merge(rows[3])
        db.commit()
    _, calls, _ = compaction_model

    await generate_checkpoint(guild, conversation, cutoff_id=rows[-2].id)

    assert len(calls) == 1
    assert calls[0]["new_source"] == [
        {
            "id": row.id,
            "role": row.role,
            "content": json.loads(row.content_json),
            "created_at": row.created_at.isoformat(),
        }
        for row in rows[:-1]
    ]


@pytest.mark.parametrize("material_change", [False, True], ids=["idle", "explicit-constraint"])
async def test_generation_delta_prompt_supports_idle_or_material_window(
    client, compaction_model, material_change
):
    _, db_url = client
    guild = f"generation-delta-{material_change}"
    conversation, rows = seed(db_url, guild)
    snapshot = (
        "<state>Open issue #4379. PRs #4383 and #4393 are already merged. "
        "Worker w-1 is online. No pending tasks.</state>"
    )
    events = [
        "Worker w-1 reconnected; no pending work.",
        "No pending tasks to assign.",
        "Do not deploy until I approve." if material_change else "Worker w-1 reconnected again.",
        "I will wait for approval." if material_change else "No pending tasks to assign.",
    ]
    with _sync_session(db_url) as db:
        for index, row in enumerate(rows[:4]):
            row.role = "user" if index % 2 == 0 else "assistant"
            row.content_json = json.dumps(
                [{"type": "text", "text": snapshot}, {"type": "text", "text": events[index]}]
                if row.role == "user"
                else events[index]
            )
            db.merge(row)
        db.commit()
    expected = {section: [] for section in SUMMARY_SECTIONS}
    if material_change:
        expected["constraints"] = [
            {"text": "Do not deploy until the user approves.", "source_ids": [rows[2].id]}
        ]
    else:
        expected["completed"] = [
            {"text": "No material change.", "source_ids": [rows[0].id, rows[2].id]}
        ]
    provider, calls, complete = compaction_model

    async def respond(*args, **kwargs):
        assert kwargs["system_blocks"] == [{"type": "text", "text": SYSTEM_PROMPT}]
        assert "not everything its state snapshots say" in SYSTEM_PROMPT
        assert "next_actions only when explicitly requested or agreed" in SYSTEM_PROMPT
        assert "Put each fact in its single best-fitting section" in SYSTEM_PROMPT
        assert "No material change." in SYSTEM_PROMPT
        result = await complete(*args, **kwargs)
        result.response.content[0].text = json.dumps(expected)
        result.response_dict["content"][0]["text"] = json.dumps(expected)
        return result

    provider.side_effect = respond
    checkpoint = await generate_checkpoint(guild, conversation, cutoff_id=rows[3].id)

    assert checkpoint.prompt_version == "compaction-v3"
    assert json.loads(checkpoint.summary_json) == expected
    assert checkpoint.source_count == 4
    assert checkpoint.source_start_id == rows[0].id
    assert checkpoint.source_end_id == rows[3].id
    assert calls[0]["prior_summary"] is None
    assert [turn["content"] for turn in calls[0]["new_source"]] == [
        json.loads(row.content_json) for row in rows[:4]
    ]
    context = await read_checkpoint(guild, conversation)
    assert [row.id for row in context.suffix] == [row.id for row in rows[4:]]
    with _sync_session(db_url) as db:
        assert [db.get(ForemanTurn, row.id).content_json for row in rows] == [
            row.content_json for row in rows
        ]


async def test_generation_later_failure_is_bounded_and_keeps_previous(client, compaction_model):
    _, db_url = client
    guild = "generation-later-failure"
    conversation, rows = seed(db_url, guild, count=30)
    first = await generate_checkpoint(guild, conversation, cutoff_id=rows[7].id)
    provider, _, _ = compaction_model
    provider.side_effect = RuntimeError("provider input limit exceeded")

    with pytest.raises(RuntimeError, match="provider input limit exceeded"):
        await generate_checkpoint(guild, conversation, cutoff_id=rows[-2].id)

    assert provider.await_count == 3
    context = await read_checkpoint(guild, conversation)
    assert context.checkpoint.id == first.id
    assert context.checkpoint.summary_json == first.summary_json
    assert [row.id for row in context.suffix] == [row.id for row in rows[8:]]
    assert [row.content_json for row in context.suffix] == [row.content_json for row in rows[8:]]
    with _sync_session(db_url) as db:
        logs = db.scalars(
            select(ApiRequestLog).where(ApiRequestLog.conversation_id == conversation)
        ).all()
        assert len(logs) == 3
        assert [log.outcome for log in sorted(logs, key=lambda log: log.id)] == [
            "success",
            "error",
            "error",
        ]
        assert all(log.trigger == "compaction" for log in logs)


@pytest.mark.parametrize(
    "invalid", ["json", "sections", "citation", "tool", "truncated", "large", "unicode"]
)
async def test_generated_invalid_output_preserves_previous(client, compaction_model, invalid):
    _, db_url = client
    guild = "generation-invalid-" + invalid
    conversation, rows = seed(db_url, guild, count=30)
    first = await publish(
        guild, await prepare_checkpoint(guild, conversation, cutoff_id=rows[1].id)
    )
    provider, _, complete = compaction_model

    async def invalid_response(*args, **kwargs):
        result = await complete(*args, **kwargs)
        candidate = summary(rows[2].id)
        if invalid == "json":
            result.response.content[0].text = "not JSON"
            return result
        if invalid == "sections":
            candidate.pop("completed")
        if invalid == "citation":
            candidate["goals"][0]["source_ids"] = [rows[-1].id]
        if invalid == "large":
            candidate["goals"][0]["text"] = "x" * 20000
        if invalid == "unicode":
            candidate["goals"][0]["text"] = "界" * 1500
        if invalid == "tool":
            result.response.content[0].type = "tool_use"
        if invalid == "truncated":
            result.response.stop_reason = "max_tokens"
        result.response.content[0].text = json.dumps(candidate)
        return result

    provider.side_effect = invalid_response
    with pytest.raises(CheckpointError):
        await generate_checkpoint(guild, conversation, cutoff_id=rows[-2].id)
    assert provider.await_count == (1 if invalid in ("large", "unicode") else 2)
    assert (await read_checkpoint(guild, conversation)).checkpoint.id == first.id
    with _sync_session(db_url) as db:
        logs = db.scalars(
            select(ApiRequestLog).where(ApiRequestLog.conversation_id == conversation)
        ).all()
        assert all(log.outcome == "error" and log.trigger == "compaction" for log in logs)
        assert all(log.input_tokens == 100 and log.cache_read_tokens == 20 for log in logs)


@pytest.mark.parametrize("race", ["publish", "mutation"])
async def test_generation_stale_publication_is_not_retried(client, compaction_model, race):
    _, db_url = client
    guild = "generation-race-" + race
    conversation, rows = seed(db_url, guild)
    first_source = await prepare_checkpoint(guild, conversation, cutoff_id=rows[1].id)
    first = await publish(guild, first_source)
    provider, _, complete = compaction_model
    winner = first

    async def concurrent_change(*args, **kwargs):
        nonlocal winner
        result = await complete(*args, **kwargs)
        if race == "publish":
            winner = await publish(
                guild, await prepare_checkpoint(guild, conversation, cutoff_id=rows[-2].id)
            )
        else:
            with _sync_session(db_url) as db:
                row = db.get(ForemanTurn, rows[3].id)
                row.content_json = json.dumps("changed source")
                db.add(row)
                db.commit()
        return result

    provider.side_effect = concurrent_change
    with pytest.raises(CheckpointError):
        await generate_checkpoint(guild, conversation, cutoff_id=rows[-2].id)
    assert provider.await_count == 1
    assert (await read_checkpoint(guild, conversation)).checkpoint.id == winner.id


async def test_generation_provider_failure_without_checkpoint_preserves_source(
    client, compaction_model
):
    _, db_url = client
    guild = "generation-provider-limit"
    conversation, rows = seed(db_url, guild, count=300)
    provider, _, _ = compaction_model
    provider.side_effect = RuntimeError("provider input limit exceeded")

    with pytest.raises(RuntimeError, match="provider input limit exceeded"):
        await generate_checkpoint(guild, conversation, cutoff_id=rows[-2].id)

    assert provider.await_count == 2
    assert await read_checkpoint(guild, conversation) is None
    with _sync_session(db_url) as db:
        actual = db.scalars(
            select(ForemanTurn)
            .where(ForemanTurn.conversation_id == conversation)
            .order_by(ForemanTurn.id)
        ).all()
        assert [row.model_dump() for row in actual] == [row.model_dump() for row in rows]


@pytest.mark.parametrize("fallback_fits", [True, False], ids=["fits", "still-too-large"])
async def test_auto_provider_failure_reuses_valid_memory_without_discarding_suffix(
    client, compaction_model, fallback_fits
):
    _, db_url = client
    guild = f"generation-auto-fallback-{fallback_fits}"
    conversation, rows = seed(db_url, guild, count=30)
    with _sync_session(db_url) as db:
        for row in rows[:-1]:
            row.created_at = datetime.now(UTC) - timedelta(hours=2)
            db.merge(row)
        db.commit()
    first = await generate_checkpoint(guild, conversation, cutoff_id=rows[7].id)
    context = await read_checkpoint(guild, conversation)
    expected = [summary_message(first)] + [
        {"role": row.role, "content": json.loads(row.content_json)} for row in rows[8:]
    ]
    budget = int(estimate_tokens(expected) / (0.8 if fallback_fits else 1.1))
    provider, _, _ = compaction_model
    provider.reset_mock()
    provider.side_effect = RuntimeError("provider input limit exceeded")

    if fallback_fits:
        assert (
            await ConversationHistory().load_for_llm(
                guild, "owner", conversation, token_budget=budget
            )
            == expected
        )
    else:
        with pytest.raises(CheckpointError, match="Intact conversation history exceeds"):
            await ConversationHistory().load_for_llm(
                guild, "owner", conversation, token_budget=budget
            )

    assert provider.await_count == 2
    refreshed = await read_checkpoint(guild, conversation)
    assert refreshed.checkpoint.model_dump() == context.checkpoint.model_dump()
    assert [row.model_dump() for row in refreshed.suffix] == [row.model_dump() for row in rows[8:]]
    with _sync_session(db_url) as db:
        actual = db.scalars(
            select(ForemanTurn)
            .where(ForemanTurn.conversation_id == conversation)
            .order_by(ForemanTurn.id)
        ).all()
        assert [row.model_dump() for row in actual] == [row.model_dump() for row in rows]


async def test_legacy_latest_cumulative_base_is_kept_once_before_independent_windows(
    client, compaction_model
):
    from foreman.checkpoints import _digest

    _, db_url = client
    guild = "checkpoint-legacy-base"
    conversation, rows = seed(db_url, guild, count=12)
    first = await publish(
        guild, await prepare_checkpoint(guild, conversation, cutoff_id=rows[2].id)
    )
    with _sync_session(db_url) as db:
        old = db.get(ForemanCheckpoint, first.id)
        old.renderer_version = 1
        # The latest legacy cumulative summary replaces earlier cumulative generations.
        legacy = ForemanCheckpoint(
            guild_id=rows[0].guild_id,
            conversation_id=conversation,
            generation=2,
            predecessor_id=first.id,
            renderer_version=1,
            source_start_id=rows[0].id,
            source_end_id=rows[5].id,
            source_count=6,
            source_digest=_digest(rows[:6]),
            summary_json=json.dumps(summary(rows[0].id)),
            model="legacy-fixture",
            prompt_version="compaction-v1",
            created_at=datetime.now(UTC),
        )
        db.add(legacy)
        db.commit()
    context = await read_checkpoint(guild, conversation)
    assert [checkpoint.id for checkpoint in context.checkpoints] == [legacy.id]
    provider, calls, _ = compaction_model
    window = await generate_checkpoint(guild, conversation, cutoff_id=rows[-2].id)
    assert provider.await_count == 1
    assert calls[0]["prior_summary"] is None
    assert [turn["id"] for turn in calls[0]["new_source"]] == [row.id for row in rows[6:-1]]
    expected = [
        summary_message(legacy),
        summary_message(window),
        *[{"role": row.role, "content": json.loads(row.content_json)} for row in rows[-1:]],
    ]
    assert await ConversationHistory().load_for_llm(guild, "owner", conversation) == expected
    assert (
        await ConversationHistory(checkpoint_mode="read").load_for_llm(guild, "owner", conversation)
        == expected
    )
    # A source edit in the legacy base still invalidates the entire active chain.
    with _sync_session(db_url) as db:
        row = db.get(ForemanTurn, rows[0].id)
        row.content_json = json.dumps("changed legacy goal")
        db.commit()
    with pytest.raises(CheckpointError, match="source changed"):
        await read_checkpoint(guild, conversation)


async def test_v2_can_cite_completed_fact_without_fabricating_legacy_goal(client):
    _, db_url = client
    guild = "checkpoint-cited-fact"
    conversation, rows = seed(db_url, guild)
    source = await prepare_checkpoint(guild, conversation, cutoff_id=rows[-3].id)
    candidate = {section: [] for section in SUMMARY_SECTIONS}
    candidate["completed"] = [{"text": "Inspected the evidence", "source_ids": [rows[0].id]}]
    checkpoint = await publish_checkpoint(
        guild, source, candidate, model="fixture", prompt_version="v2"
    )
    assert (await read_checkpoint(guild, conversation)).checkpoint.id == checkpoint.id
    with _sync_session(db_url) as db:
        old = db.get(ForemanCheckpoint, checkpoint.id)
        old.renderer_version = 1
        db.commit()
    with pytest.raises(CheckpointError, match="cited goal"):
        await read_checkpoint(guild, conversation)


@pytest.mark.parametrize("mutation", ["content", "timestamp", "delete", "summary", "guild"])
async def test_older_active_segment_is_revalidated_on_read_prepare_and_publish(client, mutation):
    _, db_url = client
    guild = "checkpoint-chain-mutation-" + mutation
    conversation, rows = seed(db_url, guild, count=20)
    first = await publish(
        guild, await prepare_checkpoint(guild, conversation, cutoff_id=rows[5].id)
    )
    await publish(guild, await prepare_checkpoint(guild, conversation, cutoff_id=rows[11].id))
    candidate = await prepare_checkpoint(guild, conversation, cutoff_id=rows[17].id)
    other, other_rows = seed(db_url, guild + "-other")
    with _sync_session(db_url) as db:
        if mutation in ("content", "timestamp", "delete"):
            old = db.get(ForemanTurn, rows[0].id)
            if mutation == "content":
                old.content_json = json.dumps("changed old source")
            elif mutation == "timestamp":
                old.created_at += timedelta(hours=1)
            else:
                db.delete(old)
        else:
            old = db.get(ForemanCheckpoint, first.id)
            if mutation == "summary":
                old.summary_json = "invalid JSON"
            else:
                old.guild_id = other_rows[0].guild_id
                old.conversation_id = other
        db.commit()
    with pytest.raises(CheckpointError):
        await read_checkpoint(guild, conversation)
    with pytest.raises(CheckpointError):
        await prepare_checkpoint(guild, conversation, cutoff_id=rows[17].id)
    with pytest.raises(CheckpointError):
        await publish(guild, candidate)


@pytest.mark.parametrize("mutation", ["gap", "overlap", "missing", "generation", "renderer"])
async def test_active_chain_rejects_gaps_overlaps_or_invalid_predecessor(client, mutation):
    from foreman.checkpoints import _digest

    _, db_url = client
    guild = "checkpoint-chain-structure-" + mutation
    conversation, rows = seed(db_url, guild, count=20)
    await publish(guild, await prepare_checkpoint(guild, conversation, cutoff_id=rows[5].id))
    second = await publish(
        guild, await prepare_checkpoint(guild, conversation, cutoff_id=rows[11].id)
    )
    with _sync_session(db_url) as db:
        changed = db.get(ForemanCheckpoint, second.id)
        if mutation in ("gap", "overlap"):
            start = 7 if mutation == "gap" else 5
            changed.source_start_id = rows[start].id
            changed.source_count = 12 - start
            changed.source_digest = _digest(rows[start:12])
            changed.summary_json = json.dumps(summary(rows[start].id))
        elif mutation == "missing":
            changed.predecessor_id = None
        elif mutation == "generation":
            changed.generation += 1
        else:
            changed.renderer_version = 99
        db.commit()
    with pytest.raises(CheckpointError):
        await read_checkpoint(guild, conversation)
