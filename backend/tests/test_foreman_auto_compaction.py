"""Automatic, source-preserving conversation compaction regressions (#1760)."""

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from foreman.checkpoints import (
    CheckpointError,
    prepare_checkpoint,
    read_checkpoint,
    summary_message,
)
from foreman.history import ConversationHistory
from foreman.message_utils import estimate_tokens
from helpers import _sync_session
from models import ForemanCheckpoint, ForemanTurn
from sqlmodel import select
from test_foreman_checkpoints import publish, seed, tool_rows


@pytest.fixture
def automatic_publisher(monkeypatch):
    sources = []

    async def generate(guild, conversation, *, cutoff_id):
        source = await prepare_checkpoint(guild, conversation, cutoff_id=cutoff_id)
        sources.append(source)
        return await publish(guild, source)

    builder = AsyncMock(side_effect=generate)
    monkeypatch.setattr("foreman.history.generate_checkpoint", builder)
    return builder, sources


def messages(rows):
    return [
        {"role": row.role, "content": json.loads(row.content_json)}
        for row in rows
        if row.role != "system"
    ]


def append_users(db_url, conversation, guild_pk, contents):
    with _sync_session(db_url) as db:
        rows = [
            ForemanTurn(
                guild_id=guild_pk,
                conversation_id=conversation,
                user_id="other-actor",
                role="user",
                content_json=json.dumps(content),
                created_at=datetime.now(UTC),
            )
            for content in contents
        ]
        db.add_all(rows)
        db.commit()
    return rows


def assert_source_unchanged(db_url, conversation, rows):
    with _sync_session(db_url) as db:
        actual = db.scalars(
            select(ForemanTurn)
            .where(ForemanTurn.conversation_id == conversation)
            .order_by(ForemanTurn.id)
        ).all()
        assert [row.model_dump() for row in actual] == [row.model_dump() for row in rows]


async def test_default_auto_compacts_full_source_before_bounded_prefetch(
    client, monkeypatch, automatic_publisher
):
    _, db_url = client
    guild = "auto-before-prefetch"
    conversation, rows = seed(db_url, guild, count=300)
    prefetch = AsyncMock(side_effect=AssertionError("bounded prefetch would discard evidence"))
    monkeypatch.setattr(ConversationHistory, "_fetch_conversation_turns", prefetch)
    builder, sources = automatic_publisher

    loaded = await ConversationHistory().load_for_llm(
        guild, "owner", conversation, token_budget=1500
    )

    builder.assert_awaited_once()
    prefetch.assert_not_awaited()
    source = sources[0]
    assert source.source_count > 256  # Cross the source reader's page boundary.
    assert source.source_ids == tuple(row.id for row in rows[: source.source_count])
    assert [turn.id for turn in source.uncovered] == list(source.source_ids)
    context = await read_checkpoint(guild, conversation)
    assert context.checkpoint.generation == 1
    assert loaded == [summary_message(context.checkpoint), *messages(context.suffix)]
    assert source.source_count + len(context.suffix) == len(rows)
    assert estimate_tokens(loaded) <= 1500
    assert_source_unchanged(db_url, conversation, rows)


async def test_default_auto_reuses_stable_memory_exact_recent_pair_and_latest_state(
    client, automatic_publisher
):
    _, db_url = client
    guild = "auto-stable-pair"
    conversation, rows = seed(db_url, guild, count=24)
    tool_rows(db_url, rows[-4:])
    checkpoint = await publish(
        guild, await prepare_checkpoint(guild, conversation, cutoff_id=rows[-3].id)
    )
    builder, _ = automatic_publisher
    first = await ConversationHistory().load_for_llm(
        guild, "owner", conversation, token_budget=1500
    )
    assert first == [summary_message(checkpoint), *messages(rows[-2:])]
    latest_state = [
        {"type": "text", "text": "<state>latest authoritative state: task done</state>"},
        {"type": "text", "text": "What remains?"},
    ]
    appended = append_users(db_url, conversation, rows[0].guild_id, [latest_state])

    restarted = await ConversationHistory().load_for_llm(
        guild, "other-actor", conversation, token_budget=1500
    )

    assert restarted == [*first, *messages(appended)]
    assert restarted[1:3] == messages(rows[-2:])
    assert restarted[-1]["content"] == latest_state
    assert (await read_checkpoint(guild, conversation)).checkpoint.id == checkpoint.id
    debug = await ConversationHistory().load_for_debug(guild, "owner", conversation)
    assert [{"role": m["role"], "content": m["content"]} for m in debug["messages"]] == restarted
    assert debug["checkpoint"]["generation"] == 1
    assert debug["total"] == len(rows) + len(appended)
    builder.assert_not_awaited()
    assert_source_unchanged(db_url, conversation, rows + appended)


