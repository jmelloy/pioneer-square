"""Tests for the GitHub webhook receiver and webhook-secret endpoints."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from helpers import (
    _sync_session,
    insert_conversation,
    insert_guild,
    insert_task,
    insert_worker,
    make_auth_token,
)
from models import GithubEvent, GithubIssue, GithubPullRequest, Guild, Message, Task
from sqlalchemy import func, select, update
from sqlmodel import col  # noqa: E402


def _set_webhook_secret(db_url: str, guild_id: str, secret: str) -> None:

    with _sync_session(db_url) as session:
        session.execute(
            update(Guild).where(col(Guild.slug) == guild_id).values(webhook_secret=secret)
        )
        session.commit()


def _insert_task_with_worker(
    db_url: str,
    *,
    task_id: str,
    guild_id: str,
    pr_url: str | None = None,
    pr_number: int | None = None,
    pr_repo: str | None = None,
    issue_repo: str | None = None,
    issue_number: int | None = None,
    conversation_id: int | None = None,
) -> None:
    """Insert a conversation-owned task with a placeholder worker for webhook tests."""
    worker_id = f"w-{task_id}"
    insert_worker(db_url, guild_id, worker_id, state="online")
    insert_task(
        db_url,
        guild_id,
        task_id,
        worker_id=worker_id,
        description="test task",
        state="awaiting-review",
        pr_url=pr_url,
        pr_number=pr_number,
        pr_repo=pr_repo,
        issue_repo=issue_repo,
        issue_number=issue_number,
        conversation_id=(
            conversation_id
            if conversation_id is not None
            else insert_conversation(db_url, guild_id)
        ),
    )


def _signed_headers(secret: str, body: bytes, *, event: str, delivery: str) -> dict[str, str]:
    sig = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return {
        "X-GitHub-Event": event,
        "X-GitHub-Delivery": delivery,
        "X-Hub-Signature-256": f"sha256={sig}",
        "Content-Type": "application/json",
    }


def _pr_payload(*, action: str, repo: str, number: int) -> dict:
    return {
        "action": action,
        "repository": {"full_name": repo},
        "pull_request": {
            "number": number,
            "html_url": f"https://github.com/{repo}/pull/{number}",
        },
        "sender": {"login": "octocat"},
    }


# ---------------------------------------------------------------------------
# Webhook receiver
# ---------------------------------------------------------------------------


def test_webhook_rejects_unknown_guild(client):
    test_client, _ = client
    body = json.dumps({}).encode()
    resp = test_client.post(
        "/webhooks/github/nosuch",
        content=body,
        headers={
            "X-GitHub-Event": "ping",
            "X-GitHub-Delivery": "abc",
            "X-Hub-Signature-256": "sha256=00",
            "Content-Type": "application/json",
        },
    )
    assert resp.status_code == 404


def test_webhook_rejects_guild_without_secret(client):
    test_client, db_url = client
    insert_guild(db_url, "g1")
    body = json.dumps({}).encode()
    resp = test_client.post(
        "/webhooks/github/g1",
        content=body,
        headers={
            "X-GitHub-Event": "ping",
            "X-GitHub-Delivery": "abc",
            "X-Hub-Signature-256": "sha256=00",
            "Content-Type": "application/json",
        },
    )
    # Webhook secret never generated for this guild
    assert resp.status_code == 404


def test_webhook_rejects_bad_signature(client):
    test_client, db_url = client
    insert_guild(db_url, "g2")
    _set_webhook_secret(db_url, "g2", "topsecret")
    body = json.dumps({"action": "opened"}).encode()
    resp = test_client.post(
        "/webhooks/github/g2",
        content=body,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "d-1",
            "X-Hub-Signature-256": "sha256=" + "0" * 64,
            "Content-Type": "application/json",
        },
    )
    assert resp.status_code == 401


def test_webhook_rejects_missing_signature(client):
    test_client, db_url = client
    insert_guild(db_url, "g3")
    _set_webhook_secret(db_url, "g3", "topsecret")
    body = json.dumps({"action": "opened"}).encode()
    resp = test_client.post(
        "/webhooks/github/g3",
        content=body,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "d-1",
            "Content-Type": "application/json",
        },
    )
    assert resp.status_code == 401


def test_webhook_accepts_ping(client):
    test_client, db_url = client
    insert_guild(db_url, "g4")
    secret = "topsecret"
    _set_webhook_secret(db_url, "g4", secret)
    body = json.dumps({"zen": "Mind your words"}).encode()
    headers = _signed_headers(secret, body, event="ping", delivery="d-ping")
    resp = test_client.post("/webhooks/github/g4", content=body, headers=headers)
    assert resp.status_code == 204
    # Ping deliveries are not persisted

    with _sync_session(db_url) as session:
        guild_pk = session.scalar(
            select(col(Guild.id)).where(col(Guild.slug) == "g4", col(Guild.deleted_at).is_(None))
        )
        count = session.scalar(
            select(func.count())
            .select_from(GithubEvent)
            .where(col(GithubEvent.guild_id) == guild_pk)
        )
    assert count == 0


@pytest.mark.parametrize(
    "case,sender",
    enumerate(
        [
            {"login": "octocat", "avatar_url": "https://avatars.githubusercontent.com/u/1?v=4"},
            {"login": "octocat"},
            None,
            "not-an-object",
        ]
    ),
)
def test_webhook_persists_event_and_links_task(client, case, sender):
    test_client, db_url = client
    guild_id = f"g5-{case}"
    task_id = f"t-1-{case}"
    delivery_id = f"d-evt-1-{case}"
    insert_guild(db_url, guild_id)
    _set_webhook_secret(db_url, guild_id, "s5")
    _insert_task_with_worker(
        db_url,
        task_id=task_id,
        guild_id=guild_id,
        pr_url="https://github.com/owner/repo/pull/42",
        pr_number=42,
        pr_repo="owner/repo",
    )
    payload = _pr_payload(action="opened", repo="owner/repo", number=42)
    payload["sender"] = sender
    body = json.dumps(payload).encode()
    headers = _signed_headers("s5", body, event="pull_request", delivery=delivery_id)
    resp = test_client.post(f"/webhooks/github/{guild_id}", content=body, headers=headers)
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        row = session.execute(
            select(GithubEvent).where(col(GithubEvent.delivery_id) == delivery_id)
        ).scalar_one_or_none()
    assert row is not None
    assert row.task_id == task_id
    assert row.delivery_id == delivery_id
    assert row.event_type == "pull_request"
    assert row.action == "opened"
    assert row.repo == "owner/repo"
    assert row.pr_number == 42
    assert row.pr_url == "https://github.com/owner/repo/pull/42"
    assert row.sender_login == (sender.get("login") if isinstance(sender, dict) else None)
    assert row.sender_avatar_url == (sender.get("avatar_url") if isinstance(sender, dict) else None)


def test_webhook_stamps_conversation_id_on_event_and_pr_cache(client):
    """A pull_request webhook matched to a task should stamp conversation_id
    on both the GithubEvent row (#1280) and the github_pull_requests cache
    row (#1277)."""
    test_client, db_url = client
    insert_guild(db_url, "g5c")
    conversation_id = insert_conversation(db_url, "g5c")
    _set_webhook_secret(db_url, "g5c", "s5c")
    _insert_task_with_worker(
        db_url,
        task_id="t-1c",
        guild_id="g5c",
        pr_url="https://github.com/owner/repo/pull/43",
        pr_number=43,
        pr_repo="owner/repo",
        conversation_id=conversation_id,
    )
    payload = _pr_payload(action="opened", repo="owner/repo", number=43)
    body = json.dumps(payload).encode()
    headers = _signed_headers("s5c", body, event="pull_request", delivery="d-evt-1c")
    resp = test_client.post("/webhooks/github/g5c", content=body, headers=headers)
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        event_row = session.execute(
            select(GithubEvent).where(col(GithubEvent.delivery_id) == "d-evt-1c")
        ).scalar_one_or_none()
        pr_row = session.execute(
            select(GithubPullRequest).where(
                col(GithubPullRequest.repo) == "owner/repo",
                col(GithubPullRequest.number) == 43,
            )
        ).scalar_one_or_none()
    assert event_row is not None
    assert event_row.conversation_id == conversation_id
    assert pr_row is not None
    assert pr_row.conversation_id == conversation_id


def test_webhook_stamps_conversation_id_on_issue_cache(client):
    """An issues webhook matched to a task (by issue_repo/issue_number) should
    stamp conversation_id on the github_issues cache row (#1277)."""
    test_client, db_url = client
    insert_guild(db_url, "g5d")
    conversation_id = insert_conversation(db_url, "g5d")
    _set_webhook_secret(db_url, "g5d", "s5d")
    _insert_task_with_worker(
        db_url,
        task_id="t-1d",
        guild_id="g5d",
        issue_repo="owner/repo",
        issue_number=91,
        conversation_id=conversation_id,
    )
    payload = _issues_payload(action="opened", repo="owner/repo", number=91)
    body = json.dumps(payload).encode()
    headers = _signed_headers("s5d", body, event="issues", delivery="d-evt-1d")
    resp = test_client.post("/webhooks/github/g5d", content=body, headers=headers)
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        issue_row = session.execute(
            select(GithubIssue).where(
                col(GithubIssue.repo) == "owner/repo", col(GithubIssue.number) == 91
            )
        ).scalar_one_or_none()
    assert issue_row is not None
    assert issue_row.conversation_id == conversation_id


def test_deleted_issue_webhook_removes_cached_issue_from_tree(client):
    test_client, db_url = client
    insert_guild(db_url, "g-deleted")
    _set_webhook_secret(db_url, "g-deleted", "deleted-secret")

    for number, action in [(1906, "opened"), (1907, "opened"), (1906, "deleted")]:
        body = json.dumps(
            _issues_payload(action=action, repo="deleted/issues", number=number)
        ).encode()
        response = test_client.post(
            "/webhooks/github/g-deleted",
            content=body,
            headers=_signed_headers(
                "deleted-secret", body, event="issues", delivery=f"deleted-{number}-{action}"
            ),
        )
        assert response.status_code == 202

    with _sync_session(db_url) as session:
        numbers = (
            session.execute(select(GithubIssue.number).where(GithubIssue.repo == "deleted/issues"))
            .scalars()
            .all()
        )
    assert numbers == [1907]


def test_webhook_does_not_overwrite_existing_pr_cache_conversation_id(client):
    """A later webhook delivery for the same PR with no resolvable task/
    conversation must not clobber a conversation_id set by an earlier one."""
    test_client, db_url = client
    insert_guild(db_url, "g5e")
    conversation_id = insert_conversation(db_url, "g5e")
    _set_webhook_secret(db_url, "g5e", "s5e")
    _insert_task_with_worker(
        db_url,
        task_id="t-1e",
        guild_id="g5e",
        pr_url="https://github.com/owner/repo/pull/44",
        pr_number=44,
        pr_repo="owner/repo",
        conversation_id=conversation_id,
    )
    payload = _pr_payload(action="opened", repo="owner/repo", number=44)
    body = json.dumps(payload).encode()
    headers = _signed_headers("s5e", body, event="pull_request", delivery="d-evt-1e")
    resp = test_client.post("/webhooks/github/g5e", content=body, headers=headers)
    assert resp.status_code == 202

    # Delete the task so a redelivery-style second event for the same PR
    # number can no longer resolve a task/conversation.
    with _sync_session(db_url) as session:
        session.execute(update(Task).where(col(Task.id) == "t-1e").values(pr_number=None))
        session.commit()

    payload2 = _pr_payload(action="synchronize", repo="owner/repo", number=44)
    body2 = json.dumps(payload2).encode()
    headers2 = _signed_headers("s5e", body2, event="pull_request", delivery="d-evt-1e-2")
    resp2 = test_client.post("/webhooks/github/g5e", content=body2, headers=headers2)
    assert resp2.status_code == 202

    with _sync_session(db_url) as session:
        pr_row = session.execute(
            select(GithubPullRequest).where(
                col(GithubPullRequest.repo) == "owner/repo",
                col(GithubPullRequest.number) == 44,
            )
        ).scalar_one_or_none()
    assert pr_row is not None
    assert pr_row.conversation_id == conversation_id


def test_webhook_event_without_matching_task(client):
    test_client, db_url = client
    insert_guild(db_url, "g6")
    _set_webhook_secret(db_url, "g6", "s6")
    payload = _pr_payload(action="opened", repo="owner/repo", number=7)
    body = json.dumps(payload).encode()
    headers = _signed_headers("s6", body, event="pull_request", delivery="d-evt-2")
    resp = test_client.post("/webhooks/github/g6", content=body, headers=headers)
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        row = session.execute(
            select(GithubEvent).where(col(GithubEvent.delivery_id) == "d-evt-2")
        ).scalar_one_or_none()
    assert row is not None
    assert row.task_id is None
    assert row.pr_number == 7


def test_webhook_dedupes_redelivery(client):
    test_client, db_url = client
    insert_guild(db_url, "g7")
    _set_webhook_secret(db_url, "g7", "s7")
    payload = _pr_payload(action="opened", repo="owner/repo", number=1)
    body = json.dumps(payload).encode()
    headers = _signed_headers("s7", body, event="pull_request", delivery="dup-1")
    r1 = test_client.post("/webhooks/github/g7", content=body, headers=headers)
    r2 = test_client.post("/webhooks/github/g7", content=body, headers=headers)
    assert r1.status_code == 202
    assert r2.status_code == 202

    with _sync_session(db_url) as session:
        n = session.scalar(
            select(func.count())
            .select_from(GithubEvent)
            .where(col(GithubEvent.delivery_id) == "dup-1")
        )
    assert n == 1


def test_webhook_claims_concurrent_delivery_before_task_lookup(client, monkeypatch):
    import routes.webhooks as webhooks

    test_client, db_url = client
    insert_guild(db_url, "g-claim-concurrent")
    _set_webhook_secret(db_url, "g-claim-concurrent", "claim-secret")
    body = json.dumps(_pr_payload(action="opened", repo="owner/repo", number=101)).encode()
    headers = _signed_headers(
        "claim-secret", body, event="pull_request", delivery="claim-concurrent"
    )
    find_task = webhooks._find_task

    async def check_claim(db, guild_pk, *args, **kwargs):
        claimed = (
            await db.exec(
                select(GithubEvent.id).where(
                    GithubEvent.guild_id == guild_pk,
                    GithubEvent.delivery_id == "claim-concurrent",
                )
            )
        ).first()
        assert claimed is not None
        await asyncio.sleep(0.05)
        return await find_task(db, guild_pk, *args, **kwargs)

    lookup = AsyncMock(side_effect=check_claim)
    monkeypatch.setattr(webhooks, "_find_task", lookup)
    with ThreadPoolExecutor(max_workers=2) as executor:
        requests = [
            executor.submit(
                test_client.post,
                "/webhooks/github/g-claim-concurrent",
                content=body,
                headers=headers,
            )
            for _ in range(2)
        ]
        assert [request.result().status_code for request in requests] == [202, 202]

    assert lookup.await_count == 1
    with _sync_session(db_url) as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(GithubEvent)
                .where(GithubEvent.delivery_id == "claim-concurrent")
            )
            == 1
        )


