"""Authenticated dialog replies go only to the task's connected worker."""

import json
from unittest.mock import AsyncMock

import pytest
from events import agent_owners
from fastapi import WebSocketDisconnect
from helpers import insert_agent, insert_guild, insert_task, insert_worker, make_auth_token


def setup_task(db_url, suffix, *, state="working", tool="pi"):
    guild = f"pi-ui-{suffix}"
    task, agent, worker = f"t-ui-{suffix}", f"a-ui-{suffix}", f"w-ui-{suffix}"
    insert_guild(db_url, guild)
    insert_worker(db_url, guild, worker)
    insert_task(db_url, guild, task, worker_id=worker, state=state, tool=tool)
    insert_agent(db_url, guild, agent, worker_id=worker, state="working", current_task_id=task)
    return guild, task, agent, worker


def auth(db_url):
    return {"Authorization": f"Bearer {make_auth_token(db_url)}"}


def test_reply_goes_only_to_owner_socket(client, monkeypatch):
    http, db_url = client
    guild, task, agent, worker = setup_task(db_url, "owner")
    ws = AsyncMock()
    monkeypatch.setitem(agent_owners, agent, ws)
    broadcast = AsyncMock()
    monkeypatch.setattr("routes.agents.broadcast_msg", broadcast)
    reply = {"id": "request-1", "value": "private text"}
    result = http.post(
        f"/guilds/{guild}/tasks/{task}/pi-ui-response", json=reply, headers=auth(db_url)
    )
    assert result.status_code == 200, result.text
    ws.send_text.assert_awaited_once()
    message = json.loads(ws.send_text.call_args.args[0])
    assert message["type"] == "pi-ui-response"
    assert message["workerId"] == worker
    assert message["taskId"] == task
    assert message["response"] == reply
    broadcast.assert_not_called()


@pytest.mark.parametrize(("state", "tool"), [("done", "pi"), ("working", "claude")])
def test_rejects_inactive_or_non_pi_task(client, state, tool):
    http, db_url = client
    guild, task, _, _ = setup_task(db_url, f"{state}-{tool}", state=state, tool=tool)
    result = http.post(
        f"/guilds/{guild}/tasks/{task}/pi-ui-response",
        json={"id": "req", "confirmed": False},
        headers=auth(db_url),
    )
    assert result.status_code == 409


def test_rejects_disconnected_worker(client):
    http, db_url = client
    guild, task, _, _ = setup_task(db_url, "offline")
    result = http.post(
        f"/guilds/{guild}/tasks/{task}/pi-ui-response",
        json={"id": "req", "cancelled": True},
        headers=auth(db_url),
    )
    assert result.status_code == 409


def test_cannot_reply_to_task_in_another_guild(client):
    http, db_url = client
    _, task, _, _ = setup_task(db_url, "other")
    insert_guild(db_url, "pi-ui-wrong")
    result = http.post(
        f"/guilds/pi-ui-wrong/tasks/{task}/pi-ui-response",
        json={"id": "req", "confirmed": True},
        headers=auth(db_url),
    )
    assert result.status_code == 404


def test_rejects_nonmember(client):
    http, db_url = client
    guild, task, _, _ = setup_task(db_url, "nonmember")
    token = make_auth_token(db_url, user_id="pi-ui-outsider")
    result = http.post(
        f"/guilds/{guild}/tasks/{task}/pi-ui-response",
        json={"id": "req", "confirmed": True},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert result.status_code == 403


def test_socket_disconnect_is_reported_as_conflict(client, monkeypatch):
    http, db_url = client
    guild, task, agent, _ = setup_task(db_url, "socket-disconnect")
    monkeypatch.setitem(agent_owners, agent, AsyncMock())
    monkeypatch.setattr("routes.agents.send_ws_message", AsyncMock(side_effect=WebSocketDisconnect))
    result = http.post(
        f"/guilds/{guild}/tasks/{task}/pi-ui-response",
        json={"id": "req", "cancelled": True},
        headers=auth(db_url),
    )
    assert result.status_code == 409


def test_requires_authentication(client):
    http, _ = client
    result = http.post(
        "/guilds/unknown/tasks/unknown/pi-ui-response", json={"id": "req", "value": "x"}
    )
    assert result.status_code in (401, 403)


@pytest.mark.parametrize(
    "reply",
    [
        {"id": "req"},
        {"id": "req", "value": "x", "confirmed": True},
        {"id": "req", "cancelled": False},
        {"id": "req", "confirmed": "true"},
        {"id": "req", "value": "x", "type": "prompt"},
    ],
)
def test_rejects_malformed_replies(client, reply):
    http, db_url = client
    insert_guild(db_url, "pi-ui-invalid")
    result = http.post(
        "/guilds/pi-ui-invalid/tasks/unknown/pi-ui-response", json=reply, headers=auth(db_url)
    )
    assert result.status_code == 422
