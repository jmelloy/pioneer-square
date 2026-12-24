"""Worker availability belongs to each active conversation, not a fallback owner."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from foreman import runner, triggers
from helpers import _sync_session, insert_conversation, insert_guild
from models import Conversation
from sqlalchemy import update


@pytest.mark.parametrize("event", ["worker-online", "worker-offline"])
@pytest.mark.parametrize("has_active", [True, False])
async def test_worker_event_targets_only_active_guild_conversations(
    client, monkeypatch, event, has_active
):
    _, db_url = client
    guild_id = f"wc-{event}-{has_active}"
    insert_guild(db_url, guild_id)
    other_guild = f"{guild_id}-other"
    insert_guild(db_url, other_guild)
    insert_conversation(db_url, other_guild, "other-user")
    active_ids = (
        [insert_conversation(db_url, guild_id, user) for user in ["same", "same", None]]
        if has_active
        else []
    )
    for status in ["archived", "closed"]:
        cid = insert_conversation(db_url, guild_id, "same")
        with _sync_session(db_url) as db:
            db.execute(update(Conversation).where(Conversation.id == cid).values(status=status))
            db.commit()

    run = AsyncMock()
    monkeypatch.setattr(triggers, "run_foreman_ai", run)
    # Run spawned turns inline so assertions cannot race background tasks.
    pending = []
    monkeypatch.setattr(triggers, "spawn", lambda coro, **kwargs: pending.append(coro))
    await triggers.trigger_foreman(guild_id, event, "worker availability changed")
    await asyncio.gather(*pending)

    assert run.await_count == len(active_ids)
    calls = {call.kwargs["conversation_id"]: call for call in run.await_args_list}
    assert set(calls) == set(active_ids)
    for cid, user in zip(active_ids, ["same", "same", None], strict=False):
        call = calls[cid]
        assert call.args == (guild_id, "worker availability changed")
        assert call.kwargs["user_id"] == user
        assert call.kwargs["trigger"] == event


@pytest.mark.parametrize("event", ["worker-online", "worker-offline"])
async def test_worker_events_reach_both_conversations_with_same_owner(monkeypatch, event):
    entered = []
    first_entered = asyncio.Event()
    release = asyncio.Event()

    async def fake_run(*args, **kwargs):
        entered.append(kwargs["conversation_id"])
        first_entered.set()
        await release.wait()

    monkeypatch.setattr(runner, "_run_foreman_ai", fake_run)
    monkeypatch.setattr(runner, "_guild_locks", {})
    monkeypatch.setattr(runner, "_human_queues", {})
    first = asyncio.create_task(
        runner.run_foreman_ai(
            "worker-lock", "availability", user_id="same", conversation_id=1, trigger=event
        )
    )
    try:
        await asyncio.wait_for(first_entered.wait(), timeout=1)
        await runner.run_foreman_ai(
            "worker-lock", "availability", user_id="same", conversation_id=2, trigger=event
        )
        assert entered == [1]
        queued = runner._human_queues[("worker-lock", "same")]
        assert [turn.conversation_id for turn in queued] == [2]
    finally:
        release.set()
        await first
    assert entered == [1, 2]


@pytest.mark.parametrize("event", ["worker-online", "worker-offline"])
def test_worker_event_does_not_evict_human_input(monkeypatch, event):
    monkeypatch.setattr(runner, "_human_queues", {})
    monkeypatch.setattr(runner, "_HUMAN_QUEUE_MAX", 1)
    key = ("worker-queue", "same")
    runner._enqueue_human_turn(key, "worker-queue", "human", "", "same", None, trigger="chat")
    runner._enqueue_human_turn(key, "worker-queue", "worker", "", "same", None, trigger=event)
    assert [turn.human_message for turn in runner._human_queues[key]] == ["human"]


@pytest.mark.parametrize("event", ["worker-online", "worker-offline"])
def test_human_input_can_evict_worker_event(monkeypatch, event):
    monkeypatch.setattr(runner, "_human_queues", {})
    monkeypatch.setattr(runner, "_HUMAN_QUEUE_MAX", 1)
    key = ("worker-queue", "same")
    runner._enqueue_human_turn(key, "worker-queue", "worker", "", "same", None, trigger=event)
    runner._enqueue_human_turn(key, "worker-queue", "human", "", "same", None, trigger="chat")
    assert [turn.human_message for turn in runner._human_queues[key]] == ["human"]
