"""Membership, durable worker questions and task results for Inbox/Work."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
import ws_handlers
from helpers import (
    _sync_session,
    insert_conversation,
    insert_guild,
    insert_member,
    insert_task,
    insert_worker,
    make_auth_token,
)
from models import Guild, Task, TaskEvent, TaskLog, link_conversation_task
from sqlmodel import select


def _auth(db_url, user="gh-user-test"):
    return {"Authorization": f"Bearer {make_auth_token(db_url, user, user)}"}


@pytest.mark.parametrize("reason", [None, "pr_merged", "pr_closed_unmerged"])
def test_task_completion_reason_api_surfaces(client, reason):
    api, db_url = client
    guild = f"reason-{reason}"
    task_id = f"t-{guild}"
    insert_guild(db_url, guild)
    insert_task(db_url, guild, task_id, state="done", issue_number=7, issue_state="open")
    with _sync_session(db_url) as db:
        task = db.get(Task, task_id)
        task.completion_reason = reason
        db.add(task)
        db.commit()
    headers = _auth(db_url)
    for path in (f"/guilds/{guild}/tasks", f"/guilds/{guild}/tasks/inbox"):
        response = api.get(path, headers=headers)
        assert response.status_code == 200
        assert response.json()[0]["completion_reason"] == reason
    tree = api.get(f"/guilds/{guild}/tasks/tree", headers=headers)
    assert tree.status_code == 200
    assert tree.json()["ungrouped"][0]["completion_reason"] == reason
    log = api.get(f"/api/task/{task_id}/log", headers=headers)
    assert log.status_code == 200
    assert log.json()["task"]["completion_reason"] == reason


def test_inbox_access_and_recent_results(client):
    api, db_url = client
    insert_guild(db_url, "inbox")
    insert_guild(db_url, "elsewhere")
    insert_task(db_url, "elsewhere", "t-foreign")
    insert_task(db_url, "inbox", "t-active", user_id="another-user")
    url = "/guilds/inbox/tasks/inbox"
    assert api.get(url).status_code == 401
    assert api.get(url, headers=_auth(db_url, "outsider")).status_code == 403
    now = datetime.now(UTC)
    with _sync_session(db_url) as db:
        pk = db.scalar(select(Guild.id).where(Guild.slug == "inbox"))
        for i in range(101):
            db.add(
                Task(
                    id=f"t-result-{i}",
                    guild_id=pk,
                    user_id="gh-user-test",
                    description="Result",
                    state="failed" if i == 0 else "done",
                    created_at=now - timedelta(days=1),
                    finished_at=now - timedelta(seconds=i),
                )
            )
        db.commit()
    body = api.get(url, headers=_auth(db_url)).json()
    assert [task["id"] for task in body] == ["t-active", *(f"t-result-{i}" for i in range(100))]
    assert body[0]["can_start_conversation"] is False
    assert body[1]["state"] == "failed" and body[1]["finished_at"]
    assert body[1]["can_start_conversation"] is True
    assert body[2]["state"] == "done" and body[2]["question"] is None
    older = api.get("/guilds/inbox/tasks/t-result-100/alert", headers=_auth(db_url))
    assert older.json()["id"] == "t-result-100"


def test_alert_requires_current_membership_and_exact_task_owner(client):
    api, db_url = client
    insert_guild(db_url, "abc123")
    insert_guild(db_url, "other")
    insert_member(db_url, "abc123", "peer")
    insert_task(db_url, "abc123", "t-example", user_id="gh-user-test")
    insert_task(db_url, "abc123", "t-unowned")
    url = "/guilds/abc123/tasks/t-example/alert"
    assert api.get(url).status_code == 401
    assert api.get(url, headers=_auth(db_url, "outsider")).status_code == 403
    assert api.get(url, headers=_auth(db_url, "peer")).status_code == 404
    headers = _auth(db_url)
    assert api.get(url.replace("abc123", "other"), headers=headers).status_code == 404
    for task in ("t-unowned", "t-missing"):
        assert api.get(url.replace("t-example", task), headers=headers).status_code == 404
    task = api.get(url, headers=headers).json()
    assert task["id"] == "t-example" and task["can_start_conversation"]
    assert "user_id" not in task


@pytest.fixture
def worker(client, monkeypatch, request):
    api, db_url = client
    guild = request.node.name
    insert_guild(db_url, guild)
    insert_worker(db_url, guild, f"w-{guild}")
    monkeypatch.setattr(ws_handlers.triggers, "trigger_foreman", AsyncMock())
    monkeypatch.setattr(ws_handlers, "reset_foreman_poll", Mock())
    monkeypatch.setattr(ws_handlers, "ensure_poll_loop", Mock())
    monkeypatch.setattr(ws_handlers, "spawn", lambda coro, **kwargs: coro.close())
    with api.websocket_connect(f"/ws/{guild}") as ws:
        ws.send_json({"type": "join", "workerId": f"w-{guild}", "agentId": f"a-{guild}"})
        assert ws.receive_json()["type"] == "agent-joined"

        def send(kind, **data):
            ws.send_json(
                {
                    "type": kind,
                    "workerId": f"w-{guild}",
                    "agentId": f"a-{guild}",
                    "taskId": f"t-{guild}",
                    **data,
                }
            )
            ws.send_json({"type": "ping"})
            while ws.receive_json()["type"] != "pong":
                pass

        yield guild, send


def test_inbox_owner_question(client, worker, monkeypatch):
    api, db_url = client
    guild, send = worker
    owner = "inbox-owner"
    insert_member(db_url, guild, owner)
    insert_member(db_url, guild, "peer")
    first = insert_conversation(db_url, guild, owner)
    second = insert_conversation(db_url, guild, owner)
    task_id = f"t-{guild}"
    insert_task(
        db_url,
        guild,
        task_id,
        worker_id=f"w-{guild}",
        user_id=owner,
        state="working",
        conversation_id=first,
        issue_repo="org/repo",
        pr_url="https://github.com/org/repo/pull/1",
    )
    with _sync_session(db_url) as db:
        db.execute(link_conversation_task(second, task_id))
        for line in ("old", "latest"):
            db.add(
                TaskLog(
                    task_id=task_id, timestamp=datetime.now(UTC), line=line, data='{"private":1}'
                )
            )
        db.commit()

    send("agent-state", state="working")
    send("needs-input", lastMessage="Earlier question")
    with api.websocket_connect(f"/ws/{guild}") as observer:
        send("needs-input", state="error", lastText="Which branch?", description="Private")
        notice = observer.receive_json()
        assert notice["type"] == "needs-input" and notice["description"] == "Test task"
        assert "Which branch?" not in str(notice)
    # Real workers park the task automatically after the escalation.
    send("agent-state", state="error")
    send("agent-state", state="idle", taskId=None)
    url = f"/guilds/{guild}/tasks/inbox"
    headers = _auth(db_url, owner)
    alert = api.get(f"/guilds/{guild}/tasks/{task_id}/alert", headers=headers).json()
    assert alert["question"] == "Which branch?" and alert["conversation_id"] == first
    assert api.get(url, headers=headers).json() == [
        {
            "id": task_id,
            "state": "awaiting-review",
            "completion_reason": None,
            "name": None,
            "description": "Test task",
            "worker_id": f"w-{guild}",
            "issue_repo": "org/repo",
            "pr_url": "https://github.com/org/repo/pull/1",
            "conversation_id": first,
            "finished_at": None,
            "question": "Which branch?",
            "latest_output": "latest",
            "can_start_conversation": False,
        }
    ]
    assert api.get(url, headers=_auth(db_url, "peer")).json()[0]["question"] is None
    monkeypatch.setattr("discord_notifier.notify_foreman_chat", AsyncMock())
    monkeypatch.setattr("routes.conversations.reset_foreman_poll", Mock())
    messages = f"/api/guilds/{guild}/conversations/{second}/messages"
    assert api.post(messages, headers=headers, json={"content": "Other work"}).status_code == 200
    assert (
        api.post(
            messages, headers=headers, json={"content": "No", "task_id": "t-wrong"}
        ).status_code
        == 404
    )
    assert api.get(url, headers=headers).json()[0]["question"] == "Which branch?"
    response = api.post(messages, headers=headers, json={"content": "Use main", "task_id": task_id})
    assert response.status_code == 200, response.text
    assert api.get(url, headers=headers).json()[0]["question"] is None
    assert f"[task {task_id}] Use main" in ws_handlers.triggers.trigger_foreman.await_args.args[2]
    send("needs-input", lastMessage="Another question")
    assert api.get(url, headers=headers).json()[0]["question"] == "Another question"


@pytest.mark.parametrize(
    ("event", "state"),
    [
        ("task-update", "working"),
        ("task-update", "failed"),
        ("task-complete", "awaiting-review"),
        ("task-followup-done", "awaiting-review"),
    ],
)
def test_worker_progress_clears_question(client, worker, event, state):
    api, db_url = client
    guild, send = worker
    insert_task(
        db_url, guild, f"t-{guild}", worker_id=f"w-{guild}", state="working", user_id="gh-user-test"
    )
    url = f"/guilds/{guild}/tasks/inbox"
    headers = _auth(db_url)
    send("needs-input", lastMessage="Help?")
    task = api.get(url, headers=headers).json()[0]
    assert task["question"] == "Help?" and task["can_start_conversation"]
    send(event, state=state)
    send("task-update", state="awaiting-review")
    assert api.get(url, headers=headers).json()[0]["question"] is None


def test_worker_questions_ignore_foreign_task_and_escalate_failure_without_persisting(
    client, worker
):
    api, db_url = client
    guild, send = worker
    insert_guild(db_url, "other-inbox")
    insert_task(db_url, "other-inbox", "t-other-inbox", user_id="gh-user-test")
    insert_task(
        db_url, guild, f"t-{guild}", worker_id=f"w-{guild}", state="failed", user_id="gh-user-test"
    )
    send("needs-input", taskId="t-other-inbox", lastMessage="Wrong guild?")
    ws_handlers.triggers.trigger_foreman.assert_not_awaited()
    send("needs-input", lastMessage="Help with failure?")
    ws_handlers.triggers.trigger_foreman.assert_awaited_once()
    assert "Help with failure?" in ws_handlers.triggers.trigger_foreman.await_args.args[2]
    with _sync_session(db_url) as db:
        assert db.scalar(select(TaskEvent.id).where(TaskEvent.task_id == f"t-{guild}")) is None
    with api.websocket_connect(f"/ws/{guild}") as observer:
        send("needs-input", taskId=None, description="General help", lastText="Private")
        notice = observer.receive_json()
        assert notice["description"] == "General help" and "Private" not in str(notice)
