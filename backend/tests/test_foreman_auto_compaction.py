"""Independent closed-hour memories, exact suffixes, and read-only debug inspection."""

import json
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from foreman.checkpoints import (
    SUMMARY_SECTIONS,
    CheckpointError,
    prepare_checkpoint,
    read_checkpoint,
    summary_message,
)
from foreman.history import ConversationHistory, _closed_hour_cutoffs
from foreman.message_utils import estimate_tokens
from foreman.runner import clear_foreman_history
from helpers import _sync_session
from models import ForemanCheckpoint, ForemanTurn
from sqlmodel import select
from test_foreman_checkpoints import compaction_model, publish, seed, tool_rows  # noqa: F401

NOW = datetime(2026, 1, 2, 2, 15, tzinfo=UTC)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr("foreman.history.datetime", Clock)


def set_times(db_url, rows, times):
    with _sync_session(db_url) as db:
        for row, timestamp in zip(rows, times, strict=True):
            row.created_at = timestamp
            db.merge(row)
        db.commit()


def hourly_source(db_url, guild):
    conversation, rows = seed(db_url, guild, count=12)
    set_times(
        db_url, rows, [NOW - timedelta(hours=2)] * 5 + [NOW - timedelta(hours=1)] * 5 + [NOW] * 2
    )
    return conversation, rows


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
    set_times(db_url, rows, [NOW - timedelta(hours=1)] * 299 + [NOW])
    prefetch = AsyncMock(side_effect=AssertionError("bounded prefetch would discard evidence"))
    monkeypatch.setattr(ConversationHistory, "_fetch_conversation_turns", prefetch)
    builder, sources = automatic_publisher

    loaded = await ConversationHistory().load_for_llm(
        guild, "owner", conversation, token_budget=1500
    )

    builder.assert_awaited_once()
    prefetch.assert_not_awaited()
    source = sources[0]
    assert source.source_count == 299  # Cross the source reader's page boundary.
    assert source.source_ids == tuple(row.id for row in rows[:-1])
    assert [turn.id for turn in source.uncovered] == list(source.source_ids)
    context = await read_checkpoint(guild, conversation)
    assert context.checkpoint.generation == 1
    assert context.checkpoint.renderer_version == 2
    assert loaded == [summary_message(context.checkpoint), *messages(rows[-1:])]
    assert estimate_tokens(loaded) <= 1500
    assert_source_unchanged(db_url, conversation, rows)


async def test_two_historical_hours_have_independent_inputs_outputs_and_stable_replay(
    client, compaction_model
):
    _, db_url = client
    guild = "auto-independent-hours"
    conversation, rows = hourly_source(db_url, guild)
    provider, calls, _ = compaction_model
    loaded = await ConversationHistory().load_for_llm(guild, "owner", conversation)
    context = await read_checkpoint(guild, conversation)
    assert len(context.checkpoints) == 2
    first, second = context.checkpoints
    assert [checkpoint.source_count for checkpoint in context.checkpoints] == [5, 5]
    assert second.predecessor_id == first.id
    assert all(checkpoint.renderer_version == 2 for checkpoint in context.checkpoints)
    assert [call["prior_summary"] for call in calls] == [None, None]
    assert [[turn["id"] for turn in call["new_source"]] for call in calls] == [
        [row.id for row in rows[:5]],
        [row.id for row in rows[5:10]],
    ]
    assert [turn["created_at"] for call in calls for turn in call["new_source"]] == [
        row.created_at.isoformat() for row in rows[:10]
    ]
    assert json.loads(first.summary_json)["goals"][0]["source_ids"] == [rows[0].id]
    assert json.loads(second.summary_json)["goals"][0]["source_ids"] == [rows[5].id]
    assert loaded == [summary_message(first), summary_message(second), *messages(rows[10:])]
    assert await ConversationHistory().load_for_llm(guild, "owner", conversation) == loaded
    provider.reset_mock()
    debug = await ConversationHistory().load_for_debug(guild, "owner", conversation)
    provider.assert_not_awaited()
    assert [{"role": m["role"], "content": m["content"]} for m in debug["messages"]] == loaded
    assert debug["checkpoints"] == [
        checkpoint.model_dump(exclude={"summary_json"}) for checkpoint in context.checkpoints
    ]
    assert [message["checkpoint"] for message in debug["messages"][:2]] == debug["checkpoints"]
    assert debug["checkpoint"] == debug["checkpoints"][-1]  # Existing debug API remains valid.
    assert debug["total"] == len(rows)
    assert_source_unchanged(db_url, conversation, rows)


