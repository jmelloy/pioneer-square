"""Offline checkpoint coverage, source integrity, pair safety and stable replay (#1678)."""

import asyncio
import json
from datetime import UTC, datetime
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
from foreman.compaction import generate_checkpoint
from foreman.history import ConversationHistory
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
    assert source.previous_summary_json is None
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
    assert after_pair.previous_summary_json is not None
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
    assert source2.previous_summary_json == winners[0].summary_json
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
        candidate["goals"] = []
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
    assert checkpoint.source_count == 299
    assert calls[0]["prior_summary"] == json.loads(first.summary_json)
    assert [turn["id"] for call in calls for turn in call["new_source"]] == [
        row.id for row in rows[4:-1]
    ]
    for previous_call, next_call in zip(calls, calls[1:], strict=False):
        assert next_call["prior_summary"] == summary(previous_call["new_source"][0]["id"])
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


async def test_generation_chunks_keep_tool_exchanges_whole(client, compaction_model):
    _, db_url = client
    guild = "generation-pairs"
    conversation, rows = seed(db_url, guild, count=20)
    tool_rows(db_url, rows)
    _, calls, _ = compaction_model
    await generate_checkpoint(guild, conversation, cutoff_id=rows[-2].id, input_token_budget=700)
    assert len(calls) > 1
    for call in calls:
        ids = {turn["id"] for turn in call["new_source"]}
        assert (rows[2].id in ids) == (rows[3].id in ids)


async def test_generation_chunk_failure_is_bounded_and_keeps_previous(client, compaction_model):
    _, db_url = client
    guild = "generation-chunk-failure"
    conversation, rows = seed(db_url, guild, count=30)
    first = await publish(
        guild, await prepare_checkpoint(guild, conversation, cutoff_id=rows[1].id)
    )
    provider, calls, complete = compaction_model

    async def fail_later(*args, **kwargs):
        if calls:
            raise RuntimeError("offline failure")
        return await complete(*args, **kwargs)

    provider.side_effect = fail_later
    with pytest.raises(RuntimeError, match="offline failure"):
        await generate_checkpoint(
            guild, conversation, cutoff_id=rows[-2].id, input_token_budget=700
        )
    assert provider.await_count == 3
    assert (await read_checkpoint(guild, conversation)).checkpoint.id == first.id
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
    "invalid", ["json", "sections", "citation", "future", "tool", "truncated", "large", "unicode"]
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
        candidate = summary(rows[0].id)
        if invalid == "json":
            result.response.content[0].text = "not JSON"
            return result
        if invalid == "sections":
            candidate.pop("completed")
        if invalid == "citation":
            candidate["goals"][0]["source_ids"] = [rows[-1].id]
        if invalid == "future":
            candidate["goals"][0]["source_ids"] = [rows[-2].id]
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
        await generate_checkpoint(
            guild,
            conversation,
            cutoff_id=rows[-2].id,
            input_token_budget=700 if invalid == "future" else 16000,
        )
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


async def test_generation_oversized_exchange_never_calls_model(client, compaction_model):
    _, db_url = client
    guild = "generation-oversized"
    conversation, rows = seed(db_url, guild)
    provider, _, _ = compaction_model
    with pytest.raises(CheckpointError, match="safe boundary"):
        await generate_checkpoint(guild, conversation, cutoff_id=rows[-2].id, input_token_budget=1)
    provider.assert_not_awaited()
    assert await read_checkpoint(guild, conversation) is None
