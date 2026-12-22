"""Check-in tool and dispatcher against the persisted conversation schedule."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from database import get_db
from foreman import runner
from foreman.checkins import CHECK_IN_TRIGGER, claim_due_check_in
from foreman.tools import _exec_one_tool
from helpers import insert_conversation, insert_guild
from models import Conversation


async def test_replace_cancel_and_claim_once(client, monkeypatch):
    _, url = client
    guild = "g-check-in"
    insert_guild(url, guild)
    insert_guild(url, "g-other-check-in")
    cid = insert_conversation(url, guild, user_id="check-in-user")

    async def schedule(minutes, guild_id=guild):
        call = SimpleNamespace(id="tool-1", name="schedule_check_in", input={"minutes": minutes})
        return await _exec_one_tool(guild_id, call, conversation_id=cid)

    async def due_at():
        db = await get_db()
        try:
            return (await db.get(Conversation, cid)).next_check_at
        finally:
            await db.close()

    assert not (await schedule(60)).get("is_error")
    first = await due_at()
    assert (await schedule(True))["is_error"]
    assert (await schedule(0, "g-other-check-in"))["is_error"]
    assert await due_at() == first
    assert not (await schedule(5)).get("is_error")
    assert first - await due_at() > timedelta(minutes=54)
    assert await claim_due_check_in() is None
    assert not (await schedule(0)).get("is_error")
    assert await due_at() is None

    db = await get_db()
    try:
        conversation = await db.get(Conversation, cid)
        conversation.next_check_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
    finally:
        await db.close()

    run = AsyncMock()
    monkeypatch.setattr(runner, "run_foreman_ai", run)
    spawned = []
    monkeypatch.setattr(runner, "spawn", lambda coro, **_: spawned.append(coro))
    await asyncio.gather(runner._dispatch_due_check_ins(), runner._dispatch_due_check_ins())
    await asyncio.gather(*spawned)

    run.assert_awaited_once()
    assert run.call_args.args[0] == guild
    assert run.call_args.kwargs == {
        "conversation_id": cid,
        "trigger": CHECK_IN_TRIGGER,
        "user_id": "check-in-user",
    }
    assert await due_at() is None
