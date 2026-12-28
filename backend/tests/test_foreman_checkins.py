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
    broadcast = AsyncMock()
    monkeypatch.setattr("foreman.checkins.broadcast", broadcast)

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
    assert broadcast.call_args.args[1]["conversationId"] == cid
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
    assert broadcast.call_args.args[1]["conversationId"] == cid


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
    monkeypatch.setattr("foreman.checkins.broadcast", broadcast)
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
        assert broadcast.call_args.args[1] == {
            "type": "conversation-updated",
            "conversationId": cid,
        }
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


@pytest.mark.parametrize("close", [False, True])
async def test_claim_before_edit_does_not_erase_new_timer(client, monkeypatch, close):
    _, url = client
    guild = f"g-check-in-claim-first-{close}"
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

    delivered = []

    async def delayed_claim_notification(guild_id, payload):
        if not claimed.is_set():
            claimed.set()
            await edited.wait()
        delivered.append(payload)

    monkeypatch.setattr("foreman.checkins.broadcast", delayed_claim_notification)
    claim = asyncio.create_task(claim_due_check_in())
    await claimed.wait()
    # A claim already committed can still run; a new schedule is a separate one-shot.
    future = datetime.now(UTC) + timedelta(hours=1)
    db = await get_db()
    try:
        await schedule_check_in(db, guild_pk, cid, future)
        if close:
            from foreman.conversation_service import set_conversation_status

            await set_conversation_status(db, await db.get(Conversation, cid), "closed")
        edited.set()
        assert (await claim)[2] == cid
        # Notifications invalidate both clients; neither carries a stale schedule value.
        assert delivered == [{"type": "conversation-updated", "conversationId": cid}] * 2
        assert await claim_due_check_in() is None
        await db.refresh(await db.get(Conversation, cid))
        current = await db.get(Conversation, cid)
        assert current.next_check_at == (None if close else future)
        assert current.status == ("closed" if close else "active")
    finally:
        edited.set()
        await db.close()


@pytest.mark.parametrize("during_scan", [False, True])
async def test_scheduled_check_in_survives_idle_sweep(client, monkeypatch, during_scan):
    from foreman import conversation_maintenance

    _, url = client
    guild = f"g-check-in-idle-{during_scan}"
    insert_guild(url, guild)
    cid = insert_conversation(url, guild)
    db = await get_db()
    future = datetime.now(UTC) + timedelta(days=1)
    try:
        conversation = await db.get(Conversation, cid)
        guild_pk = conversation.guild_id
        conversation.updated_at = datetime.now(UTC) - timedelta(days=2)
        await db.commit()
        if during_scan:
            sweep_db = await get_db()
            execute = sweep_db.exec
            injected = False

            async def schedule_after_scan(statement, *args, **kwargs):
                nonlocal injected
                result = await execute(statement, *args, **kwargs)
                if not injected and "conversations.next_check_at IS NULL" in str(statement):
                    injected = True
                    await schedule_check_in(db, guild_pk, cid, future)
                return result

            with monkeypatch.context() as patch:
                patch.setattr(sweep_db, "exec", schedule_after_scan)
                patch.setattr(conversation_maintenance, "get_db", AsyncMock(return_value=sweep_db))
                summary = await conversation_maintenance._sweep_conversations_once(guild)
            assert injected
        else:
            await schedule_check_in(db, guild_pk, cid, future)
            summary = await conversation_maintenance._sweep_conversations_once(guild)
        assert summary == {"archived": 0, "closed": 0}
        await db.refresh(conversation)
        assert conversation.status == "active"
        assert conversation.next_check_at == future
        await schedule_check_in(db, guild_pk, cid, None)
        assert await conversation_maintenance._sweep_conversations_once(guild) == {
            "archived": 1,
            "closed": 0,
        }
    finally:
        await db.close()


async def test_simultaneous_edits_do_not_restore_due_timer(client):
    _, url = client
    guild = "g-check-in-simultaneous"
    insert_guild(url, guild)
    cid = insert_conversation(url, guild)
    ready = asyncio.Event()
    sessions = [await get_db(), await get_db()]
    try:
        conversation = await sessions[0].get(Conversation, cid)
        conversation.next_check_at = datetime.now(UTC) - timedelta(seconds=1)
        await sessions[0].commit()
        guild_pk = conversation.guild_id
        # Both requests have already read the old conversation before either edit.
        await sessions[1].get(Conversation, cid)
        future = datetime.now(UTC) + timedelta(hours=1)

        async def edit(db, due):
            await ready.wait()
            return await schedule_check_in(db, guild_pk, cid, due)

        edits = [
            asyncio.create_task(edit(db, due))
            for db, due in zip(sessions, (future, None), strict=True)
        ]
        ready.set()
        assert all(await asyncio.gather(*edits))
        await sessions[0].refresh(conversation)
        assert conversation.next_check_at in (future, None)
        assert await claim_due_check_in() is None
    finally:
        for db in sessions:
            await db.close()


async def test_cancel_refreshes_previously_loaded_schedule(client):
    _, url = client
    guild = "g-check-in-stale-read"
    insert_guild(url, guild)
    cid = insert_conversation(url, guild)
    stale, fresh = await get_db(), await get_db()
    try:
        conversation = await stale.get(Conversation, cid)
        assert conversation.next_check_at is None
        await schedule_check_in(
            fresh, conversation.guild_id, cid, datetime.now(UTC) + timedelta(hours=1)
        )
        await schedule_check_in(stale, conversation.guild_id, cid, None)
        await stale.refresh(conversation)
        assert conversation.next_check_at is None
    finally:
        await stale.close()
        await fresh.close()