def test_webhook_failed_claim_can_be_retried(client, monkeypatch):
    import routes.webhooks as webhooks

    test_client, db_url = client
    insert_guild(db_url, "g-claim-retry")
    _set_webhook_secret(db_url, "g-claim-retry", "retry-secret")
    body = json.dumps(_pr_payload(action="opened", repo="owner/repo", number=102)).encode()
    headers = _signed_headers("retry-secret", body, event="pull_request", delivery="claim-retry")
    with monkeypatch.context() as patch:
        patch.setattr(webhooks, "_find_task", AsyncMock(side_effect=RuntimeError("lookup failed")))
        with pytest.raises(RuntimeError, match="lookup failed"):
            test_client.post("/webhooks/github/g-claim-retry", content=body, headers=headers)

    with _sync_session(db_url) as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(GithubEvent)
                .where(GithubEvent.delivery_id == "claim-retry")
            )
            == 0
        )
    response = test_client.post("/webhooks/github/g-claim-retry", content=body, headers=headers)
    assert response.status_code == 202
    with _sync_session(db_url) as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(GithubEvent)
                .where(GithubEvent.delivery_id == "claim-retry")
            )
            == 1
        )


def test_webhook_check_run_extracts_pr_from_pull_requests_array(client):
    test_client, db_url = client
    insert_guild(db_url, "g8")
    _set_webhook_secret(db_url, "g8", "s8")
    _insert_task_with_worker(
        db_url,
        task_id="t-2",
        guild_id="g8",
        pr_url="https://github.com/o/r/pull/9",
        pr_number=9,
        pr_repo="o/r",
    )
    payload = {
        "action": "completed",
        "repository": {"full_name": "o/r"},
        "check_run": {
            "name": "rspec",
            "conclusion": "failure",
            "pull_requests": [{"number": 9, "html_url": "https://github.com/o/r/pull/9"}],
        },
        "sender": {"login": "ci-bot[bot]"},
    }
    body = json.dumps(payload).encode()
    headers = _signed_headers("s8", body, event="check_run", delivery="cr-1")
    resp = test_client.post("/webhooks/github/g8", content=body, headers=headers)
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        row = session.execute(
            select(GithubEvent).where(col(GithubEvent.delivery_id) == "cr-1")
        ).scalar_one_or_none()
    assert row is not None
    assert row.task_id == "t-2"
    assert row.event_type == "check_run"
    assert row.action == "completed"
    assert row.pr_number == 9


