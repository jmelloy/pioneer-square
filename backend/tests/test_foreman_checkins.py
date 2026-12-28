"""Check-in tool and dispatcher against the persisted conversation schedule."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from database import get_db
from foreman import runner
from foreman.checkins import CHECK_IN_TRIGGER, claim_due_check_in, schedule_check_in
from foreman.tools import _exec_one_tool
from helpers import insert_conversation, insert_guild, insert_member, make_auth_token
from models import Conversation
from sqlmodel import col, select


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


@pytest.fixture
def check_in_route(client):
    http, url = client
    guild = "g-check-in-routes"
    insert_guild(url, guild)
    insert_guild(url, "g-check-in-cross-guild")
    cid = insert_conversation(url, guild, user_id="gh-user-test")
    headers = {"Authorization": f"Bearer {make_auth_token(url)}"}
    return http, url, guild, cid, headers


async def test_authenticated_schedule_reads_replaces_cancels(check_in_route, monkeypatch):
    http, _, guild, cid, headers = check_in_route
    path = f"/api/guilds/{guild}/conversations/{cid}"
    broadcast = AsyncMock()
    monkeypatch.setattr("foreman.conversation_service.broadcast", broadcast)
    first = datetime.now(UTC) + timedelta(hours=1)
    second = first + timedelta(hours=1)
    assert http.get(path, headers=headers).json()["next_check_at"] is None
    for due in (first, second, None):
        response = http.patch(
            path + "/check-in",
            json={"next_check_at": due.isoformat() if due else None},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        expected = due.isoformat().replace("+00:00", "Z") if due else None
        assert response.json()["next_check_at"] == expected
        assert http.get(path, headers=headers).json()["next_check_at"] == expected
        rows = http.get(f"/api/guilds/{guild}/conversations", headers=headers).json()
        assert next(c for c in rows if c["id"] == cid)["next_check_at"] == expected
        assert broadcast.call_args.args[1]["nextCheckAt"] == (due.isoformat() if due else None)
    assert http.get(path + "/messages", headers=headers).json()["messages"] == []


def test_check_in_authorization_and_guild_scope(check_in_route):
    http, url, guild, cid, headers = check_in_route
    path = f"/api/guilds/{guild}/conversations/{cid}/check-in"
    body = {"next_check_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}
    assert http.patch(path, json=body).status_code == 401
    outsider = {"Authorization": f"Bearer {make_auth_token(url, user_id='check-in-outsider')}"}
    assert http.patch(path, json=body, headers=outsider).status_code == 403
    insert_member(url, guild, "check-in-outsider")
    assert http.patch(path, json=body, headers=outsider).status_code == 403
    other = path.replace(guild, "g-check-in-cross-guild")
    assert http.patch(other, json=body, headers=headers).status_code == 404
    assert (
        http.patch(path.replace(str(cid), "99999999"), json=body, headers=headers).status_code
        == 404
    )
    shared = insert_conversation(url, guild, user_id=None)
    shared_path = f"/api/guilds/{guild}/conversations/{shared}/check-in"
    assert http.patch(shared_path, json=body, headers=outsider).status_code == 200
    assert (
        http.patch(shared_path, json={"next_check_at": None}, headers=outsider).status_code == 200
    )


@pytest.mark.parametrize(
    "value", ["yesterday", "2035-01-01T12:00:00", "2020-01-01T12:00:00Z", True]
)
def test_check_in_rejects_invalid_times_without_replacing(check_in_route, value):
    http, _, guild, cid, headers = check_in_route
    path = f"/api/guilds/{guild}/conversations/{cid}"
    due = (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    assert (
        http.patch(path + "/check-in", json={"next_check_at": due}, headers=headers).status_code
        == 200
    )
    assert (
        http.patch(path + "/check-in", json={"next_check_at": value}, headers=headers).status_code
        == 422
    )
    assert http.patch(path + "/check-in", json={}, headers=headers).status_code == 422
    assert http.get(path, headers=headers).json()["next_check_at"] == due
    assert (
        http.patch(path + "/check-in", json={"next_check_at": None}, headers=headers).status_code
        == 200
    )


async def test_check_in_offsets_and_inactive_conversations(check_in_route):
    from datetime import timezone

    http, _, guild, cid, headers = check_in_route
    path = f"/api/guilds/{guild}/conversations/{cid}"
    due = datetime.now(UTC) + timedelta(hours=1)
    for offset in (-8, 5.5, 14):
        local = due.astimezone(timezone(timedelta(hours=offset)))
        result = http.patch(
            path + "/check-in", json={"next_check_at": local.isoformat()}, headers=headers
        )
        assert result.status_code == 200
        assert datetime.fromisoformat(result.json()["next_check_at"]) == due
    db = await get_db()
    try:
        conversation = await db.get(Conversation, cid)
        conversation.status = "archived"
        conversation.next_check_at = None
        await db.commit()
    finally:
        await db.close()
    for value in (due.isoformat(), None):
        assert (
            http.patch(
                path + "/check-in", json={"next_check_at": value}, headers=headers
            ).status_code
            == 409
        )


@pytest.mark.parametrize("cancel", [False, True])
async def test_edit_before_claim_preserves_replacement_or_cancellation(client, cancel):
    _, url = client
    guild = f"g-check-in-edit-first-{cancel}"
    insert_guild(url, guild)
    cid = insert_conversation(url, guild)
    db = await get_db()
    try:
        conversation = await db.get(Conversation, cid)
        guild_pk = conversation.guild_id
        conversation.next_check_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
        await db.exec(select(Conversation).where(col(Conversation.id) == cid).with_for_update())
        # The existing dispatcher must skip a row whose edit is already in progress.
        assert await claim_due_check_in() is None
        future = None if cancel else datetime.now(UTC) + timedelta(hours=1)
        await schedule_check_in(db, guild_pk, cid, future)
        assert await claim_due_check_in() is None
        await db.refresh(conversation)
        assert conversation.next_check_at == future
    finally:
        await db.close()


async def test_claim_before_edit_does_not_erase_new_timer(client, monkeypatch):
    _, url = client
    guild = "g-check-in-claim-first"
    insert_guild(url, guild)
    cid = insert_conversation(url, guild)
    db = await get_db()
    try:
        conversation = await db.get(Conversation, cid)
        guild_pk = conversation.guild_id
        conversation.next_check_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
    finally:
        await db.close()

    claimed = asyncio.Event()
    edited = asyncio.Event()

    async def after_claim(*args, **kwargs):
        claimed.set()
        await edited.wait()

    monkeypatch.setattr("foreman.checkins.broadcast_conversation_updated", after_claim)
    claim = asyncio.create_task(claim_due_check_in())
    await claimed.wait()
    # A claim already committed can still run; a new schedule is a separate one-shot.
    monkeypatch.setattr("foreman.checkins.broadcast_conversation_updated", AsyncMock())
    future = datetime.now(UTC) + timedelta(hours=1)
    db = await get_db()
    try:
        await schedule_check_in(db, guild_pk, cid, future)
        edited.set()
        assert (await claim)[2] == cid
        assert await claim_due_check_in() is None
        await db.refresh(await db.get(Conversation, cid))
        assert (await db.get(Conversation, cid)).next_check_at == future
    finally:
        edited.set()
        await db.close()
