"""Membership, durable worker questions and task results for Inbox/Work."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
import task_lifecycle
import ws_handlers
from database import get_db
from helpers import (
    _sync_session,
    insert_conversation,
    insert_guild,
    insert_member,
    insert_task,
    insert_worker,
    make_auth_token,
)
from models import (
    Guild,
    GuildMember,
    Task,
    TaskEvent,
    TaskLog,
    TaskNotification,
    link_conversation_task,
)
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


@pytest.mark.parametrize("tool,model", [("pi", "provider/model"), ("claude", None)])
def test_work_assignment_reports_tool_and_model(client, tool, model):
    api, db_url = client
    insert_guild(db_url, "tools")
    insert_task(db_url, "tools", "t-tool", state="working")
    with _sync_session(db_url) as db:
        task = db.get(Task, "t-tool")
        task.tool = tool
        task.model = model
        db.add(task)
        db.commit()
    for path in ("/guilds/tools/tasks", "/guilds/tools/tasks/inbox"):
        response = api.get(path, headers=_auth(db_url))
        assert response.status_code == 200
        assert response.json()[0]["tool"] == tool
        assert response.json()[0]["model"] == model


def test_inbox_access_and_recent_results(client):
    api, db_url = client
    insert_guild(db_url, "inbox")
    insert_guild(db_url, "elsewhere")
    insert_task(db_url, "elsewhere", "t-foreign")
    insert_task(db_url, "inbox", "t-active", user_id="another-user")
    url = "/guilds/inbox/tasks/inbox"
    assert api.get(url).status_code == 401
    assert api.get(url, headers=_auth(db_url, "outsider")).status_code == 403
    insert_member(db_url, "inbox", "peer")
    insert_task(db_url, "inbox", "t-unread", user_id="gh-user-test")
    headers = _auth(db_url)
    assert api.post("/guilds/inbox/tasks/t-unread/finalize", headers=headers).status_code == 200
    now = datetime.now(UTC)
    with _sync_session(db_url) as db:
        pk = db.scalar(select(Guild.id).where(Guild.slug == "inbox"))
        db.get(Task, "t-unread").finished_at = now - timedelta(days=2)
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
    body = api.get(url, headers=headers).json()
    work = ["t-active", *(f"t-result-{i}" for i in range(100))]
    assert [task["id"] for task in body] == [*work, "t-unread"]
    assert [task["id"] for task in api.get(url, headers=_auth(db_url, "peer")).json()] == work
    assert all("inbox_kind" not in row and "notification_id" not in row for row in body[:-1])
    assert body[-1]["inbox_kind"] == "notification"
    read = f"/guilds/inbox/tasks/t-unread/notifications/{body[-1]['notification_id']}/read"
    assert api.post(read, headers=headers).json() == {"status": "ok"}
    assert [task["id"] for task in api.get(url, headers=headers).json()] == work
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


def test_inbox_requires_live_membership(client):
    api, db_url = client
    guild = "inbox-removed"
    owner = "removed-member"
    insert_guild(db_url, guild, owner_user_id=owner)
    insert_task(db_url, guild, "t-removed", user_id=owner)
    headers = _auth(db_url, owner)
    url = f"/guilds/{guild}/tasks"
    with _sync_session(db_url) as db:
        member = db.scalar(select(GuildMember).where(GuildMember.user_id == owner))
        member.deleted_at = datetime.now(UTC)
        db.commit()
    assert api.get(f"{url}/inbox", headers=headers).status_code == 403
    assert api.get(f"{url}/t-removed/alert", headers=headers).status_code == 403
    assert api.post(f"{url}/t-removed/notifications/1/read", headers=headers).status_code == 403
    insert_member(db_url, guild, owner)
    assert api.get(f"{url}/inbox", headers=headers).status_code == 200
    with _sync_session(db_url) as db:
        db.scalar(select(Guild).where(Guild.slug == guild)).deleted_at = datetime.now(UTC)
        db.commit()
    assert api.get(f"{url}/inbox", headers=headers).status_code == 404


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
    with _sync_session(db_url) as db:
        created_at = db.get(Task, task_id).created_at
        question_at = db.scalar(select(TaskEvent.created_at).where(TaskEvent.task_id == task_id))
    assert api.get(url, headers=headers).json() == [
        {
            "id": task_id,
            "state": "awaiting-review",
            "task_type": "standard",
            "completion_reason": None,
            "name": None,
            "description": "Test task",
            "worker_id": f"w-{guild}",
            "tool": "claude",
            "model": None,
            "issue_repo": "org/repo",
            "pr_url": "https://github.com/org/repo/pull/1",
            "conversation_id": first,
            "created_at": created_at.isoformat(),
            "finished_at": None,
            "inbox_kind": "needs-input",
            "inbox_at": question_at.isoformat(),
            "question": "Which branch?",
            "latest_output": "latest",
            "can_start_conversation": False,
        }
    ]
    peer = api.get(url, headers=_auth(db_url, "peer")).json()[0]
    assert peer["question"] is None and "inbox_kind" not in peer and "inbox_at" not in peer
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
    review = api.get(url, headers=headers).json()[0]
    assert review["question"] is None and review["inbox_kind"] == "needs-review"
    assert review["inbox_at"] == review["created_at"] and "notification_id" not in review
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


def test_blocked_and_pr_review_are_owner_only_while_actionable(client, worker):
    api, db_url = client
    guild, send = worker
    task_id = f"t-{guild}"
    insert_member(db_url, guild, "peer")
    insert_task(
        db_url, guild, task_id, worker_id=f"w-{guild}", state="blocked", user_id="gh-user-test"
    )
    insert_task(db_url, guild, "t-unowned-blocked", state="blocked")
    url = f"/guilds/{guild}/tasks/inbox"
    headers = _auth(db_url)
    peer = _auth(db_url, "peer")
    for state, pr_url, actionable in (
        ("blocked", None, True),
        ("awaiting-review", None, False),
        ("awaiting-review", "https://github.com/org/repo/pull/1", True),
        ("working", "https://github.com/org/repo/pull/1", False),
    ):
        send("task-update", state=state, prUrl=pr_url)
        for _ in range(2):
            rows = api.get(url, headers=headers).json()
            assert len(rows) == 2
            inbox = [row for row in rows if "inbox_kind" in row]
            assert [row["id"] for row in inbox] == ([task_id] if actionable else [])
            if actionable:
                assert inbox[0]["inbox_kind"] == "needs-review"
                assert inbox[0]["inbox_at"] == inbox[0]["created_at"]
                assert "notification_id" not in inbox[0]
        assert all("inbox_kind" not in row for row in api.get(url, headers=peer).json())


@pytest.mark.parametrize(
    ("outcome", "kind"),
    [("done", "notification"), ("failed", "needs-review"), ("error", "needs-review")],
)
def test_result_notification_scoped_read_and_refresh(client, worker, outcome, kind, monkeypatch):
    api, db_url = client
    guild, send = worker
    task_id = f"t-{guild}"
    insert_member(db_url, guild, "peer")
    insert_task(db_url, guild, task_id, worker_id=f"w-{guild}", user_id="gh-user-test")
    insert_task(db_url, guild, f"second-{task_id}", user_id="gh-user-test")
    insert_guild(db_url, f"other-{guild}")
    headers = _auth(db_url)
    peer = _auth(db_url, "peer")
    url = f"/guilds/{guild}/tasks"
    alert = f"{url}/{task_id}/alert"
    send("task-update", state=outcome)
    row = api.get(alert, headers=headers).json()
    notification_id = row["notification_id"]
    assert isinstance(notification_id, int) and row["inbox_kind"] == kind
    assert row["inbox_at"] == row["finished_at"]
    send("task-update", state="error")
    assert api.get(alert, headers=headers).json() == row
    rows = api.get(f"{url}/inbox", headers=peer).json()
    assert len(rows) == 2
    assert all(not {"inbox_kind", "inbox_at", "notification_id"}.intersection(r) for r in rows)

    broadcast = AsyncMock()
    monkeypatch.setattr("routes.tasks.broadcast", broadcast)
    read = f"{url}/{task_id}/notifications/{notification_id}/read"
    assert api.post(read).status_code == 401
    assert api.post(read, headers=_auth(db_url, "outsider")).status_code == 403
    assert api.post(read, headers=peer).status_code == 404
    for wrong in (
        read.replace(f"/guilds/{guild}/", f"/guilds/other-{guild}/"),
        read.replace(f"/{task_id}/", f"/second-{task_id}/"),
        read.replace(f"/{notification_id}/", f"/{notification_id + 1}/"),
    ):
        assert api.post(wrong, headers=headers).status_code == 404
    assert api.get(alert, headers=headers).json() == row
    broadcast.assert_not_awaited()
    assert api.post(read, headers=headers).json() == {"status": "ok"}
    other_device = _auth(db_url)
    send("task-update", state=outcome)
    work = api.get(alert, headers=other_device).json()
    assert work["state"] == outcome
    assert not {"inbox_kind", "inbox_at", "notification_id"}.intersection(work)
    assert api.post(read, headers=other_device).json() == {"status": "ok"}
    broadcast.assert_awaited_once_with(guild, {"type": "task-update", "taskId": task_id})


@pytest.mark.parametrize("reason", ["pr_merged", "pr_closed_unmerged"])
async def test_resolved_and_reopened_results_do_not_leave_stale_notifications(client, reason):
    api, db_url = client
    guild = f"inbox-resolved-{reason}"
    task_id = f"t-{guild}"
    insert_guild(db_url, guild)
    insert_task(db_url, guild, task_id, user_id="gh-user-test", issue_number=7, issue_state="open")
    headers = _auth(db_url)
    url = f"/guilds/{guild}/tasks"
    with _sync_session(db_url) as db:
        pk = db.get(Task, task_id).guild_id
    args = dict(guild_pk=pk, guild_id=guild, task_id=task_id)
    async with await get_db() as db:
        await task_lifecycle.finalize_task(db, **args, outcome="failed")
        failed = api.get(f"{url}/inbox", headers=headers).json()[0]
        await task_lifecycle.finalize_task(db, **args, completion_reason=reason)
    resolved = api.get(f"{url}/inbox", headers=headers).json()[0]
    assert resolved["state"] == "failed" and resolved["completion_reason"] == reason
    assert "inbox_kind" not in resolved and "notification_id" not in resolved
    with _sync_session(db_url) as db:
        task = db.get(Task, task_id)
        task.state, task.finished_at, task.completion_reason = "working", None, None
        db.commit()
    active = api.get(f"{url}/inbox", headers=headers).json()[0]
    assert "inbox_kind" not in active and "notification_id" not in active
    assert api.post(f"{url}/{task_id}/finalize", headers=headers).status_code == 200
    stale = f"{url}/{task_id}/notifications/{failed['notification_id']}/read"
    assert api.post(stale, headers=headers).status_code == 404
    done = api.get(f"{url}/inbox", headers=headers).json()[0]
    assert done["finished_at"] is not None and done["inbox_kind"] == "notification"
    assert done["notification_id"] != failed["notification_id"]
    assert datetime.fromisoformat(done["inbox_at"]) > datetime.fromisoformat(failed["inbox_at"])


def test_cancelled_and_unowned_results_do_not_create_notifications(client, worker):
    api, db_url = client
    guild, send = worker
    cancelled, unowned = f"t-{guild}", "t-unowned-notification"
    insert_task(db_url, guild, cancelled, worker_id=f"w-{guild}", user_id="gh-user-test")
    insert_task(db_url, guild, unowned, worker_id=f"w-{guild}")
    send("task-update", state="cancelled")
    send("task-update", taskId=unowned, state="done")
    rows = api.get(f"/guilds/{guild}/tasks/inbox", headers=_auth(db_url)).json()
    assert len(rows) == 1 and rows[0]["id"] == unowned and "inbox_kind" not in rows[0]
    with _sync_session(db_url) as db:
        assert (
            db.scalar(
                select(TaskNotification.id).where(
                    TaskNotification.task_id.in_([cancelled, unowned])
                )
            )
            is None
        )


def test_bulk_read_clears_only_listed_results_of_the_owner_in_this_guild(client, monkeypatch):
    api, db_url = client
    guild = "inbox-bulk"
    insert_guild(db_url, guild)
    insert_guild(db_url, "inbox-bulk-other")
    insert_member(db_url, guild, "peer")
    insert_member(db_url, "inbox-bulk-other", "gh-user-test")
    headers = _auth(db_url)
    peer = _auth(db_url, "peer")
    url = f"/guilds/{guild}/tasks"

    def finish(task_id, user="gh-user-test", slug=guild, auth=headers):
        insert_task(db_url, slug, task_id, user_id=user)
        response = api.post(f"/guilds/{slug}/tasks/{task_id}/finalize", headers=auth)
        assert response.status_code == 200

    def unread(slug=guild, auth=headers):
        rows = api.get(f"/guilds/{slug}/tasks/inbox", headers=auth).json()
        return {row["id"]: row["notification_id"] for row in rows if "notification_id" in row}

    finish("t-bulk-1")
    finish("t-bulk-2")
    finish("t-bulk-peer", user="peer", auth=peer)
    finish("t-bulk-foreign", slug="inbox-bulk-other")
    insert_task(db_url, guild, "t-bulk-review", user_id="gh-user-test", state="blocked")
    seen = unread()
    assert set(seen) == {"t-bulk-1", "t-bulk-2"}
    others = [*unread(auth=peer).values(), *unread("inbox-bulk-other").values()]
    assert len(others) == 2
    # Arrives after the client chose what to mark.
    finish("t-bulk-late")

    broadcast = AsyncMock()
    monkeypatch.setattr("routes.tasks.broadcast", broadcast)
    read = f"{url}/notifications/read"
    body = {"notification_ids": [*seen.values(), *others, 2147483647]}
    assert api.post(read, json=body).status_code == 401
    assert api.post(read, json=body, headers=_auth(db_url, "outsider")).status_code == 403
    for invalid in ([], [0], list(range(1, 502))):
        response = api.post(read, json={"notification_ids": invalid}, headers=headers)
        assert response.status_code == 422
    broadcast.assert_not_awaited()

    assert api.post(read, json=body, headers=headers).json() == {"status": "ok"}
    # A second device sees the same read state, and a retry changes nothing.
    other_device = _auth(db_url)
    assert set(unread(auth=other_device)) == {"t-bulk-late"}
    assert api.post(read, json=body, headers=other_device).status_code == 200
    assert broadcast.await_count == 2
    assert {call.args[1]["taskId"] for call in broadcast.await_args_list} == set(seen)
    assert set(unread(auth=peer)) == {"t-bulk-peer"}
    assert set(unread("inbox-bulk-other")) == {"t-bulk-foreign"}
    rows = api.get(f"{url}/inbox", headers=headers).json()
    review = next(row for row in rows if row["id"] == "t-bulk-review")
    assert review["inbox_kind"] == "needs-review"