async def test_partial_progress_survives_second_hour_failure_and_retries_only_uncovered(
    client, compaction_model
):
    _, db_url = client
    guild = "auto-hour-partial-progress"
    conversation, rows = hourly_source(db_url, guild)
    provider, calls, complete = compaction_model

    async def fail_second(*args, **kwargs):
        if calls:
            raise RuntimeError("provider input limit exceeded")
        return await complete(*args, **kwargs)

    provider.side_effect = fail_second
    loaded = await ConversationHistory().load_for_llm(guild, "owner", conversation)
    assert provider.await_count == 3  # First hour committed; two bounded attempts at the second.
    context = await read_checkpoint(guild, conversation)
    first = context.checkpoint
    assert first.generation == 1
    assert [row.id for row in context.suffix] == [row.id for row in rows[5:]]
    assert loaded == [summary_message(first), *messages(rows[5:])]
    provider.side_effect = complete
    retried = await ConversationHistory().load_for_llm(guild, "owner", conversation)
    refreshed = await read_checkpoint(guild, conversation)
    assert refreshed.checkpoints[0].model_dump() == first.model_dump()
    assert [turn["id"] for turn in calls[-1]["new_source"]] == [row.id for row in rows[5:10]]
    assert retried == [*(summary_message(c) for c in refreshed.checkpoints), *messages(rows[10:])]
    assert_source_unchanged(db_url, conversation, rows)


async def test_sparse_first_hour_extends_to_next_closed_hour_without_losing_source(
    client, compaction_model
):
    _, db_url = client
    guild = "auto-sparse-first-hour"
    conversation, rows = seed(db_url, guild, count=8)
    set_times(db_url, rows, [NOW - timedelta(hours=2)] + [NOW - timedelta(hours=1)] * 6 + [NOW])
    with _sync_session(db_url) as db:
        rows[0].content_json = json.dumps("hello")
        db.merge(rows[0])
        db.commit()
    provider, calls, _ = compaction_model
    loaded = await ConversationHistory().load_for_llm(guild, "owner", conversation)
    context = await read_checkpoint(guild, conversation)
    assert provider.await_count == 2
    assert [[turn["id"] for turn in call["new_source"]] for call in calls] == [
        [rows[0].id],
        [row.id for row in rows[:-1]],
    ]
    assert all(call["prior_summary"] is None for call in calls)
    assert context.checkpoint.generation == 1
    assert context.checkpoint.source_count == 7
    assert loaded == [summary_message(context.checkpoint), *messages(rows[-1:])]
    assert_source_unchanged(db_url, conversation, rows)


@pytest.mark.parametrize("oversized", [False, True])
async def test_same_hour_is_verbatim_even_above_old_threshold(client, monkeypatch, oversized):
    _, db_url = client
    guild = f"auto-same-hour-{oversized}"
    conversation, rows = seed(db_url, guild, count=24)
    set_times(db_url, rows, [NOW] * len(rows))
    builder = AsyncMock(side_effect=AssertionError("same-hour source is ineligible"))
    monkeypatch.setattr("foreman.history.generate_checkpoint", builder)
    expected = messages(rows)
    budget = int(estimate_tokens(expected) / (1.1 if oversized else 0.8))
    if oversized:
        with pytest.raises(CheckpointError, match="Intact conversation history exceeds"):
            await ConversationHistory().load_for_llm(
                guild, "owner", conversation, token_budget=budget
            )
    else:
        assert (
            await ConversationHistory().load_for_llm(
                guild, "owner", conversation, token_budget=budget
            )
            == expected
        )
    builder.assert_not_awaited()
    assert await read_checkpoint(guild, conversation) is None
    assert_source_unchanged(db_url, conversation, rows)


