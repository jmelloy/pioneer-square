"""Tests for the /api/push/register endpoints and the push dispatcher.

Covers the auth gate, idempotent re-registration, ownership-scoped deletion,
the listing endpoint's token-suffix redaction, unconfigured APNs, and private
task alerts with mocked delivery.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import ANY, AsyncMock, Mock

import httpx
import pytest

sys.path.insert(0, os.path.dirname(__file__))
import push
import task_lifecycle
import ws_handlers
from auth_deps import get_guild_pk
from database import get_db
from helpers import (
    _sync_session,
    insert_guild,
    insert_member,
    insert_task,
    insert_worker,
    make_auth_token,
)
from models import Guild, GuildMember, PushToken, Task, User
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from util.tasks import spawn
from ws_types import NeedsInputMsg, TaskCompleteMsg


def _ensure_user(db_url: str, user_id: str) -> None:
    """Create a users row so PushToken's FK to users.id resolves.

    The default ``make_auth_token`` helper only seeds ``github_tokens`` and
    ``user_sessions``; production OAuth populates ``users`` as well, but the
    test helper doesn't and won't be changed in this PR.
    """
    now = datetime.now(UTC)
    with _sync_session(db_url) as session:
        session.execute(
            pg_insert(User)
            .values(
                id=user_id,
                github_id=user_id,
                github_login=user_id,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
        session.commit()


def _login(db_url: str, user_id: str = "gh-user-test", username: str = "testuser") -> str:
    """Seed a logged-in user (auth token + users row) and return the bearer."""
    token = make_auth_token(db_url, user_id=user_id, username=username)
    _ensure_user(db_url, user_id)
    return token


def _seed_token(db_url: str, token: str, user_id: str = "gh-user-test") -> None:
    _ensure_user(db_url, user_id)
    now = datetime.now(UTC)
    with _sync_session(db_url) as session:
        session.add(
            PushToken(
                token=token,
                user_id=user_id,
                platform="ios",
                created_at=now,
                last_seen_at=now,
            )
        )
        session.commit()


# ---------------------------------------------------------------------------
# POST /api/push/register
# ---------------------------------------------------------------------------


def test_register_requires_auth(client):
    test_client, _ = client
    resp = test_client.post("/api/push/register", json={"token": "abc"})
    assert resp.status_code == 401


def test_register_rejects_unknown_platform(client):
    test_client, db_url = client
    token = _login(db_url)
    resp = test_client.post(
        "/api/push/register",
        json={"token": "device-tok-1", "platform": "android"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 400


def test_register_persists_row(client):
    test_client, db_url = client
    token = _login(db_url)
    resp = test_client.post(
        "/api/push/register",
        json={"token": "device-tok-2"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text

    with _sync_session(db_url) as session:
        row = session.scalar(select(PushToken).where(PushToken.token == "device-tok-2"))
        assert row is not None
        assert row.user_id == "gh-user-test"
        assert row.platform == "ios"


def test_register_is_idempotent_and_bumps_last_seen(client):
    test_client, db_url = client
    token = _login(db_url)
    headers = {"Authorization": f"Bearer {token}"}

    resp = test_client.post("/api/push/register", json={"token": "device-tok-3"}, headers=headers)
    assert resp.status_code == 200
    with _sync_session(db_url) as session:
        first_seen = session.scalar(
            select(PushToken.last_seen_at).where(PushToken.token == "device-tok-3")
        )

    # Force enough wall-clock drift that the second timestamp differs.
    import time

    time.sleep(0.01)
    resp = test_client.post("/api/push/register", json={"token": "device-tok-3"}, headers=headers)
    assert resp.status_code == 200
    with _sync_session(db_url) as session:
        second_seen = session.scalar(
            select(PushToken.last_seen_at).where(PushToken.token == "device-tok-3")
        )
        rows = session.scalars(select(PushToken).where(PushToken.token == "device-tok-3")).all()
    assert len(rows) == 1, "re-register should not insert a duplicate row"
    assert second_seen >= first_seen


def test_register_moves_token_between_users(client):
    """Apple recycles tokens when a device is signed into a new account.
    The latest user wins so the previous owner stops receiving the device's
    notifications."""
    test_client, db_url = client
    alice = _login(db_url, user_id="alice", username="alice")
    bob = _login(db_url, user_id="bob", username="bob")

    test_client.post(
        "/api/push/register",
        json={"token": "device-tok-4"},
        headers={"Authorization": f"Bearer {alice}"},
    )
    test_client.post(
        "/api/push/register",
        json={"token": "device-tok-4"},
        headers={"Authorization": f"Bearer {bob}"},
    )

    with _sync_session(db_url) as session:
        row = session.scalar(select(PushToken).where(PushToken.token == "device-tok-4"))
        assert row is not None
        assert row.user_id == "bob"


# ---------------------------------------------------------------------------
# DELETE /api/push/register
# ---------------------------------------------------------------------------


def test_unregister_removes_own_token(client):
    test_client, db_url = client
    token = _login(db_url)
    _seed_token(db_url, "device-tok-5", user_id="gh-user-test")

    resp = test_client.request(
        "DELETE",
        "/api/push/register",
        json={"token": "device-tok-5"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    with _sync_session(db_url) as session:
        row = session.scalar(select(PushToken).where(PushToken.token == "device-tok-5"))
        assert row is None


def test_unregister_does_not_touch_other_users_tokens(client):
    test_client, db_url = client
    _login(db_url, user_id="alice2", username="alice2")
    bob_session = _login(db_url, user_id="bob2", username="bob2")
    _seed_token(db_url, "device-tok-6", user_id="alice2")

    resp = test_client.request(
        "DELETE",
        "/api/push/register",
        json={"token": "device-tok-6"},
        headers={"Authorization": f"Bearer {bob_session}"},
    )
    # 200 even when nothing matched — deletion is idempotent and we don't
    # want to leak whether a token exists.
    assert resp.status_code == 200
    with _sync_session(db_url) as session:
        row = session.scalar(select(PushToken).where(PushToken.token == "device-tok-6"))
        assert row is not None, "Bob should not be able to delete Alice's token"


# ---------------------------------------------------------------------------
# GET /api/push/tokens
# ---------------------------------------------------------------------------


def test_list_tokens_returns_only_own_devices_with_redacted_suffix(client):
    test_client, db_url = client
    session_token = _login(db_url, user_id="carol", username="carol")
    _login(db_url, user_id="dave", username="dave")
    _seed_token(db_url, "carol-device-aaaaaaaa", user_id="carol")
    _seed_token(db_url, "dave-device-bbbbbbbb", user_id="dave")

    resp = test_client.get(
        "/api/push/tokens",
        headers={"Authorization": f"Bearer {session_token}"},
    )
    assert resp.status_code == 200
    tokens = resp.json()["tokens"]
    assert len(tokens) == 1
    assert tokens[0]["token_suffix"] == "aaaaaaaa"
    # Full token must not leak.
    assert "carol-device" not in resp.text


# ---------------------------------------------------------------------------
# Dispatcher (no-APNs path)
# ---------------------------------------------------------------------------


def test_send_to_user_logs_and_returns_zero_when_apns_unconfigured(client, monkeypatch, caplog):
    test_client, db_url = client
    _login(db_url, user_id="eve", username="eve")
    _seed_token(db_url, "eve-device-cccccccc", user_id="eve")

    for var in ("APNS_KEY_P8", "APNS_KEY_ID", "APNS_TEAM_ID", "APNS_BUNDLE_ID"):
        monkeypatch.delenv(var, raising=False)

    from push import send_to_user

    with caplog.at_level("INFO", logger="push"):
        delivered = asyncio.run(send_to_user("eve", title="hi", body="there"))

    assert delivered == 0
    assert any("APNs not configured" in rec.message for rec in caplog.records)


def test_send_to_user_returns_zero_when_no_devices(client, monkeypatch):
    test_client, db_url = client
    _login(db_url, user_id="frank", username="frank")
    for var in ("APNS_KEY_P8", "APNS_KEY_ID", "APNS_TEAM_ID", "APNS_BUNDLE_ID"):
        monkeypatch.delenv(var, raising=False)

    from push import send_to_user

    delivered = asyncio.run(send_to_user("frank", title="hi", body="there"))
    assert delivered == 0


@pytest.mark.skipif(
    not os.environ.get("APNS_LIVE_TEST"),
    reason="Needs real APNs credentials; set APNS_LIVE_TEST=1 and APNS_* vars to run.",
)
def test_send_to_user_signs_jwt_with_real_credentials():  # pragma: no cover
    """Smoke test for the JWT signing path — only runs when explicitly
    enabled via APNS_LIVE_TEST=1. Not part of CI."""
    from push import _load_config, _make_jwt

    config = _load_config()
    assert config is not None
    jwt = _make_jwt(config)
    assert jwt.count(".") == 2


@pytest.fixture
async def task_alerts(client, monkeypatch, request):
    _, db_url = client
    guild_id = f"push-{request.node.name}"
    task_id = f"t-{guild_id}"
    worker_id = f"w-{guild_id}"
    insert_guild(db_url, guild_id, owner_user_id="push-peer")
    insert_member(db_url, guild_id, "push-initiator")
    insert_worker(db_url, guild_id, worker_id)
    insert_task(
        db_url, guild_id, task_id, worker_id=worker_id, user_id="push-initiator", state="working"
    )
    pending = []

    def track(coro, *, name):
        if name.startswith("push."):
            pending.append(spawn(coro, name=name))
        else:
            coro.close()  # Skip unrelated Discord and GitHub jobs.

    for module in (ws_handlers, task_lifecycle):
        monkeypatch.setattr(module, "spawn", track)
        monkeypatch.setattr(module, "broadcast_msg", AsyncMock())
    monkeypatch.setattr(ws_handlers.triggers, "trigger_foreman", AsyncMock())
    monkeypatch.setattr(ws_handlers, "reset_foreman_poll", Mock())
    async with await get_db() as db:
        ctx = ws_handlers.WSContext(
            websocket=Mock(),
            db=db,
            guild_id=guild_id,
            guild_pk=await get_guild_pk(db, guild_id),
            registered_worker_ids={worker_id},
        )
        yield (
            ctx,
            NeedsInputMsg(taskId=task_id, workerId=worker_id, lastMessage="Private question"),
            pending,
        )


async def test_task_alerts_only_notify_initiator_on_new_question_and_final_result(
    client, task_alerts, monkeypatch
):
    ctx, msg, pending = task_alerts
    for user in ("push-peer", "push-initiator"):
        _seed_token(client[1], f"device-{user}", user)
    monkeypatch.setattr(push, "_load_config", lambda: push._APNsConfig("", "", "", "test", True))
    monkeypatch.setattr(push, "_make_jwt", lambda config: "test")
    post = AsyncMock(return_value=httpx.Response(200))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)

    await ctx.db.exec(
        update(Task)
        .where(Task.id == msg.taskId)
        .values(
            name="Show task summaries in notifications",
            issue_repo="jmelloy/pioneer-square",
            issue_number=1793,
        )
    )
    await ctx.db.commit()
    await ws_handlers.handle_needs_input(ctx, msg)
    await ws_handlers.handle_needs_input(ctx, msg)
    assert len(pending) == 1
    msg.lastMessage = "Another private question"
    await ws_handlers.handle_needs_input(ctx, msg)
    await asyncio.gather(*pending)
    fixture = Path(__file__).resolve().parents[2] / "ios/Fixtures/task-alert.apns"
    expected = json.loads(fixture.read_text()) | {"guild_id": ctx.guild_id, "task_id": msg.taskId}
    assert post.await_count == 2
    for call in post.await_args_list:
        assert call.args[0].endswith("/device/device-push-initiator")
        assert json.loads(call.kwargs["content"]) == expected

    await ws_handlers.handle_task_complete(
        ctx, TaskCompleteMsg(taskId=msg.taskId, lastText="Secret log")
    )
    assert len(pending) == 2
    for status in ("finalized", "already_terminal"):
        result = await task_lifecycle.finalize_task(
            ctx.db, guild_pk=ctx.guild_pk, guild_id=ctx.guild_id, task_id=msg.taskId
        )
        assert result.status == status
    await ws_handlers.handle_needs_input(ctx, msg)
    await asyncio.gather(*pending)
    assert post.await_count == 3
    assert post.await_args.args[0].endswith("/device/device-push-initiator")
    expected["kind"] = "task-result"
    expected["aps"]["alert"]["title"] = "Task completed"
    assert json.loads(post.await_args.kwargs["content"]) == expected


async def test_task_alerts_check_guild_owner_and_live_membership(client, task_alerts, monkeypatch):
    ctx, msg, pending = task_alerts
    send = AsyncMock()
    monkeypatch.setattr(push, "send_to_user", send)
    insert_guild(client[1], "push-other", owner_user_id="push-initiator")
    await push.send_task_alert("push-other", msg.taskId, "push-initiator", "needs-input")
    await push.send_task_alert(ctx.guild_id, msg.taskId, "push-peer", "needs-input")
    await ctx.db.exec(
        update(GuildMember)
        .where(GuildMember.guild_id == ctx.guild_pk, GuildMember.user_id == "push-initiator")
        .values(deleted_at=datetime.now(UTC))
    )
    await ctx.db.commit()
    await ws_handlers.handle_needs_input(ctx, msg)
    insert_task(client[1], ctx.guild_id, "t-push-ownerless")
    for task_id in (msg.taskId, "t-push-ownerless"):
        await task_lifecycle.finalize_task(
            ctx.db, guild_pk=ctx.guild_pk, guild_id=ctx.guild_id, task_id=task_id
        )
    await asyncio.gather(*pending)
    send.assert_not_awaited()


@pytest.mark.parametrize("failure", [RuntimeError("APNs down"), ValueError("Invalid APNs key")])
async def test_task_alert_failures_do_not_block_foreman_or_finalization(
    task_alerts, monkeypatch, failure
):
    ctx, msg, pending = task_alerts
    monkeypatch.setattr(push, "send_to_user", AsyncMock(side_effect=failure))
    await ws_handlers.handle_needs_input(ctx, msg)
    ws_handlers.triggers.trigger_foreman.assert_awaited_once()
    ws_handlers.broadcast_msg.assert_awaited_once()
    result = await task_lifecycle.finalize_task(
        ctx.db, guild_pk=ctx.guild_pk, guild_id=ctx.guild_id, task_id=msg.taskId, outcome="failed"
    )
    assert result.finalized
    assert task_lifecycle.broadcast_msg.await_count == 2
    errors = await asyncio.gather(*pending, return_exceptions=True)
    assert errors == [failure, failure]


async def test_question_alert_rejects_cross_guild_and_wrong_worker_events(
    client, task_alerts, monkeypatch
):
    ctx, msg, pending = task_alerts
    send = AsyncMock()
    monkeypatch.setattr(push, "send_to_user", send)
    other_guild = f"{ctx.guild_id}-other"
    insert_guild(client[1], other_guild, owner_user_id="push-initiator")
    async with await get_db() as db:
        wrong_guild = replace(
            ctx, db=db, guild_pk=await get_guild_pk(db, other_guild), guild_id=other_guild
        )
        await ws_handlers.handle_needs_input(wrong_guild, msg)
        result = await task_lifecycle.finalize_task(
            db, guild_pk=wrong_guild.guild_pk, guild_id=other_guild, task_id=msg.taskId
        )
        assert result.status == "not_found"
    wrong_worker = msg.model_copy(update={"workerId": "w-unregistered"})
    await ws_handlers.handle_needs_input(ctx, wrong_worker)
    ctx.registered_worker_ids.add("w-unregistered")
    await ws_handlers.handle_needs_input(ctx, wrong_worker)
    assert not pending
    send.assert_not_awaited()
    ws_handlers.triggers.trigger_foreman.assert_not_awaited()
    ws_handlers.broadcast_msg.assert_not_awaited()


async def test_ownerless_question_and_result_do_not_schedule_alerts(task_alerts, monkeypatch):
    ctx, msg, pending = task_alerts
    await ctx.db.exec(update(Task).where(Task.id == msg.taskId).values(user_id=None))
    await ctx.db.commit()
    await ws_handlers.handle_needs_input(ctx, msg)
    result = await task_lifecycle.finalize_task(
        ctx.db, guild_pk=ctx.guild_pk, guild_id=ctx.guild_id, task_id=msg.taskId
    )
    assert result.finalized
    assert not pending
    ws_handlers.triggers.trigger_foreman.assert_awaited_once()


@pytest.mark.parametrize("revocation", ["membership", "guild", "owner"])
async def test_alert_rechecks_access_after_event_commits(task_alerts, monkeypatch, revocation):
    ctx, msg, pending = task_alerts
    send = AsyncMock()
    monkeypatch.setattr(push, "send_to_user", send)
    # Hold delivery until both events commit, as if the background task was delayed.
    queued = []
    monkeypatch.setattr(ws_handlers, "spawn", lambda coro, **kwargs: queued.append(coro))
    monkeypatch.setattr(task_lifecycle, "spawn", lambda coro, **kwargs: queued.append(coro))
    await ws_handlers.handle_needs_input(ctx, msg)
    await task_lifecycle.finalize_task(
        ctx.db, guild_pk=ctx.guild_pk, guild_id=ctx.guild_id, task_id=msg.taskId
    )
    assert len(queued) == 2
    if revocation == "membership":
        await ctx.db.exec(
            update(GuildMember)
            .where(GuildMember.guild_id == ctx.guild_pk, GuildMember.user_id == "push-initiator")
            .values(deleted_at=datetime.now(UTC))
        )
    elif revocation == "guild":
        await ctx.db.exec(
            update(Guild).where(Guild.id == ctx.guild_pk).values(deleted_at=datetime.now(UTC))
        )
    else:
        await ctx.db.exec(update(Task).where(Task.id == msg.taskId).values(user_id=None))
    await ctx.db.commit()
    await asyncio.gather(*queued)
    send.assert_not_awaited()


async def test_concurrent_question_and_terminal_retries_dispatch_once(task_alerts, monkeypatch):
    ctx, msg, pending = task_alerts
    send = AsyncMock()
    monkeypatch.setattr(push, "send_to_user", send)
    async with await get_db() as other_db:
        other = replace(ctx, db=other_db)
        await asyncio.gather(
            ws_handlers.handle_needs_input(ctx, msg),
            ws_handlers.handle_needs_input(other, msg),
        )
        assert len(pending) == 1
        results = await asyncio.gather(
            *(
                task_lifecycle.finalize_task(
                    db, guild_pk=ctx.guild_pk, guild_id=ctx.guild_id, task_id=msg.taskId
                )
                for db in (ctx.db, other_db)
            )
        )
    assert sorted(result.status for result in results) == ["already_terminal", "finalized"]
    await asyncio.gather(*pending)
    assert send.await_count == 2
    assert [call.kwargs["data"]["kind"] for call in send.await_args_list] == [
        "needs-input",
        "task-result",
    ]


@pytest.mark.parametrize("outcome", sorted(task_lifecycle.TERMINAL_STATES))
async def test_each_terminal_transition_dispatches_one_result(task_alerts, monkeypatch, outcome):
    ctx, msg, pending = task_alerts
    send = AsyncMock()
    monkeypatch.setattr(push, "send_to_user", send)
    for status in ("finalized", "already_terminal"):
        result = await task_lifecycle.finalize_task(
            ctx.db,
            guild_pk=ctx.guild_pk,
            guild_id=ctx.guild_id,
            task_id=msg.taskId,
            outcome=outcome,
        )
        assert result.status == status
    await asyncio.gather(*pending)
    send.assert_awaited_once_with(
        "push-initiator",
        title={"done": "Task completed", "cancelled": "Task cancelled"}.get(outcome, "Task failed"),
        subtitle=None,
        body=ANY,
        data={"version": 1, "kind": "task-result", "guild_id": ctx.guild_id, "task_id": msg.taskId},
        only=ANY,
    )


@pytest.mark.parametrize(
    ("fields", "summary", "context"),
    [
        ({"name": " Fix  login "}, "Fix login", None),
        ({"issue_title": "Login loops"}, "Login loops", None),
        ({"description": "## Goal\n\nStop the loop.\nSecret detail"}, "Stop the loop.", None),
        ({"description": "x" * 200}, "x" * 119 + "…", None),
        ({"name": "## Goal", "issue_title": "Login loops"}, "Login loops", None),
        ({"issue_title": "#12 crashes on login"}, "#12 crashes on login", None),
        ({"description": " \n"}, "Open the task for details.", None),
        (
            {"issue_repo": "o/repo", "issue_number": 1, "pr_repo": "o/repo", "pr_number": 2},
            "Do it",
            "repo · PR #2",
        ),
    ],
)
def test_task_alert_summary_and_context(fields, summary, context):
    task = Task(**{"id": "t-1", "guild_id": 1, "description": "Do it"} | fields)
    assert push._task_summary(task) == summary
    assert push._task_context(task) == context


@pytest.mark.parametrize(
    ("issue_title", "summary"),
    [("Show task summaries", "Show task summaries"), (None, "Improve the notifications")],
)
def test_task_alert_summary_ignores_name_copied_from_description(issue_title, summary):
    description = "## Goal\nImprove the notifications\n\n## Acceptance criteria\n- Show status"
    task = Task(
        id="t-1",
        guild_id=1,
        description=description,
        name=description[:60],
        issue_title=issue_title,
    )
    assert push._task_summary(task) == summary


@pytest.mark.parametrize(
    ("state", "reason", "title"),
    [
        ("done", "pr_merged", "PR merged"),
        ("done", "pr_closed_unmerged", "PR closed without merge"),
        ("working", None, "Task finished"),
    ],
)
async def test_task_result_alert_reports_current_status(
    task_alerts, monkeypatch, state, reason, title
):
    ctx, msg, _ = task_alerts
    send = AsyncMock()
    monkeypatch.setattr(push, "send_to_user", send)
    await ctx.db.exec(
        update(Task).where(Task.id == msg.taskId).values(state=state, completion_reason=reason)
    )
    await ctx.db.commit()
    await push.send_task_alert(ctx.guild_id, msg.taskId, "push-initiator", "task-result")
    assert send.await_args.kwargs["title"] == title


def test_deployment_dependencies_support_apns_http2():
    import tomllib

    root = Path(__file__).resolve().parents[2]
    project = tomllib.loads((root / "cli/pyproject.toml").read_text())
    assert "httpx[http2]>=0.27" in project["project"]["dependencies"]
    assert "httpx[http2]" in (root / "backend/requirements.txt").read_text().splitlines()
    # Docker installs these unified CLI dependencies before installing the source with --no-deps.
    assert 'project["project"]["dependencies"]' in (root / "Dockerfile").read_text()
    with httpx.Client(http2=True):
        pass


def _choices(db_url: str, token: str) -> tuple[bool, bool]:
    with _sync_session(db_url) as session:
        row = session.scalar(select(PushToken).where(PushToken.token == token))
        return row.notify_questions, row.notify_results


def test_register_saves_alert_choices_without_carrying_them_between_accounts(client):
    test_client, db_url = client
    headers = {
        user: {"Authorization": f"Bearer {_login(db_url, user_id=user, username=user)}"}
        for user in ("gina", "hank")
    }

    def register(user: str, **choices: bool) -> None:
        response = test_client.post(
            "/api/push/register", json={"token": "shared", **choices}, headers=headers[user]
        )
        assert response.status_code == 200, response.text

    register("gina", questions=False, results=True)
    assert _choices(db_url, "shared") == (False, True)
    register("gina", questions=True, results=False)
    assert _choices(db_url, "shared") == (True, False)
    # A new account on the device starts from the defaults.
    register("hank")
    assert _choices(db_url, "shared") == (True, True)


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("needs-input", {"both", "questions"}), ("task-result", {"both", "results"})],
)
async def test_alert_choices_apply_per_device_at_delivery(
    client, task_alerts, monkeypatch, kind, expected
):
    test_client, db_url = client
    ctx, msg, _ = task_alerts
    session = _login(db_url, user_id="push-initiator", username="push-initiator")
    # Earlier tests share this account and may have left devices behind.
    await ctx.db.exec(delete(PushToken).where(PushToken.user_id == "push-initiator"))
    await ctx.db.commit()
    for device, questions, results in (
        ("both", True, True),
        ("questions", True, False),
        ("results", False, True),
        ("neither", False, False),
    ):
        response = test_client.post(
            "/api/push/register",
            json={"token": device, "questions": questions, "results": results},
            headers={"Authorization": f"Bearer {session}"},
        )
        assert response.status_code == 200
    monkeypatch.setattr(push, "_load_config", lambda: push._APNsConfig("", "", "", "test", True))
    monkeypatch.setattr(push, "_make_jwt", lambda config: "test")
    post = AsyncMock(return_value=httpx.Response(200))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)

    await push.send_task_alert(ctx.guild_id, msg.taskId, "push-initiator", kind)

    assert {call.args[0].rsplit("/", 1)[-1] for call in post.await_args_list} == expected
