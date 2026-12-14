"""Branch recovery must resolve ownership before the current delivery is routed."""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import database
import pytest
from db import github_cache
from helpers import _sync_session, insert_conversation, insert_guild, insert_task, truncate_all
from models import ConversationTask, GithubEvent, Message, Task
from routes import webhooks
from sqlalchemy import update
from sqlmodel import select
from test_github_webhooks import _set_webhook_secret, _signed_headers


@pytest.mark.parametrize(
    "event_type", ["pull_request", "pull_request_review", "check_run", "check_suite"]
)
@pytest.mark.parametrize("has_context", [True, False])
async def test_task_id_suffix_routes_first_delivery_without_inventing_context(
    client, event_type, has_context
):
    http, db_url = client
    truncate_all(db_url)
    slug = f"g-branch-{event_type}"
    insert_guild(db_url, slug)
    existing_conversation_id = insert_conversation(db_url, slug)
    conversation_id = existing_conversation_id if has_context else None
    task_id = "t-abc123"
    insert_task(
        db_url,
        slug,
        task_id,
        issue_repo="owner/repo",
        issue_number=4031,
        branch="ps/incorrect-name-t-abc123",
        state="working",
        conversation_id=conversation_id,
    )
    _set_webhook_secret(db_url, slug, "branch-secret")
    head_branch = "4031/original-feature-t-abc123"
    pr = {
        "number": 4032,
        "html_url": "https://github.com/owner/repo/pull/4032",
        "title": "Feature",
        "head": {"ref": head_branch, "repo": {"full_name": "owner/repo"}},
    }
    payload = {
        "action": "opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "developer"},
        "pull_request": pr,
    }
    if event_type == "pull_request_review":
        payload["action"] = "submitted"
        payload["review"] = {"state": "commented", "body": "Feedback"}
    elif event_type in {"check_run", "check_suite"}:
        payload.pop("pull_request")
        payload["action"] = "completed"
        payload[event_type] = {
            "status": "completed",
            "conclusion": "failure",
            "name": "pytest",
            "head_sha": "commit-one",
            "pull_requests": [{"number": 4032}],
            "check_suite": {"head_branch": head_branch},
            "head_branch": head_branch,
        }
    async with database.AsyncSessionLocal() as db:
        await github_cache.upsert_pr(db, "owner/repo", {"number": 4032})
    body = json.dumps(payload).encode()
    with (
        patch.object(webhooks, "_debounce_queue") as queue,
        patch.object(webhooks, "ensure_conversation", AsyncMock()) as ensure,
        patch("db.github_events.sync_task_links", AsyncMock()),
    ):
        queue.schedule = AsyncMock()
        response = http.post(
            f"/webhooks/github/{slug}",
            content=body,
            headers=_signed_headers("branch-secret", body, event=event_type, delivery="first"),
        )
        assert response.status_code == 202, response.text
        ensure.assert_not_awaited()
        if has_context:
            queue.schedule.assert_awaited_once()
            assert queue.schedule.call_args.kwargs["task_id"] == task_id
            assert queue.schedule.call_args.kwargs["conversation_id"] == conversation_id
        else:
            queue.schedule.assert_not_awaited()
    async with database.AsyncSessionLocal() as db:
        task = await db.get(Task, task_id)
        assert (task.pr_repo, task.pr_number, task.pr_url) == (
            "owner/repo",
            4032,
            pr["html_url"] if event_type in {"pull_request", "pull_request_review"} else None,
        )
        event = (await db.exec(select(GithubEvent).where(GithubEvent.delivery_id == "first"))).one()
        assert (event.task_id, event.conversation_id) == (task_id, conversation_id)
        message = (await db.exec(select(Message).where(Message.from_agent == "github"))).one()
        assert (message.task_id, message.conversation_id) == (task_id, conversation_id)
        cached = await github_cache.get_pr(db, "owner/repo", 4032)
        assert cached.conversation_id == conversation_id
        attached = (
            await db.exec(
                select(ConversationTask).where(
                    ConversationTask.conversation_id == existing_conversation_id,
                    ConversationTask.pr_number == 4032,
                )
            )
        ).all()
        assert len(attached) == (1 if has_context else 0)
        if attached:
            assert attached[0].repo == "owner/repo"


@pytest.mark.parametrize("action", ["opened", "synchronize", "closed"])
@pytest.mark.parametrize("has_context", [False, True])
def test_webhook_pr_binding_updates_an_already_open_tab(client, action, has_context):
    http, db_url = client
    truncate_all(db_url)
    slug = "g-live-branch"
    insert_guild(db_url, slug)
    conversation_id = insert_conversation(db_url, slug) if has_context else None
    insert_task(
        db_url,
        slug,
        "t-live01",
        issue_repo="owner/repo",
        branch="feature-t-live01",
        state="working",
        conversation_id=conversation_id,
    )
    _set_webhook_secret(db_url, slug, "branch-secret")
    pr_url = "https://github.com/owner/repo/pull/4032"
    body = json.dumps(
        {
            "action": action,
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "developer"},
            "pull_request": {
                "number": 4032,
                "html_url": pr_url,
                "merged": action == "closed",
                "head": {"ref": "feature-t-live01"},
            },
        }
    ).encode()

    with (
        patch.object(webhooks, "_debounce_queue") as queue,
        http.websocket_connect(f"/ws/{slug}") as socket,
    ):
        queue.schedule = AsyncMock()
        response = http.post(
            f"/webhooks/github/{slug}",
            content=body,
            headers=_signed_headers("branch-secret", body, event="pull_request", delivery="live"),
        )
        assert response.status_code == 202, response.text
        frames = []
        while True:
            frame = socket.receive_json()
            frames.append(frame)
            if frame["type"] == "github-event":
                break
        pr_patch = next((frame for frame in frames if frame.get("prUrl") == pr_url), None)
        assert pr_patch == {"type": "task-update", "taskId": "t-live01", "prUrl": pr_url}
        if has_context:
            assert any(
                frame["type"] == "chat" and frame.get("conversationId") == conversation_id
                for frame in frames
            ), frames
        if action == "closed":
            assert any(
                frame["type"] == "task-update" and frame.get("state") == "done" for frame in frames
            ), frames