async def test_utc_clock_boundary_enables_previous_hour_not_current_one(
    client, monkeypatch, automatic_publisher
):
    _, db_url = client
    guild = "auto-hour-boundary"
    conversation, rows = seed(db_url, guild)
    before = NOW.replace(hour=1, minute=59, second=59)
    set_times(db_url, rows, [before] * len(rows))

    class Clock(datetime):
        value = before

        @classmethod
        def now(cls, tz=None):
            return cls.value.astimezone(tz)

    monkeypatch.setattr("foreman.history.datetime", Clock)
    builder, _ = automatic_publisher
    assert await ConversationHistory().load_for_llm(guild, "owner", conversation) == messages(rows)
    builder.assert_not_awaited()
    Clock.value = NOW.replace(minute=0)
    loaded = await ConversationHistory().load_for_llm(guild, "owner", conversation)
    builder.assert_awaited_once_with(guild, conversation, cutoff_id=rows[-2].id)
    assert loaded[-1:] == messages(
        rows[-1:]
    )  # Latest instruction pinned even after its hour closes.


async def test_cross_hour_parallel_tools_and_audit_rows_remain_whole(client, automatic_publisher):
    _, db_url = client
    guild = "auto-cross-hour-tools"
    conversation, rows = seed(db_url, guild, count=12)
    tool_rows(db_url, rows)  # Parallel tool use rows[2] and exact results rows[3].
    with _sync_session(db_url) as db:
        rows[1].role = "system"
        db.merge(rows[1])
        # A system audit between tool_use and tool_result is covered, not model evidence.
        rows[4].content_json = rows[3].content_json
        rows[4].is_tool_response = 1
        rows[4].parent_id = rows[2].id
        rows[3].role = "system"
        rows[3].content_json = json.dumps("system audit between use and results")
        rows[3].is_tool_response = 0
        rows[3].parent_id = None
        db.merge(rows[3])
        db.merge(rows[4])
        db.commit()
    set_times(
        db_url, rows, [NOW - timedelta(hours=2)] * 3 + [NOW - timedelta(hours=1)] * 7 + [NOW] * 2
    )
    # Enough pre-batch source to shrink despite a leading audit row.
    with _sync_session(db_url) as db:
        rows[0].content_json = json.dumps("historical decision " * 100)
        db.merge(rows[0])
        db.commit()
    builder, sources = automatic_publisher
    await ConversationHistory().load_for_llm(guild, "owner", conversation)
    assert builder.await_count == 2
    assert [turn.id for turn in sources[0].uncovered] == [rows[0].id]
    assert [turn.id for turn in sources[1].uncovered] == [
        row.id for row in rows[2:10] if row.role != "system"
    ]
    context = await read_checkpoint(guild, conversation)
    assert context.checkpoints[0].source_end_id == rows[0].id
    assert (
        context.checkpoints[1].source_start_id == rows[1].id
    )  # Audit row is not skipped in coverage.
    assert_source_unchanged(db_url, conversation, rows)


async def test_tool_batch_completing_in_current_hour_stays_in_exact_suffix(
    client, automatic_publisher
):
    _, db_url = client
    guild = "auto-current-hour-result"
    conversation, rows = seed(db_url, guild, count=12)
    tool_rows(db_url, rows[6:])  # Use rows[8], results rows[9].
    set_times(db_url, rows, [NOW - timedelta(hours=1)] * 9 + [NOW] * 3)
    _, sources = automatic_publisher
    loaded = await ConversationHistory().load_for_llm(guild, "owner", conversation)
    assert sources[0].source_end_id == rows[7].id
    assert loaded[1:] == messages(rows[8:])
    assert_source_unchanged(db_url, conversation, rows)