def test_webhook_rejects_invalid_json(client):
    test_client, db_url = client
    insert_guild(db_url, "g9")
    _set_webhook_secret(db_url, "g9", "s9")
    body = b"not-json"
    headers = _signed_headers("s9", body, event="pull_request", delivery="bad-1")
    resp = test_client.post("/webhooks/github/g9", content=body, headers=headers)
    assert resp.status_code == 400


def test_webhook_missing_github_headers(client):
    test_client, db_url = client
    insert_guild(db_url, "g10")
    _set_webhook_secret(db_url, "g10", "s10")
    body = json.dumps({}).encode()
    resp = test_client.post(
        "/webhooks/github/g10",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 400


def test_webhook_emits_activity_into_existing_task_conversation(client):
    test_client, db_url = client
    insert_guild(db_url, "gchat1")
    _set_webhook_secret(db_url, "gchat1", "schat1")
    _insert_task_with_worker(
        db_url,
        task_id="t-chat1",
        guild_id="gchat1",
        pr_url="https://github.com/owner/repo/pull/10",
        pr_number=10,
        pr_repo="owner/repo",
    )
    payload = _pr_payload(action="opened", repo="owner/repo", number=10)
    body = json.dumps(payload).encode()
    headers = _signed_headers("schat1", body, event="pull_request", delivery="d-chat-1")
    resp = test_client.post("/webhooks/github/gchat1", content=body, headers=headers)
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        guild_pk = session.scalar(
            select(col(Guild.id)).where(
                col(Guild.slug) == "gchat1", col(Guild.deleted_at).is_(None)
            )
        )
        row = session.execute(
            select(Message).where(col(Message.guild_id) == guild_pk)
        ).scalar_one_or_none()
    assert row is not None
    assert row.from_agent == "github"
    assert row.to_agent == "user"
    assert "opened" in row.content
    assert "https://github.com/owner/repo/pull/10" in row.content
    assert row.task_id == "t-chat1"
    assert row.conversation_id is not None
    assert row.message_type == "activity"


@pytest.mark.parametrize(
    ("event_type", "action"),
    [
        ("pull_request", "opened"),
        ("pull_request", "closed"),
        ("pull_request", "synchronize"),
        ("pull_request_review", "submitted"),
        ("check_run", "completed"),
        ("check_suite", "completed"),
    ],
)
def test_unowned_webhook_does_not_notify_discord(client, monkeypatch, event_type, action):
    test_client, db_url = client
    insert_guild(db_url, "gnofb")
    _set_webhook_secret(db_url, "gnofb", "secret")
    notify_event = AsyncMock()
    notify_ci_check = AsyncMock()
    mirror = AsyncMock()
    monkeypatch.setattr("discord_notifier.notify_event", notify_event)
    monkeypatch.setattr("discord_notifier.notify_ci_check", notify_ci_check)
    monkeypatch.setattr("discord_notifier.notify_conversation_activity", mirror)
    payload = _pr_payload(action=action, repo="owner/repo", number=10)
    if event_type == "pull_request_review":
        payload["review"] = {"state": "approved", "user": {"login": "reviewer"}}
    elif event_type in {"check_run", "check_suite"}:
        payload[event_type] = {
            "status": "completed",
            "conclusion": "failure",
            "name": "CI",
            "head_branch": "feature/test",
            "pull_requests": [{"number": 10}],
        }
    body = json.dumps(payload).encode()
    delivery = f"d-no-fallback-{event_type}-{action}"
    response = test_client.post(
        "/webhooks/github/gnofb",
        content=body,
        headers=_signed_headers("secret", body, event=event_type, delivery=delivery),
    )
    assert response.status_code == 202
    with _sync_session(db_url) as session:
        event = session.execute(
            select(GithubEvent).where(GithubEvent.delivery_id == delivery)
        ).scalar_one()
        assert event.conversation_id is None
    notify_event.assert_not_called()
    notify_ci_check.assert_not_called()
    mirror.assert_not_called()


def test_unowned_merged_pr_is_stored_without_conversation_activity(client):
    test_client, db_url = client
    insert_guild(db_url, "gchat2")
    _set_webhook_secret(db_url, "gchat2", "schat2")
    payload = {
        "action": "closed",
        "repository": {"full_name": "owner/repo"},
        "pull_request": {
            "number": 5,
            "html_url": "https://github.com/owner/repo/pull/5",
            "merged": True,
        },
        "sender": {"login": "octocat"},
    }
    body = json.dumps(payload).encode()
    headers = _signed_headers("schat2", body, event="pull_request", delivery="d-chat-2")
    resp = test_client.post("/webhooks/github/gchat2", content=body, headers=headers)
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        guild_pk = session.scalar(
            select(col(Guild.id)).where(
                col(Guild.slug) == "gchat2", col(Guild.deleted_at).is_(None)
            )
        )
        row = session.execute(
            select(Message).where(col(Message.guild_id) == guild_pk)
        ).scalar_one_or_none()
        event = session.execute(
            select(GithubEvent).where(GithubEvent.delivery_id == "d-chat-2")
        ).scalar_one()
    assert row is not None
    assert row.conversation_id is None
    assert row.task_id is None
    assert event.conversation_id is None
    assert event.task_id is None


def test_webhook_chat_line_not_emitted_for_duplicate(client):
    test_client, db_url = client
    insert_guild(db_url, "gchat3")
    _set_webhook_secret(db_url, "gchat3", "schat3")
    payload = _pr_payload(action="opened", repo="owner/repo", number=1)
    body = json.dumps(payload).encode()
    headers = _signed_headers("schat3", body, event="pull_request", delivery="d-chat-dup")
    test_client.post("/webhooks/github/gchat3", content=body, headers=headers)
    test_client.post("/webhooks/github/gchat3", content=body, headers=headers)

    with _sync_session(db_url) as session:
        guild_pk = session.scalar(
            select(col(Guild.id)).where(
                col(Guild.slug) == "gchat3", col(Guild.deleted_at).is_(None)
            )
        )
        count = session.scalar(
            select(func.count()).select_from(Message).where(col(Message.guild_id) == guild_pk)
        )
    assert count == 1  # second delivery is a duplicate; no second message


# ---------------------------------------------------------------------------
# Webhook-secret REST endpoints
# ---------------------------------------------------------------------------


def test_get_webhook_secret_requires_auth(client):
    test_client, db_url = client
    insert_guild(db_url, "gs1")
    resp = test_client.get("/guilds/gs1/webhook-secret")
    assert resp.status_code == 401


def test_get_webhook_secret_generates_on_first_access(client):
    test_client, db_url = client
    insert_guild(db_url, "gs2")
    token = make_auth_token(db_url)
    resp = test_client.get(
        "/guilds/gs2/webhook-secret",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    secret = resp.json()["webhook_secret"]
    assert secret and len(secret) == 64  # 32 bytes hex

    # Same secret on second access (no rotation)
    resp2 = test_client.get(
        "/guilds/gs2/webhook-secret",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp2.json()["webhook_secret"] == secret


def test_rotate_webhook_secret_owner_only(client):
    test_client, db_url = client
    insert_guild(db_url, "gs3")
    other = make_auth_token(db_url, user_id="someone-else", username="other")
    resp = test_client.post(
        "/guilds/gs3/webhook-secret",
        headers={"Authorization": f"Bearer {other}"},
    )
    assert resp.status_code == 403


def test_rotate_webhook_secret_changes_value(client):
    test_client, db_url = client
    insert_guild(db_url, "gs4")
    token = make_auth_token(db_url)
    headers = {"Authorization": f"Bearer {token}"}
    first = test_client.get("/guilds/gs4/webhook-secret", headers=headers).json()["webhook_secret"]
    rotated = test_client.post("/guilds/gs4/webhook-secret", headers=headers).json()[
        "webhook_secret"
    ]
    assert rotated != first


# ---------------------------------------------------------------------------
# pr_url -> (number, repo) backfill
# ---------------------------------------------------------------------------


def test_parse_pr_url_web():
    from ws_handlers import _parse_pr_url

    assert _parse_pr_url("https://github.com/owner/repo/pull/42") == (42, "owner/repo")


def test_parse_pr_url_api():
    from ws_handlers import _parse_pr_url

    assert _parse_pr_url("https://api.github.com/repos/o/r/pulls/9") == (9, "o/r")


def test_parse_pr_url_handles_garbage():
    from ws_handlers import _parse_pr_url

    assert _parse_pr_url(None) == (None, None)
    assert _parse_pr_url("") == (None, None)
    assert _parse_pr_url("not-a-url") == (None, None)
    assert _parse_pr_url("https://github.com/owner/repo/issues/1") == (None, None)


# ---------------------------------------------------------------------------
# Webhook back-fills Task.pr_url when it was never set by the worker
# ---------------------------------------------------------------------------


def test_webhook_backfills_task_pr_url(client):
    """pull_request event sets Task.pr_url when the task has pr_number/pr_repo but no pr_url."""
    test_client, db_url = client
    insert_guild(db_url, "gbf1")
    _set_webhook_secret(db_url, "gbf1", "sbf1")
    # Task has pr_number + pr_repo (set when the branch was pushed) but pr_url is NULL.
    _insert_task_with_worker(
        db_url,
        task_id="t-bf1",
        guild_id="gbf1",
        pr_url=None,
        pr_number=55,
        pr_repo="org/my-repo",
    )
    payload = {
        "action": "opened",
        "repository": {"full_name": "org/my-repo"},
        "pull_request": {
            "number": 55,
            "html_url": "https://github.com/org/my-repo/pull/55",
        },
        "sender": {"login": "octocat"},
    }
    body = json.dumps(payload).encode()
    headers = _signed_headers("sbf1", body, event="pull_request", delivery="bf-1")
    resp = test_client.post("/webhooks/github/gbf1", content=body, headers=headers)
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        pr_url = session.scalar(select(col(Task.pr_url)).where(col(Task.id) == "t-bf1"))
    assert pr_url == "https://github.com/org/my-repo/pull/55"


def _issues_payload(*, action: str, repo: str, number: int, title: str = "Do the thing") -> dict:
    return {
        "action": action,
        "repository": {"full_name": repo},
        "issue": {"number": number, "title": title},
        "sender": {"login": "octocat"},
    }


def test_issues_closed_webhook_finalizes_issue_root_task(client):
    """A GitHub `issues` `closed` event must finalize the matching phase='issue'
    root task directly (state='done', finished_at set) without any AI round-trip."""
    test_client, db_url = client
    insert_guild(db_url, "gissue1")
    _set_webhook_secret(db_url, "gissue1", "sissue1")
    insert_worker(db_url, "gissue1", "w-issue1", state="online")
    insert_task(
        db_url,
        "gissue1",
        "t-issue-root1",
        worker_id="w-issue1",
        state="working",
        phase="issue",
        issue_repo="owner/repo",
        issue_number=77,
    )
    payload = _issues_payload(action="closed", repo="owner/repo", number=77)
    body = json.dumps(payload).encode()
    headers = _signed_headers("sissue1", body, event="issues", delivery="d-issue-close-1")
    resp = test_client.post("/webhooks/github/gissue1", content=body, headers=headers)
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        row = session.execute(
            select(col(Task.state), col(Task.finished_at)).where(col(Task.id) == "t-issue-root1")
        ).one()
    state, finished_at = row
    assert state == "done"
    assert finished_at is not None


def test_issues_closed_webhook_sweeps_already_terminal_root(client):
    """A phase='issue' root already in a terminal state is not re-finalized,
    but the closed-issue sweep stamps its finished_at so it leaves the board."""
    test_client, db_url = client
    insert_guild(db_url, "gissue2")
    _set_webhook_secret(db_url, "gissue2", "sissue2")
    insert_worker(db_url, "gissue2", "w-issue2", state="online")
    insert_task(
        db_url,
        "gissue2",
        "t-issue-root2",
        worker_id="w-issue2",
        state="done",
        phase="issue",
        issue_repo="owner/repo",
        issue_number=88,
    )
    payload = _issues_payload(action="closed", repo="owner/repo", number=88)
    body = json.dumps(payload).encode()
    headers = _signed_headers("sissue2", body, event="issues", delivery="d-issue-close-2")
    resp = test_client.post("/webhooks/github/gissue2", content=body, headers=headers)
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        finished_at = session.scalar(
            select(col(Task.finished_at)).where(col(Task.id) == "t-issue-root2")
        )
    # Already 'done' before the webhook: state untouched, but the sweep
    # stamps finished_at so the finished row ages out of the sidebar.
    assert finished_at is not None


# ---------------------------------------------------------------------------
# /guilds/{guild_id}/foreman/ci-notify
# ---------------------------------------------------------------------------


def test_ci_notify_returns_503_when_key_not_configured(client, monkeypatch):
    """503 when PIONEER_CI_KEY is empty (not configured)."""
    test_client, db_url = client
    insert_guild(db_url, "gcn1")
    monkeypatch.delenv("PIONEER_CI_KEY", raising=False)
    resp = test_client.post(
        "/guilds/gcn1/foreman/ci-notify",
        json={"repo": "o/r", "workflow_name": "CI", "conclusion": "success"},
    )
    assert resp.status_code == 503


def test_ci_notify_returns_401_without_auth(client, monkeypatch):
    """401 when Authorization header is missing."""
    test_client, db_url = client
    insert_guild(db_url, "gcn2")
    monkeypatch.setenv("PIONEER_CI_KEY", "secret")
    resp = test_client.post(
        "/guilds/gcn2/foreman/ci-notify",
        json={"repo": "o/r", "workflow_name": "CI", "conclusion": "success"},
    )
    assert resp.status_code == 401


def test_ci_notify_returns_401_with_wrong_key(client, monkeypatch):
    """401 when Bearer token doesn't match PIONEER_CI_KEY."""
    test_client, db_url = client
    insert_guild(db_url, "gcn3")
    monkeypatch.setenv("PIONEER_CI_KEY", "correct-key")
    resp = test_client.post(
        "/guilds/gcn3/foreman/ci-notify",
        json={"repo": "o/r", "workflow_name": "CI", "conclusion": "success"},
        headers={"Authorization": "Bearer wrong-key"},
    )
    assert resp.status_code == 401


def test_ci_notify_returns_404_for_unknown_guild(client, monkeypatch):
    test_client, _ = client
    monkeypatch.setenv("PIONEER_CI_KEY", "key")
    resp = test_client.post(
        "/guilds/nosuchguild/foreman/ci-notify",
        json={"repo": "o/r", "workflow_name": "CI", "conclusion": "success"},
        headers={"Authorization": "Bearer key"},
    )
    assert resp.status_code == 404


def test_ci_notify_persists_message_and_returns_202(client, monkeypatch):
    """Happy path: message stored and 202 returned without triggering foreman."""
    test_client, db_url = client
    insert_guild(db_url, "gcn4")
    monkeypatch.setenv("PIONEER_CI_KEY", "mykey")
    resp = test_client.post(
        "/guilds/gcn4/foreman/ci-notify",
        json={
            "repo": "owner/repo",
            "pr_number": 42,
            "workflow_name": "CI",
            "conclusion": "success",
            "run_id": "12345",
            "run_url": "https://github.com/owner/repo/actions/runs/12345",
            "branch": "claude/some-task-t-abc123",
        },
        headers={"Authorization": "Bearer mykey"},
    )
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        guild_pk = session.scalar(
            select(col(Guild.id)).where(col(Guild.slug) == "gcn4", col(Guild.deleted_at).is_(None))
        )
        row = session.execute(
            select(Message).where(col(Message.guild_id) == guild_pk)
        ).scalar_one_or_none()
    assert row is not None
    assert row.from_agent == "github"
    assert row.to_agent == "foreman"
    assert row.message_type == "chat"
    assert "[ci-notify] CI/success on owner/repo#42" in row.content
    assert "https://github.com/owner/repo/actions/runs/12345" in row.content


def test_ci_notify_resolves_task_from_pr_number(client, monkeypatch):
    """task_id is looked up from (repo, pr_number) when not provided in the payload."""
    test_client, db_url = client
    insert_guild(db_url, "gcn5")
    monkeypatch.setenv("PIONEER_CI_KEY", "key5")
    _insert_task_with_worker(
        db_url,
        task_id="t-cn5",
        guild_id="gcn5",
        pr_number=7,
        pr_repo="org/proj",
        pr_url="https://github.com/org/proj/pull/7",
    )
    resp = test_client.post(
        "/guilds/gcn5/foreman/ci-notify",
        json={"repo": "org/proj", "pr_number": 7, "workflow_name": "CI", "conclusion": "failure"},
        headers={"Authorization": "Bearer key5"},
    )
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        guild_pk = session.scalar(
            select(col(Guild.id)).where(col(Guild.slug) == "gcn5", col(Guild.deleted_at).is_(None))
        )
        row = session.execute(
            select(Message).where(col(Message.guild_id) == guild_pk)
        ).scalar_one_or_none()
    assert row is not None
    assert "task t-cn5" in row.content
    assert "CI/failure" in row.content


def test_ci_notify_uses_explicit_task_id(client, monkeypatch):
    """When task_id is in the payload, the DB lookup is skipped and the given id is used."""
    test_client, db_url = client
    insert_guild(db_url, "gcn6")
    monkeypatch.setenv("PIONEER_CI_KEY", "key6")
    # Insert a task that would be found by (repo, pr_number) lookup — but it should be bypassed.
    _insert_task_with_worker(
        db_url,
        task_id="t-db-cn6",
        guild_id="gcn6",
        pr_number=11,
        pr_repo="org/repo",
        pr_url="https://github.com/org/repo/pull/11",
    )
    resp = test_client.post(
        "/guilds/gcn6/foreman/ci-notify",
        json={
            "repo": "org/repo",
            "pr_number": 11,
            "workflow_name": "CI",
            "conclusion": "success",
            "task_id": "t-explicit",
        },
        headers={"Authorization": "Bearer key6"},
    )
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        guild_pk = session.scalar(
            select(col(Guild.id)).where(col(Guild.slug) == "gcn6", col(Guild.deleted_at).is_(None))
        )
        row = session.execute(
            select(Message).where(col(Message.guild_id) == guild_pk)
        ).scalar_one_or_none()
    assert row is not None
    assert "task t-explicit" in row.content
    assert "t-db-cn6" not in row.content  # DB lookup was bypassed


def test_ci_notify_stamps_conversation_id_from_resolved_task(client, monkeypatch):
    """Message.conversation_id mirrors the (repo, pr_number)-resolved task's
    conversation_id (#1300)."""
    test_client, db_url = client
    insert_guild(db_url, "gcn7")
    monkeypatch.setenv("PIONEER_CI_KEY", "key7")
    conversation_id = insert_conversation(db_url, "gcn7", "user-cn7")
    _insert_task_with_worker(
        db_url,
        task_id="t-cn7",
        guild_id="gcn7",
        pr_number=8,
        pr_repo="org/proj",
        pr_url="https://github.com/org/proj/pull/8",
        conversation_id=conversation_id,
    )
    resp = test_client.post(
        "/guilds/gcn7/foreman/ci-notify",
        json={"repo": "org/proj", "pr_number": 8, "workflow_name": "CI", "conclusion": "success"},
        headers={"Authorization": "Bearer key7"},
    )
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        guild_pk = session.scalar(
            select(col(Guild.id)).where(col(Guild.slug) == "gcn7", col(Guild.deleted_at).is_(None))
        )
        row = session.execute(
            select(Message).where(col(Message.guild_id) == guild_pk)
        ).scalar_one_or_none()
    assert row is not None
    assert row.conversation_id == conversation_id


def test_ci_notify_stamps_conversation_id_from_explicit_task_id(client, monkeypatch):
    """Message.conversation_id mirrors the caller-provided task_id's conversation_id."""
    test_client, db_url = client
    insert_guild(db_url, "gcn8")
    monkeypatch.setenv("PIONEER_CI_KEY", "key8")
    conversation_id = insert_conversation(db_url, "gcn8", "user-cn8")
    _insert_task_with_worker(
        db_url,
        task_id="t-cn8",
        guild_id="gcn8",
        conversation_id=conversation_id,
    )
    resp = test_client.post(
        "/guilds/gcn8/foreman/ci-notify",
        json={
            "repo": "org/proj",
            "workflow_name": "CI",
            "conclusion": "success",
            "task_id": "t-cn8",
        },
        headers={"Authorization": "Bearer key8"},
    )
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        guild_pk = session.scalar(
            select(col(Guild.id)).where(col(Guild.slug) == "gcn8", col(Guild.deleted_at).is_(None))
        )
        row = session.execute(
            select(Message).where(col(Message.guild_id) == guild_pk)
        ).scalar_one_or_none()
    assert row is not None
    assert row.conversation_id == conversation_id


def test_ci_notify_leaves_conversation_id_null_when_task_has_none(client, monkeypatch):
    """No conversation is invented when the linked task has none (documented null)."""
    test_client, db_url = client
    insert_guild(db_url, "gcn9")
    monkeypatch.setenv("PIONEER_CI_KEY", "key9")
    insert_task(
        db_url,
        "gcn9",
        "t-cn9",
        pr_number=9,
        pr_repo="org/proj",
        pr_url="https://github.com/org/proj/pull/9",
    )
    resp = test_client.post(
        "/guilds/gcn9/foreman/ci-notify",
        json={"repo": "org/proj", "pr_number": 9, "workflow_name": "CI", "conclusion": "success"},
        headers={"Authorization": "Bearer key9"},
    )
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        guild_pk = session.scalar(
            select(col(Guild.id)).where(col(Guild.slug) == "gcn9", col(Guild.deleted_at).is_(None))
        )
        row = session.execute(
            select(Message).where(col(Message.guild_id) == guild_pk)
        ).scalar_one_or_none()
    assert row is not None
    assert row.conversation_id is None


def test_webhook_does_not_overwrite_existing_pr_url(client):
    """Webhook must not clobber a pr_url that was already set by the worker."""
    test_client, db_url = client
    insert_guild(db_url, "gbf2")
    _set_webhook_secret(db_url, "gbf2", "sbf2")
    _insert_task_with_worker(
        db_url,
        task_id="t-bf2",
        guild_id="gbf2",
        pr_url="https://github.com/org/my-repo/pull/77",
        pr_number=77,
        pr_repo="org/my-repo",
    )
    payload = {
        "action": "synchronize",
        "repository": {"full_name": "org/my-repo"},
        "pull_request": {
            "number": 77,
            "html_url": "https://github.com/org/my-repo/pull/77",
        },
        "sender": {"login": "octocat"},
    }
    body = json.dumps(payload).encode()
    headers = _signed_headers("sbf2", body, event="pull_request", delivery="bf-2")
    resp = test_client.post("/webhooks/github/gbf2", content=body, headers=headers)
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        pr_url = session.scalar(select(col(Task.pr_url)).where(col(Task.id) == "t-bf2"))
    assert pr_url == "https://github.com/org/my-repo/pull/77"


def _pr_payload_with_head(*, action: str, repo: str, number: int, head_ref: str) -> dict:
    return {
        "action": action,
        "repository": {"full_name": repo},
        "pull_request": {
            "number": number,
            "html_url": f"https://github.com/{repo}/pull/{number}",
            "head": {"ref": head_ref},
        },
        "sender": {"login": "octocat"},
    }


def test_webhook_backfills_task_pr_url_by_branch_match(client):
    """pull_request/opened sets pr_url on a non-terminal task whose branch matches
    the PR's head ref, even though the task has no pr_number/pr_repo recorded yet."""
    test_client, db_url = client
    insert_guild(db_url, "gbm1")
    conversation_id = insert_conversation(db_url, "gbm1")
    _set_webhook_secret(db_url, "gbm1", "sbm1")
    insert_worker(db_url, "gbm1", "w-bm1", state="online")
    insert_task(
        db_url,
        "gbm1",
        "t-bm1",
        worker_id="w-bm1",
        state="working",
        branch="claude/some-feature-t-bm1",
        issue_repo="org/my-repo",
        conversation_id=conversation_id,
    )
    payload = _pr_payload_with_head(
        action="opened", repo="org/my-repo", number=99, head_ref="claude/some-feature-t-bm1"
    )
    body = json.dumps(payload).encode()
    headers = _signed_headers("sbm1", body, event="pull_request", delivery="bm-1")
    resp = test_client.post("/webhooks/github/gbm1", content=body, headers=headers)
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        pr_url = session.scalar(select(col(Task.pr_url)).where(col(Task.id) == "t-bm1"))
        event = session.execute(
            select(GithubEvent).where(GithubEvent.delivery_id == "bm-1")
        ).scalar_one()
    assert pr_url == "https://github.com/org/my-repo/pull/99"
    assert (event.task_id, event.conversation_id) == ("t-bm1", conversation_id)


def test_webhook_branch_match_backfill_ignores_terminal_task(client):
    """A task already in a terminal state must not have pr_url set via branch match."""
    test_client, db_url = client
    insert_guild(db_url, "gbm2")
    _set_webhook_secret(db_url, "gbm2", "sbm2")
    insert_worker(db_url, "gbm2", "w-bm2", state="online")
    insert_task(
        db_url,
        "gbm2",
        "t-bm2",
        worker_id="w-bm2",
        state="done",
        branch="claude/some-feature-t-bm2",
        issue_repo="org/my-repo",
    )
    payload = _pr_payload_with_head(
        action="opened", repo="org/my-repo", number=100, head_ref="claude/some-feature-t-bm2"
    )
    body = json.dumps(payload).encode()
    headers = _signed_headers("sbm2", body, event="pull_request", delivery="bm-2")
    resp = test_client.post("/webhooks/github/gbm2", content=body, headers=headers)
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        pr_url = session.scalar(select(col(Task.pr_url)).where(col(Task.id) == "t-bm2"))
    assert pr_url is None


def test_webhook_branch_match_backfill_does_not_overwrite_existing_pr_url(client):
    """A task with an existing pr_url must not be clobbered by the branch-match path."""
    test_client, db_url = client
    insert_guild(db_url, "gbm3")
    _set_webhook_secret(db_url, "gbm3", "sbm3")
    insert_worker(db_url, "gbm3", "w-bm3", state="working")
    insert_task(
        db_url,
        "gbm3",
        "t-bm3",
        worker_id="w-bm3",
        state="working",
        branch="claude/some-feature-t-bm3",
        issue_repo="org/my-repo",
        pr_url="https://github.com/org/my-repo/pull/1",
    )
    payload = _pr_payload_with_head(
        action="synchronize",
        repo="org/my-repo",
        number=101,
        head_ref="claude/some-feature-t-bm3",
    )
    body = json.dumps(payload).encode()
    headers = _signed_headers("sbm3", body, event="pull_request", delivery="bm-3")
    resp = test_client.post("/webhooks/github/gbm3", content=body, headers=headers)
    assert resp.status_code == 202

    with _sync_session(db_url) as session:
        pr_url = session.scalar(select(col(Task.pr_url)).where(col(Task.id) == "t-bm3"))
    assert pr_url == "https://github.com/org/my-repo/pull/1"