async def test_auto_builds_one_incremental_generation_only_after_threshold_crossed(
    client, automatic_publisher
):
    _, db_url = client
    guild = "auto-incremental"
    conversation, rows = seed(db_url, guild, count=24)
    builder, sources = automatic_publisher
    first = await ConversationHistory().load_for_llm(
        guild, "owner", conversation, token_budget=1500
    )
    initial = (await read_checkpoint(guild, conversation)).checkpoint
    small = append_users(db_url, conversation, rows[0].guild_id, ["A short follow-up"])
    assert estimate_tokens(first + messages(small)) < 1500 * 0.65
    for _ in range(2):
        assert await ConversationHistory().load_for_llm(
            guild, "owner", conversation, token_budget=1500
        ) == first + messages(small)
    assert builder.await_count == 1

    large = append_users(db_url, conversation, rows[0].guild_id, ["new evidence " + "y" * 200] * 20)
    assert estimate_tokens(first + messages(small + large)) > 1500 * 0.65
    second = await ConversationHistory().load_for_llm(
        guild, "owner", conversation, token_budget=1500
    )

    assert builder.await_count == 2
    source = sources[1]
    assert source.previous_id == initial.id
    assert source.previous_generation == 1
    assert source.previous_summary_json == initial.summary_json
    all_rows = rows + small + large
    assert [turn.id for turn in source.uncovered] == [
        row.id for row in all_rows if initial.source_end_id < row.id <= source.source_end_id
    ]
    context = await read_checkpoint(guild, conversation)
    assert context.checkpoint.generation == 2
    assert context.checkpoint.predecessor_id == initial.id
    assert context.checkpoint.source_count > initial.source_count
    assert second == [summary_message(context.checkpoint), *messages(context.suffix)]
    assert (
        await ConversationHistory().load_for_llm(guild, "owner", conversation, token_budget=1500)
        == second
    )
    assert builder.await_count == 2
    assert_source_unchanged(db_url, conversation, all_rows)


@pytest.mark.parametrize("has_checkpoint", [False, True])
async def test_auto_generation_failure_preserves_committed_memory_and_exact_source(
    client, monkeypatch, has_checkpoint
):
    _, db_url = client
    guild = f"auto-failure-{has_checkpoint}"
    conversation, rows = seed(db_url, guild, count=24)
    checkpoint = None
    if has_checkpoint:
        checkpoint = await publish(
            guild, await prepare_checkpoint(guild, conversation, cutoff_id=rows[7].id)
        )
    expected = [summary_message(checkpoint), *messages(rows[8:])] if checkpoint else messages(rows)
    # Trigger compaction while keeping the unchanged fallback within the hard budget.
    budget = int(estimate_tokens(expected) / 0.8)
    failed = AsyncMock(side_effect=RuntimeError("offline summarizer failure"))
    monkeypatch.setattr("foreman.history.generate_checkpoint", failed)

    loaded = await ConversationHistory().load_for_llm(
        guild, "owner", conversation, token_budget=budget
    )

    failed.assert_awaited_once()
    assert loaded == expected
    context = await read_checkpoint(guild, conversation)
    if checkpoint:
        assert context.checkpoint.id == checkpoint.id
        assert context.checkpoint.summary_json == checkpoint.summary_json
        assert context.checkpoint.generation == 1
    else:
        assert context is None
    with _sync_session(db_url) as db:
        assert len(
            db.scalars(
                select(ForemanCheckpoint).where(ForemanCheckpoint.conversation_id == conversation)
            ).all()
        ) == int(has_checkpoint)
    assert_source_unchanged(db_url, conversation, rows)


@pytest.mark.parametrize("has_checkpoint", [False, True])
async def test_auto_oversized_indivisible_suffix_stops_without_trimming_or_rebuilding(
    client, monkeypatch, has_checkpoint
):
    _, db_url = client
    guild = f"auto-oversized-{has_checkpoint}"
    conversation, rows = seed(db_url, guild, count=24)
    tool_rows(db_url, rows[-4:])
    checkpoint = None
    if has_checkpoint:
        checkpoint = await publish(
            guild, await prepare_checkpoint(guild, conversation, cutoff_id=rows[-3].id)
        )
    with _sync_session(db_url) as db:
        result = json.loads(rows[-1].content_json)
        result[0]["content"] = "x" * 10000
        rows[-1].content_json = json.dumps(result)
        db.merge(rows[-1])
        db.commit()
    builder = AsyncMock(side_effect=AssertionError("no safe shrinking cutoff exists"))
    monkeypatch.setattr("foreman.history.generate_checkpoint", builder)

    with pytest.raises(CheckpointError, match="[Ii]ntact|[Ee]xceeds"):
        await ConversationHistory().load_for_llm(guild, "owner", conversation, token_budget=1500)

    builder.assert_not_awaited()
    context = await read_checkpoint(guild, conversation, enforce_budget=False)
    if checkpoint:
        assert context.checkpoint.id == checkpoint.id
        assert messages(context.suffix) == messages(rows[-2:])
    else:
        assert context is None
    assert_source_unchanged(db_url, conversation, rows)


async def test_debug_auto_history_never_generates_a_checkpoint(client, monkeypatch):
    _, db_url = client
    guild = "auto-debug-read-only"
    conversation, rows = seed(db_url, guild, count=24)
    with _sync_session(db_url) as db:
        rows[0].content_json = json.dumps("historical evidence " + "x" * 400000)
        db.merge(rows[0])
        db.commit()
    builder = AsyncMock(side_effect=AssertionError("debug inspection must be read-only"))
    monkeypatch.setattr("foreman.history.generate_checkpoint", builder)

    debug = await ConversationHistory().load_for_debug(guild, "owner", conversation)

    builder.assert_not_awaited()
    assert await read_checkpoint(guild, conversation) is None
    assert debug["total"] == len(rows)
    assert [{"role": m["role"], "content": m["content"]} for m in debug["messages"]] == messages(
        rows
    )
    assert_source_unchanged(db_url, conversation, rows)
