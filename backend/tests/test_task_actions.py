"""Task action discovery, dispatch, stale-state protection and durable receipts."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from events import agent_owners
from helpers import (
    _sync_session,
    insert_agent,
    insert_guild,
    insert_member,
    insert_task,
    insert_worker,
    make_auth_token,
)
from models import GuildMember, Task, TaskActionRequest
from sqlmodel import select


def _seed(db_url, state, *, interactive=False, branch="feature"):
    guild = f"controls-{uuid4().hex[:8]}"
    task_id, worker_id = f"t-{guild}", f"w-{guild}"
    insert_guild(db_url, guild)
    insert_worker(db_url, guild, worker_id)
    insert_task(
        db_url,
        guild,
        task_id,
        state=state,
        worker_id=worker_id,
        branch=branch,
        description="Original work",
        user_id="another-user",
        session_id="existing-session",
    )
    if interactive:
        with _sync_session(db_url) as db:
            db.get(Task, task_id).task_type = "interactive"
            db.commit()
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    return guild, task_id, f"/guilds/{guild}/tasks/{task_id}/actions", headers


def _request(action, state, **extra):
    return {"action": action, "state": state, "request_id": str(uuid4()), **extra}


@pytest.mark.parametrize(
    "state, actions",
    [
        ("pending", ["cancel"]),
        ("blocked", ["cancel"]),
        ("awaiting-review", ["followup", "cancel", "finalize"]),
        ("done", ["followup"]),
        ("cancelled", ["followup"]),
        ("failed", ["retry", "followup"]),
        ("error", ["retry", "followup"]),
    ],
)
def test_action_options_and_invalid_transition(client, state, actions):
    api, db_url = client
    _, _, url, headers = _seed(db_url, state)
    assert api.get(url, headers=headers).json() == {"state": state, "actions": actions}
    action = "retry" if state == "awaiting-review" else "finalize"
    assert api.post(url, headers=headers, json=_request(action, state)).status_code == 409


def test_failed_interactive_task_does_not_launch_standard_work(client):
    api, db_url = client
    _, _, url, headers = _seed(db_url, "failed", interactive=True)
    assert api.get(url, headers=headers).json()["actions"] == []
    for action in ("retry", "followup"):
        body = _request(action, "failed", instructions="continue")
        assert api.post(url, headers=headers, json=body).status_code == 409


def test_action_permissions_and_replay_require_live_guild_role(client):
    api, db_url = client
    guild, task_id, url, _ = _seed(db_url, "pending")
    body = _request("cancel", "pending")
    assert api.get(url).status_code == 401
    user = "action-member"
    headers = {"Authorization": f"Bearer {make_auth_token(db_url, user)}"}
    assert api.get(url, headers=headers).status_code == 403
    insert_member(db_url, guild, user, role="viewer")
    assert api.get(url, headers=headers).json() == {"state": "pending", "actions": []}
    assert api.post(url, headers=headers, json=body).status_code == 403
    for legacy in ["cancel", "finalize", "message", "redirect", "followup"]:
        assert (
            api.post(url.replace("/actions", f"/{legacy}"), headers=headers, json={}).status_code
            == 403
        )
    insert_member(db_url, guild, user)
    insert_guild(db_url, "other-controls", owner_user_id=user)
    foreign = url.replace(guild, "other-controls", 1)
    assert api.get(foreign, headers=headers).status_code == 404
    assert api.post(foreign, headers=headers, json=body).status_code == 404
    assert api.post(url, headers=headers, json=body).json() == {
        "taskId": task_id,
        "status": "cancelled",
    }
    with _sync_session(db_url) as db:
        task = db.get(Task, task_id)
        member = db.scalar(
            select(GuildMember).where(
                GuildMember.user_id == user, GuildMember.guild_id == task.guild_id
            )
        )
        member.deleted_at = datetime.now(UTC)
        db.commit()
    assert api.post(url, headers=headers, json=body).status_code == 403


@pytest.mark.parametrize(
    "action,state,branch,tool",
    [
        ("retry", "failed", None, "assign_task"),
        ("retry", "error", "feature", "send_followup"),
        ("followup", "done", "feature", "send_followup"),
        ("followup", "failed", None, "assign_task"),
    ],
)
def test_foreman_action_once_on_original_task(client, monkeypatch, action, state, branch, tool):
    api, db_url = client
    guild, task_id, url, headers = _seed(db_url, state, branch=branch)
    trigger = AsyncMock()
    monkeypatch.setattr("foreman.triggers.trigger_foreman", trigger)
    body = _request(action, state)
    if branch or action == "followup":
        body["instructions"] = "Please check CI"
    for _ in range(2):
        assert api.post(url, headers=headers, json=body).json() == {
            "status": "queued_for_foreman",
            "taskId": task_id,
        }
    trigger.assert_awaited_once()
    args, kwargs = trigger.await_args
    assert args[:2] == (guild, "user-followup")
    assert kwargs["task_id"] == task_id and kwargs["user_id"] == "gh-user-test"
    assert tool in args[2] and task_id in args[2]
    if action == "retry":
        assert "Original work" in args[2]
    if branch or action == "followup":
        assert "Please check CI" in args[2]
    if branch:
        assert branch in args[2]
    body["instructions"] = "Different request"
    assert api.post(url, headers=headers, json=body).status_code == 409
    trigger.assert_awaited_once()


@pytest.mark.parametrize(
    "state,interactive,action,kind,status",
    [
        ("working", False, "redirect", "task-redirect", "redirected"),
        ("working", True, "message", "worker-message", "sent"),
        ("awaiting-review", True, "redirect", "task-redirect", "redirected"),
    ],
)
def test_commands_only_reach_connected_task_worker(
    client, monkeypatch, state, interactive, action, kind, status
):
    api, db_url = client
    guild, task_id, url, headers = _seed(db_url, state, interactive=interactive)
    insert_agent(
        db_url,
        guild,
        f"a-{guild}",
        worker_id=f"w-{guild}",
        current_task_id=task_id if state == "working" else None,
    )
    broadcast = AsyncMock()
    monkeypatch.setattr("routes.tasks.broadcast_msg", broadcast)
    expected = ["cancel"] if state == "working" else ["cancel", "finalize"]
    assert api.get(url, headers=headers).json()["actions"] == expected
    body = _request(action, state, instructions=" private command ")
    assert api.post(url, headers=headers, json=body).status_code == 409
    socket = AsyncMock()
    monkeypatch.setitem(agent_owners, f"a-{guild}", socket)
    assert api.get(url, headers=headers).json()["actions"] == [action, *expected]
    for _ in range(2):
        assert api.post(url, headers=headers, json=body).json() == {
            "status": status,
            "taskId": task_id,
        }
    socket.send_text.assert_awaited_once()
    wire = json.loads(socket.send_text.await_args.args[0])
    assert wire["type"] == kind and wire["taskId"] == task_id and wire["workerId"] == f"w-{guild}"
    if action == "redirect":
        assert wire["sessionId"] == "existing-session" and wire["instructions"] == "private command"
    else:
        assert wire["message"] == "private command"
    assert "private command" not in str(broadcast.await_args_list)
    with _sync_session(db_url) as db:
        receipt = db.get(TaskActionRequest, ("gh-user-test", UUID(body["request_id"])))
        assert not receipt.pending and "private command" not in str(receipt)
        assert db.get(Task, task_id).state == "working"
    row = api.get(f"/guilds/{guild}/tasks/inbox", headers=headers).json()[0]
    assert row["task_type"] == ("interactive" if interactive else "standard")


def test_external_action_rechecks_state_after_reservation(client, monkeypatch):
    from routes import tasks

    api, db_url = client
    _, task_id, url, headers = _seed(db_url, "failed")
    trigger = AsyncMock()
    monkeypatch.setattr("foreman.triggers.trigger_foreman", trigger)
    load = tasks._action_task
    calls = 0

    async def change_before_second_lock(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            with _sync_session(db_url) as db:
                db.get(Task, task_id).state = "working"
                db.commit()
        return await load(*args, **kwargs)

    monkeypatch.setattr(tasks, "_action_task", change_before_second_lock)
    body = _request("retry", "failed")
    assert api.post(url, headers=headers, json=body).status_code == 409
    trigger.assert_not_awaited()
    with _sync_session(db_url) as db:
        assert db.get(TaskActionRequest, ("gh-user-test", UUID(body["request_id"]))) is None


def test_ambiguous_send_failure_is_not_redispatched(client, monkeypatch):
    api, db_url = client
    guild, task_id, url, headers = _seed(db_url, "working", interactive=True)
    insert_agent(db_url, guild, f"a-{guild}", worker_id=f"w-{guild}", current_task_id=task_id)
    socket = AsyncMock()
    socket.send_text.side_effect = OSError("socket closed")
    monkeypatch.setitem(agent_owners, f"a-{guild}", socket)
    body = _request("message", "working", instructions="hello")
    for _ in range(2):
        assert api.post(url, headers=headers, json=body).status_code == 409
    socket.send_text.assert_awaited_once()


def test_invalid_payload_and_stale_state_never_dispatch(client, monkeypatch):
    api, db_url = client
    _, _, url, headers = _seed(db_url, "working")
    trigger = AsyncMock()
    monkeypatch.setattr("foreman.triggers.trigger_foreman", trigger)
    for body in [_request("unknown", "working"), _request("cancel", "working", request_id="bad")]:
        assert api.post(url, headers=headers, json=body).status_code == 422
    for action in ["message", "redirect", "followup"]:
        assert (
            api.post(
                url, headers=headers, json=_request(action, "working", instructions=" ")
            ).status_code
            == 400
        )
    assert api.post(url, headers=headers, json=_request("cancel", "pending")).status_code == 409
    assert (
        api.post(
            url, headers=headers, json=_request("followup", "working", instructions="later")
        ).status_code
        == 409
    )
    assert (
        api.post(
            url.replace("/actions", "/followup"), headers=headers, json={"instructions": "later"}
        ).status_code
        == 200
    )
    trigger.assert_awaited_once()


def test_cancel_and_finalize_race_has_one_winner_and_replay(client):
    api, db_url = client
    _, task_id, url, headers = _seed(db_url, "awaiting-review")
    requests = [_request(action, "awaiting-review") for action in ("cancel", "finalize")]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda body: api.post(url, headers=headers, json=body), requests))
    assert sorted(response.status_code for response in results) == [200, 409]
    winner = next(i for i, response in enumerate(results) if response.status_code == 200)
    status = "finalized" if winner else "cancelled"
    assert results[winner].json() == {"status": status, "taskId": task_id}
    assert api.post(url, headers=headers, json=requests[winner]).json() == results[winner].json()
    with _sync_session(db_url) as db:
        task = db.get(Task, task_id)
        assert task.state == ("done" if winner else "cancelled") and task.finished_at