@pytest.mark.parametrize(
    "case",
    [
        "wrong-guild",
        "wrong-repo",
        "unknown-repo",
        "conflicting-pr",
        "conflicting-number",
        "conflicting-repo",
        "ambiguous",
        "terminal",
        "bad-suffix",
        "fork",
    ],
)
def test_suffix_fallback_refuses_unsafe_matches(client, case):
    http, db_url = client
    truncate_all(db_url)
    slug = f"g-unsafe-{case}"
    insert_guild(db_url, slug)
    task_guild = slug
    if case == "wrong-guild":
        task_guild = "g-other-branch"
        insert_guild(db_url, task_guild)
    conversation_id = insert_conversation(db_url, task_guild)
    insert_task(
        db_url,
        task_guild,
        "t-abc123",
        issue_repo=None
        if case == "unknown-repo"
        else "owner/other"
        if case == "wrong-repo"
        else "owner/repo",
        branch="ps/incorrect-t-abc123",
        pr_number=1 if case == "conflicting-number" else None,
        pr_repo="owner/other" if case == "conflicting-repo" else None,
        pr_url="https://github.com/owner/repo/pull/1" if case == "conflicting-pr" else None,
        state="done" if case == "terminal" else "working",
        conversation_id=conversation_id,
    )
    if case == "ambiguous":
        insert_task(
            db_url,
            slug,
            "t-other1",
            issue_repo="owner/repo",
            branch="feature-t-abc123",
            state="working",
        )
    _set_webhook_secret(db_url, slug, "branch-secret")
    payload = {
        "action": "opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "developer"},
        "pull_request": {
            "number": 4032,
            "html_url": "https://github.com/owner/repo/pull/4032",
            "head": {
                "ref": "feature-t-abc123-extra" if case == "bad-suffix" else "feature-t-abc123",
                "repo": {"full_name": "outsider/fork" if case == "fork" else "owner/repo"},
            },
        },
    }
    body = json.dumps(payload).encode()
    with patch.object(webhooks, "_debounce_queue") as queue:
        queue.schedule = AsyncMock()
        response = http.post(
            f"/webhooks/github/{slug}",
            content=body,
            headers=_signed_headers("branch-secret", body, event="pull_request", delivery="unsafe"),
        )
        assert response.status_code == 202, response.text
        queue.schedule.assert_not_awaited()
    with _sync_session(db_url) as db:
        task = db.get(Task, "t-abc123")
        assert task.pr_url == (
            "https://github.com/owner/repo/pull/1" if case == "conflicting-pr" else None
        )
        event = db.execute(
            select(GithubEvent).where(GithubEvent.delivery_id == "unsafe")
        ).scalar_one()
        assert event.task_id is None
        assert event.conversation_id is None


async def test_explicit_pr_coordinates_take_priority_over_branch_suffix(client):
    _, db_url = client
    truncate_all(db_url)
    insert_guild(db_url, "g-explicit-pr")
    insert_task(db_url, "g-explicit-pr", "t-abc123", issue_repo="owner/repo", state="working")
    insert_task(
        db_url,
        "g-explicit-pr",
        "t-direct",
        pr_repo="owner/repo",
        pr_number=4032,
        state="working",
    )
    with _sync_session(db_url) as db:
        guild_pk = db.get(Task, "t-direct").guild_id
    async with database.AsyncSessionLocal() as db:
        task = await webhooks._find_task(
            db, guild_pk, "owner/repo", 4032, head_branch="feature-t-abc123"
        )
        assert task.id == "t-direct"


async def test_concurrent_prs_cannot_claim_the_same_suffix_task(client):
    _, db_url = client
    truncate_all(db_url)
    insert_guild(db_url, "g-branch-race")
    insert_task(db_url, "g-branch-race", "t-abc123", issue_repo="owner/repo", state="working")
    with _sync_session(db_url) as db:
        guild_pk = db.get(Task, "t-abc123").guild_id
    async with database.AsyncSessionLocal() as first, database.AsyncSessionLocal() as second:
        matched = await webhooks._find_task(
            first, guild_pk, "owner/repo", 4032, head_branch="feature-t-abc123"
        )
        assert matched.id == "t-abc123"
        await first.exec(
            update(Task).where(Task.id == matched.id).values(pr_repo="owner/repo", pr_number=4032)
        )
        contender = asyncio.create_task(
            webhooks._find_task(
                second, guild_pk, "owner/repo", 4033, head_branch="feature-t-abc123"
            )
        )
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(contender), timeout=0.05)
        await first.commit()
        assert await asyncio.wait_for(contender, timeout=2) is None