@pytest.mark.parametrize("position", [2, 4])
async def test_nonmonotonic_timestamp_cannot_hide_current_hour_source(
    client, automatic_publisher, position
):
    _, db_url = client
    guild = f"auto-skewed-times-{position}"
    conversation, rows = seed(db_url, guild)
    times = [NOW - timedelta(hours=1)] * len(rows)
    times[position] = NOW
    set_times(db_url, rows, times)
    _, sources = automatic_publisher
    await ConversationHistory().load_for_llm(guild, "owner", conversation)
    assert len(sources) == 1
    assert sources[0].source_end_id == rows[position - 1].id
    assert [row.id for row in (await read_checkpoint(guild, conversation)).suffix] == [
        row.id for row in rows[position:]
    ]


def test_hour_boundaries_use_utc_and_keep_equal_timestamps_in_id_order():
    times = [
        datetime(2026, 1, 2, 1, 59, tzinfo=UTC),
        datetime(2026, 1, 1, 17, 59, tzinfo=timezone(timedelta(hours=-8))),
        datetime(2026, 1, 2, 2, 0, tzinfo=UTC),
        NOW,
    ]
    rows = [
        ForemanTurn(id=i + 1, role="user", content_json='"evidence"', created_at=timestamp)
        for i, timestamp in enumerate(times)
    ]
    assert _closed_hour_cutoffs(rows, NOW.replace(minute=0)) == [2]


async def test_clear_during_second_window_does_not_revive_first_memory(client, compaction_model):
    _, db_url = client
    guild = "auto-clear-second-hour"
    conversation, rows = hourly_source(db_url, guild)
    provider, calls, complete = compaction_model

    async def clear_second(*args, **kwargs):
        if calls:
            assert await clear_foreman_history(guild, "owner") == len(rows)
        return await complete(*args, **kwargs)

    provider.side_effect = clear_second
    assert await ConversationHistory().load_for_llm(guild, "owner", conversation) == []
    assert provider.await_count == 2  # Stale publication is not an inference retry.
    assert await read_checkpoint(guild, conversation) is None
    with _sync_session(db_url) as db:
        assert not db.scalars(
            select(ForemanCheckpoint).where(ForemanCheckpoint.conversation_id == conversation)
        ).all()


async def test_debug_auto_history_never_generates_a_checkpoint(client, monkeypatch):
    _, db_url = client
    guild = "auto-debug-read-only"
    conversation, rows = hourly_source(db_url, guild)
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


async def test_tool_only_hour_can_record_cited_fact_without_a_goal(client, compaction_model):
    _, db_url = client
    guild = "auto-tool-only-hour"
    conversation, rows = seed(db_url, guild)
    tool_rows(db_url, rows)
    with _sync_session(db_url) as db:
        for row in rows[:2]:
            row.role = "system"
            db.merge(row)
        results = json.loads(rows[3].content_json)
        results[0]["content"] = "observed worker offline; " * 100
        rows[3].content_json = json.dumps(results)
        db.merge(rows[3])
        db.commit()
    set_times(db_url, rows, [NOW - timedelta(hours=2)] * 4 + [NOW] * 4)
    provider, calls, complete = compaction_model

    async def completed_fact(*args, **kwargs):
        result = await complete(*args, **kwargs)
        candidate = {section: [] for section in SUMMARY_SECTIONS}
        candidate["completed"] = [{"text": "Observed worker offline", "source_ids": [rows[3].id]}]
        result.response.content[0].text = json.dumps(candidate)
        return result

    provider.side_effect = completed_fact
    loaded = await ConversationHistory().load_for_llm(guild, "owner", conversation)
    context = await read_checkpoint(guild, conversation)
    assert provider.await_count == 1
    assert [turn["id"] for turn in calls[0]["new_source"]] == [rows[2].id, rows[3].id]
    assert json.loads(context.checkpoint.summary_json)["goals"] == []
    assert loaded[1:] == messages(rows[4:])
    assert_source_unchanged(db_url, conversation, rows)
