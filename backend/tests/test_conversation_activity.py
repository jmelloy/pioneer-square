"""A conversation consumes output from all its tasks, live and after reload."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import database
import discord_notifier
import pytest
from conversation_activity import github_activity, github_activity_author
from helpers import insert_conversation, insert_guild, insert_task, make_auth_token
from models import Conversation, ConversationTask, Guild, Message, TaskLog, link_conversation_task
from sqlmodel import select
from test_github_webhooks import _insert_task_with_worker, _set_webhook_secret, _signed_headers
from ws_handlers import WSContext, handle_terminal_output
from ws_types import TerminalOutputMsg


async def test_history_since_returns_all_tied_timestamps_and_isolates_conversations(client):
    test_client, db_url = client
    slug = "g-activity-pages"
    insert_guild(db_url, slug)
    conv_id = insert_conversation(db_url, slug)
    other_id = insert_conversation(db_url, slug)
    async with database.AsyncSessionLocal() as db:
        guild_pk = (await db.exec(select(Guild.id).where(Guild.slug == slug))).one()
        for i in range(103):
            db.add(
                Message(
                    guild_id=guild_pk,
                    conversation_id=conv_id,
                    from_agent="worker",
                    content=f"Output {i}",
                    message_type="activity",
                    created_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
            )
        foreign = Message(
            guild_id=guild_pk,
            conversation_id=other_id,
            from_agent="user",
            content="private",
            message_type="chat",
            created_at=datetime.now(UTC),
        )
        db.add(foreign)
        await db.commit()
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    url = f"/api/guilds/{slug}/conversations/{conv_id}/messages"
    page = test_client.get(url, headers=headers).json()
    assert [m["id"] for m in page] == sorted(m["id"] for m in page)
    assert {m["content"] for m in page} == {f"Output {i}" for i in range(103)}
    assert (
        test_client.get(url, params={"since": "2026-01-01T00:00:00Z"}, headers=headers).json() == []
    )
    assert (
        len(
            test_client.get(
                url, params={"since": "2025-12-31T23:59:59.999999Z"}, headers=headers
            ).json()
        )
        == 103
    )


@pytest.mark.parametrize("since", ["not-a-date", "2026-01-01", "2026-01-01T00:00:00"])
def test_history_rejects_invalid_or_timezone_naive_since(client, since):
    test_client, db_url = client
    slug = "g-invalid-since"
    insert_guild(db_url, slug)
    conv_id = insert_conversation(db_url, slug)
    response = test_client.get(
        f"/api/guilds/{slug}/conversations/{conv_id}/messages",
        headers={"Authorization": f"Bearer {make_auth_token(db_url)}"},
        params={"since": since},
    )
    assert response.status_code == 422


async def test_history_since_preserves_microseconds_offsets_and_reconnect_boundary(client):
    test_client, db_url = client
    slug = "g-since-precision"
    insert_guild(db_url, slug)
    conv_id = insert_conversation(db_url, slug)
    insert_task(db_url, slug, "t-since-precision", conversation_id=conv_id)
    timestamp = datetime(2026, 1, 1, microsecond=123456, tzinfo=UTC)
    async with database.AsyncSessionLocal() as db:
        guild_pk = (await db.exec(select(Guild.id).where(Guild.slug == slug))).one()
        for at in [timestamp, timestamp + timedelta(microseconds=1)]:
            db.add(
                Message(
                    guild_id=guild_pk,
                    conversation_id=conv_id,
                    from_agent="user",
                    content="Chat",
                    message_type="chat",
                    created_at=at,
                )
            )
            db.add(TaskLog(task_id="t-since-precision", timestamp=at, line="Output"))
        await db.commit()
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    url = f"/api/guilds/{slug}/conversations/{conv_id}/messages"
    page = test_client.get(
        url, headers=headers, params={"since": "2026-01-01T01:00:00.123456+01:00"}
    ).json()
    assert len(page) == 2
    assert page[0]["id"].startswith("log:")
    assert not page[1]["id"].startswith("log:")
    assert all(
        datetime.fromisoformat(row["created_at"]) == timestamp + timedelta(microseconds=1)
        for row in page
    )
    async with database.AsyncSessionLocal() as db:
        db.add(
            TaskLog(
                task_id="t-since-precision",
                timestamp=timestamp + timedelta(microseconds=2),
                line="After reconnect",
            )
        )
        await db.commit()
    resumed = test_client.get(url, headers=headers, params={"since": page[-1]["created_at"]}).json()
    assert [row["content"] for row in resumed] == ["After reconnect"]
    assert (
        test_client.get(url, headers=headers, params={"since": "2099-01-01T00:00:00Z"}).json() == []
    )


@pytest.mark.parametrize(
    ("action", "state", "merged", "heading"),
    [
        ("closed", "closed", True, "PR merged"),
        ("edited", "closed", True, "PR edited"),
        ("closed", "closed", False, "PR closed"),
        ("opened", "open", False, "PR opened"),
        ("reopened", "open", False, "PR reopened"),
    ],
)
def test_pr_activity_heading_describes_the_event(action, state, merged, heading):
    url = "https://github.com/org/repo/pull/1766"
    content = github_activity(
        "pull_request",
        action,
        {
            "pull_request": {
                "state": state,
                "merged": merged,
                "title": "Render Markdown",
                "html_url": url,
            }
        },
    )
    assert content == f"**{heading}**\nRender Markdown\n\n[View on GitHub](<{url}>)"


@pytest.mark.parametrize("conclusion", ["success", "failure", "cancelled"])
def test_check_output_includes_report_and_link(conclusion):
    content = github_activity(
        "check_run",
        "completed",
        {
            "check_run": {
                "name": "pytest",
                "status": "completed",
                "conclusion": conclusion,
                "output": {"title": "Tests", "summary": "42 passed", "text": "full report"},
                "html_url": "https://github.com/org/repo/runs/1",
            }
        },
    )
    assert f"pytest: {conclusion}" in content
    assert "42 passed" in content
    assert "full report" in content
    assert "https://github.com/org/repo/runs/1" in content


@pytest.mark.parametrize(
    ("event_type", "node", "expected"),
    [
        (
            "check_run",
            {"check_run": {"app": {"id": 15368, "name": "GitHub Actions"}}},
            ("GitHub Actions", "https://avatars.githubusercontent.com/in/15368?v=4"),
        ),
        (
            "check_suite",
            {"check_suite": {"app": {"id": 2, "slug": "security"}}},
            ("security", "https://avatars.githubusercontent.com/in/2?v=4"),
        ),
        (
            "check_run",
            {"check_run": {"app": {"name": "CI", "owner": {"avatar_url": "owner.png"}}}},
            ("CI", None),
        ),
        (
            "issue_comment",
            {"comment": {"user": {"login": "commenter", "avatar_url": "commenter.png"}}},
            ("commenter", "commenter.png"),
        ),
        (
            "pull_request_review_comment",
            {"comment": {"user": {"login": "reviewer[bot]", "avatar_url": "bot.png"}}},
            ("reviewer[bot]", "bot.png"),
        ),
        (
            "pull_request_review",
            {"review": {"user": {"login": "reviewer", "avatar_url": "reviewer.png"}}},
            ("reviewer", "reviewer.png"),
        ),
        (
            "pull_request",
            {"pull_request": {"user": {"login": "pr-author", "avatar_url": "pr.png"}}},
            ("actor", "actor.png"),
        ),
        ("status", {}, ("actor", "actor.png")),
        ("check_run", {"check_run": {"app": None}}, ("actor", "actor.png")),
        ("issue_comment", {"comment": {"user": {"login": "no-avatar"}}}, ("no-avatar", None)),
    ],
)
def test_activity_author_uses_producer_without_borrowing_another_identity_avatar(
    event_type, node, expected
):
    payload = {"sender": {"login": "actor", "avatar_url": "actor.png"}, **node}
    assert github_activity_author(event_type, payload) == expected


def test_check_separates_producer_from_event_actor():
    content = github_activity(
        "check_run",
        "completed",
        {
            "sender": {"login": "alejrodz"},
            "check_run": {
                "name": "pytest",
                "status": "completed",
                "conclusion": "success",
                "app": {"id": 15368, "name": "GitHub Actions"},
            },
        },
    )
    assert "Event actor: `alejrodz`" in content
    assert "triggered by" not in content


def test_pending_check_is_not_timeline_noise():
    assert github_activity("check_run", "created", {"check_run": {"status": "queued"}}) is None


async def test_worker_output_from_multiple_tasks_is_live_and_durable(client):
    test_client, db_url = client
    slug = "g-activity-workers"
    insert_guild(db_url, slug)
    conversation_id = insert_conversation(db_url, slug)
    other_id = insert_conversation(db_url, slug)
    for task_id, conv_id in [
        ("t-feed-1", conversation_id),
        ("t-feed-2", conversation_id),
        ("t-feed-3", other_id),
    ]:
        insert_task(db_url, slug, task_id, conversation_id=conv_id)
    with (
        patch("conversation_activity.broadcast_msg", new_callable=AsyncMock) as broadcast,
        patch.object(discord_notifier, "notify_task_stream", new_callable=AsyncMock) as stream,
    ):
        async with database.AsyncSessionLocal() as db:
            guild_pk = (await db.exec(select(Guild.id).where(Guild.slug == slug))).one()
            ctx = WSContext(websocket=AsyncMock(), db=db, guild_id=slug, guild_pk=guild_pk)
            for task_id in ["t-feed-1", "t-feed-2", "t-feed-3"]:
                await handle_terminal_output(
                    ctx,
                    TerminalOutputMsg(
                        taskId=task_id,
                        line=f"Working on {task_id}",
                        level="info",
                        detail={
                            "toolType": "tool_use",
                            "name": "bash",
                            "input": {"command": "pytest"},
                        },
                    ),
                )
        assert [call.args[1].conversationId for call in broadcast.call_args_list] == [
            conversation_id,
            conversation_id,
            other_id,
        ]
        assert stream.call_args_list[0].kwargs["conversation_id"] == conversation_id
        assert broadcast.call_args_list[0].args[1].detail["input"] == {"command": "pytest"}
        assert broadcast.call_args_list[0].args[1].level == "info"
        async with database.AsyncSessionLocal() as db:
            assert not (await db.exec(select(Message).where(Message.guild_id == guild_pk))).all()
            assert (
                len(
                    (
                        await db.exec(
                            select(TaskLog).where(
                                TaskLog.task_id.in_(["t-feed-1", "t-feed-2", "t-feed-3"])
                            )
                        )
                    ).all()
                )
                == 3
            )
    token = make_auth_token(db_url)
    response = test_client.get(
        f"/api/guilds/{slug}/conversations/{conversation_id}/messages",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200
    assert [m["taskId"] for m in response.json()] == ["t-feed-1", "t-feed-2"]
    assert all(m["source"] == "worker" for m in response.json())
    assert all(m["detail"]["input"] == {"command": "pytest"} for m in response.json())
    assert all(m["level"] == "info" for m in response.json())
    for payload, live_call in zip(response.json(), broadcast.call_args_list, strict=False):
        live = live_call.args[1]
        assert payload["id"].startswith("log:")
        assert payload["content"] == live.content
        assert payload["from_agent"] == live.from_
        assert payload["created_at"].replace("Z", "+00:00") == live.createdAt
        assert payload["detail"] == live.detail


@pytest.mark.parametrize("event_type", ["check_run", "check_suite"])
def test_successful_check_is_persisted_once_for_conversation(client, event_type):
    test_client, db_url = client
    slug = f"g-activity-{event_type}"
    insert_guild(db_url, slug)
    conv_id = insert_conversation(db_url, slug)
    _insert_task_with_worker(
        db_url,
        task_id=f"t-feed-{event_type}",
        guild_id=slug,
        pr_repo="org/repo",
        pr_number=41,
        conversation_id=conv_id,
    )
    _set_webhook_secret(db_url, slug, "secret")
    payload = {
        "action": "completed",
        "sender": {
            "login": "ci-bot[bot]",
            "avatar_url": "https://avatars.githubusercontent.com/u/1?v=4",
        },
        "repository": {"full_name": "org/repo"},
        event_type: {
            "name": "pytest",
            "head_sha": "commit-one",
            "status": "completed",
            "conclusion": "success",
            "app": {
                "id": 15368,
                "name": "GitHub Actions",
                "owner": {"avatar_url": "https://avatars.githubusercontent.com/u/9919?v=4"},
            },
            "pull_requests": [{"number": 41, "html_url": "https://github.com/org/repo/pull/41"}],
            "output": {"summary": "42 tests passed"},
        },
    }
    body = json.dumps(payload).encode()
    headers = _signed_headers("secret", body, event=event_type, delivery="feed-check-delivery")
    with (
        patch("conversation_activity.broadcast_msg", new_callable=AsyncMock) as broadcast,
        patch.object(discord_notifier, "notify_conversation_activity", AsyncMock()) as mirror,
    ):
        for _ in range(2):
            assert (
                test_client.post(
                    f"/webhooks/github/{slug}", content=body, headers=headers
                ).status_code
                == 202
            )
        broadcast.assert_awaited_once()
        assert broadcast.call_args.args[1].authorName == "GitHub Actions"
        assert (
            broadcast.call_args.args[1].authorAvatar
            == "https://avatars.githubusercontent.com/in/15368?v=4"
        )
        mirror.assert_awaited_once()
        assert mirror.call_args.kwargs["sender_name"] == "GitHub Actions"
        assert (
            mirror.call_args.kwargs["sender_avatar_url"]
            == "https://avatars.githubusercontent.com/in/15368?v=4"
        )
    response = test_client.get(
        f"/api/guilds/{slug}/conversations/{conv_id}/messages",
        headers={"Authorization": f"Bearer {make_auth_token(db_url)}"},
    )
    messages = response.json()
    assert len(messages) == 1
    assert messages[0]["source"] == "github"
    assert messages[0]["authorName"] == "GitHub Actions"
    assert messages[0]["authorAvatar"] == "https://avatars.githubusercontent.com/in/15368?v=4"
    assert messages[0]["taskId"] == f"t-feed-{event_type}"
    expected_detail = {
        "githubEventType": event_type,
        "githubRepo": "org/repo",
        "githubPrNumber": 41,
        "githubHeadSha": "commit-one",
        "githubCheckName": "pytest",
        "githubConclusion": "success",
    }
    assert broadcast.call_args.args[1].detail == expected_detail
    assert messages[0]["detail"] == expected_detail
    assert "42 tests passed" in messages[0]["content"]


@pytest.mark.parametrize(
    ("event_type", "node_key", "action"),
    [
        ("issue_comment", "comment", "created"),
        ("pull_request_review_comment", "comment", "created"),
        ("pull_request_review", "review", "submitted"),
    ],
)
def test_comment_and_review_authors_survive_broadcast_mirror_and_reload(
    client, event_type, node_key, action
):
    test_client, db_url = client
    slug = f"g-author-{event_type}"
    insert_guild(db_url, slug)
    conv_id = insert_conversation(db_url, slug)
    _insert_task_with_worker(
        db_url,
        task_id=f"t-author-{event_type}",
        guild_id=slug,
        pr_repo="org/repo",
        pr_number=41,
        conversation_id=conv_id,
    )
    _set_webhook_secret(db_url, slug, "secret")
    author = {
        "login": "reviewer[bot]",
        "avatar_url": "https://avatars.githubusercontent.com/in/42?v=4",
    }
    payload = {
        "action": action,
        "sender": {"login": "different-actor", "avatar_url": "https://example.com/actor.png"},
        "repository": {"full_name": "org/repo"},
        "pull_request": {"number": 41, "user": {"login": "pr-author"}},
        node_key: {"user": author, "body": "Review feedback", "state": "commented"},
    }
    body = json.dumps(payload).encode()
    with (
        patch("conversation_activity.broadcast_msg", new_callable=AsyncMock) as broadcast,
        patch.object(discord_notifier, "notify_conversation_activity", AsyncMock()) as mirror,
    ):
        response = test_client.post(
            f"/webhooks/github/{slug}",
            content=body,
            headers=_signed_headers("secret", body, event=event_type, delivery="author-delivery"),
        )
        assert response.status_code == 202
        broadcast.assert_awaited_once()
        assert broadcast.call_args.args[1].authorName == author["login"]
        assert broadcast.call_args.args[1].authorAvatar == author["avatar_url"]
        mirror.assert_awaited_once()
        assert mirror.call_args.kwargs["sender_name"] == author["login"]
        assert mirror.call_args.kwargs["sender_avatar_url"] == author["avatar_url"]
    response = test_client.get(
        f"/api/guilds/{slug}/conversations/{conv_id}/messages",
        headers={"Authorization": f"Bearer {make_auth_token(db_url)}"},
    )
    message = response.json()[0]
    assert message["authorName"] == author["login"]
    assert message["authorAvatar"] == author["avatar_url"]
    assert "Event actor: `different-actor`" in message["content"]


def test_ci_notify_broadcasts_conversation_and_task(client, monkeypatch):
    test_client, db_url = client
    slug = "g-activity-ci-notify"
    insert_guild(db_url, slug)
    conv_id = insert_conversation(db_url, slug)
    insert_task(db_url, slug, "t-feed-notify", conversation_id=conv_id)
    monkeypatch.setenv("PIONEER_CI_KEY", "feed-key")
    with patch("routes.webhooks.broadcast_msg", new_callable=AsyncMock) as broadcast:
        response = test_client.post(
            f"/guilds/{slug}/foreman/ci-notify",
            json={
                "repo": "org/repo",
                "workflow_name": "CI",
                "conclusion": "success",
                "task_id": "t-feed-notify",
            },
            headers={"Authorization": "Bearer feed-key"},
        )
    assert response.status_code == 202
    message = broadcast.call_args.args[1]
    assert message.conversationId == conv_id
    assert message.taskId == "t-feed-notify"
    assert message.source == "github"


async def test_task_lifecycle_notifications_share_conversation_thread(client, monkeypatch):
    _, db_url = client
    insert_guild(db_url, "g-activity-lifecycle")
    conv_id = insert_conversation(db_url, "g-activity-lifecycle")
    insert_task(db_url, "g-activity-lifecycle", "t-feed-lifecycle", conversation_id=conv_id)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    with (
        patch.object(discord_notifier, "notify_conversation_activity", AsyncMock()) as mirror,
        patch.object(discord_notifier, "archive_thread", AsyncMock()) as archive,
    ):
        await discord_notifier.notify_event(
            "task-complete", "Done", "Ready", task_id="t-feed-lifecycle", close=True
        )
        await discord_notifier.notify_existing_thread(
            "followup", "Follow-up", "Fix lint", task_id="t-feed-lifecycle"
        )
        await discord_notifier.notify_task_stream_event(
            "g-activity-lifecycle", "t-feed-lifecycle", "assigned", "Assigned", "Starting"
        )
        assert mirror.await_count == 3
        assert all(
            call.args[:2] == ("g-activity-lifecycle", conv_id) for call in mirror.call_args_list
        )
        archive.assert_not_awaited()


async def test_discord_stream_uses_conversation_without_opt_in(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    monkeypatch.delenv("DISCORD_STREAM_TASKS", raising=False)
    with (
        patch.object(
            discord_notifier, "_lookup_foreman_thread_for_user", AsyncMock(return_value="thread-42")
        ) as lookup,
        patch.object(discord_notifier, "_bot_request", AsyncMock()) as post,
        patch.object(discord_notifier, "_ensure_task_thread", AsyncMock()) as legacy,
    ):
        try:
            await discord_notifier.notify_task_stream(
                "guild", "t-conv-stream", "hello @everyone", conversation_id=42
            )
            await discord_notifier.flush_task_stream("t-conv-stream")
            lookup.assert_awaited_once_with("guild", None, conversation_id=42)
            legacy.assert_not_awaited()
            assert post.call_args.args[1] == "/channels/thread-42/messages"
            assert post.call_args.args[2]["allowed_mentions"] == {"parse": []}
            assert "t-conv-stream" in post.call_args.args[2]["content"]
        finally:
            await discord_notifier.flush_task_stream("t-conv-stream")


async def test_discord_activity_chunks_without_mentions_or_fallback(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    with (
        patch.object(
            discord_notifier, "_lookup_foreman_thread_for_user", AsyncMock(return_value="thread-ci")
        ) as lookup,
        patch.object(discord_notifier, "_bot_request", AsyncMock()) as post,
    ):
        await discord_notifier.notify_conversation_activity("guild", 42, "@everyone " + "x" * 4500)
        assert post.await_count == 3
        assert all(len(call.args[2]["content"]) <= 2000 for call in post.call_args_list)
        assert all(
            call.args[2]["allowed_mentions"] == {"parse": []} for call in post.call_args_list
        )
        lookup.return_value = None
        post.reset_mock()
        await discord_notifier.notify_conversation_activity("guild", 42, "secret report")
        post.assert_not_awaited()


@pytest.mark.parametrize(
    "avatar", ["https://avatars.githubusercontent.com/u/1", None, "http://bad"]
)
async def test_discord_activity_sender_avatar(monkeypatch, avatar):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    with (
        patch.object(
            discord_notifier, "_lookup_foreman_thread_for_user", AsyncMock(return_value="thread-ci")
        ),
        patch.object(discord_notifier, "_bot_request", AsyncMock()) as post,
    ):
        await discord_notifier.notify_conversation_activity(
            "guild", 42, "CI passed", sender_name="octocat", sender_avatar_url=avatar
        )
        message = post.call_args.args[2]
        assert message["allowed_mentions"] == {"parse": []}
        if avatar and avatar.startswith("https://"):
            assert message["embeds"] == [{"author": {"name": "octocat", "icon_url": avatar}}]
        else:
            assert "embeds" not in message


@pytest.mark.parametrize("task_count", [1, 3])
async def test_mixed_history_since_keeps_disjoint_ids_and_timestamp_ties(client, task_count):
    test_client, db_url = client
    slug = f"g-mixed-pages-{task_count}"
    insert_guild(db_url, slug)
    conv_id = insert_conversation(db_url, slug)
    task_ids = [f"t-mixed-pages-{task_count}-{i}" for i in range(task_count)]
    for task_id in task_ids:
        insert_task(db_url, slug, task_id, conversation_id=conv_id, state="done")
    timestamp = datetime(2026, 1, 1, tzinfo=UTC)
    expected = []
    async with database.AsyncSessionLocal() as db:
        guild_pk = (await db.exec(select(Guild.id).where(Guild.slug == slug))).one()
        # Each source exceeds the former page size, with ties across both sources.
        for i in range(120):
            # IDs are not chronological; both sources have large timestamp ties.
            created_at = timestamp + timedelta(seconds=(119 - i) // 60)
            log = TaskLog(task_id=task_ids[i % task_count], timestamp=created_at, line=f"Log {i}")
            message = Message(
                guild_id=guild_pk,
                conversation_id=conv_id,
                from_agent="user",
                content=f"Message {i}",
                message_type="chat",
                created_at=created_at,
            )
            db.add_all([log, message])
            await db.flush()
            expected.extend(
                [(created_at, 0, log.id, f"log:{log.id}"), (created_at, 1, message.id, message.id)]
            )
        await db.commit()
    expected_ids = [entry[3] for entry in sorted(expected)]
    url = f"/api/guilds/{slug}/conversations/{conv_id}/messages"
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    response = test_client.get(url, headers=headers)
    assert response.status_code == 200
    rows = response.json()
    assert [row["id"] for row in rows] == expected_ids
    assert all("ulid" not in row and "legacy_id" not in row for row in rows)
    assert all(isinstance(row["id"], str) for row in rows)
    recent = test_client.get(url, headers=headers, params={"since": timestamp.isoformat()}).json()
    assert [row["id"] for row in recent] == [
        entry[3] for entry in sorted(expected) if entry[0] > timestamp
    ]
    assert (
        test_client.get(url, headers=headers, params={"since": recent[-1]["created_at"]}).json()
        == []
    )


async def test_time_window_filters_hidden_and_legacy_rows_without_truncation(client):
    test_client, db_url = client
    slug = "g-bounded-log-pages"
    insert_guild(db_url, slug)
    conv_id = insert_conversation(db_url, slug)
    other_id = insert_conversation(db_url, slug)
    task_ids = ["t-bounded-a", "t-bounded-b"]
    for task_id in task_ids:
        insert_task(db_url, slug, task_id, conversation_id=conv_id)
    timestamp = datetime(2026, 1, 1, tzinfo=UTC)
    expected = []
    suppressed = []
    async with database.AsyncSessionLocal() as db:
        guild_pk = (await db.exec(select(Guild.id).where(Guild.slug == slug))).one()
        for task_id in task_ids:
            for i in range(130):
                log = TaskLog(
                    task_id=task_id,
                    timestamp=timestamp + timedelta(seconds=i // 10),
                    line=f"Visible {i}",
                    worker_id="w-bounded",
                )
                db.add(log)
                await db.flush()
                expected.append((log.timestamp, 0, log.id, f"log:{log.id}"))
            # A mirror in another conversation must not suppress a visible log.
            db.add(
                Message(
                    guild_id=guild_pk,
                    conversation_id=other_id,
                    task_id=task_id,
                    created_at=log.timestamp,
                    message_type="activity",
                    source="worker",
                    from_agent="w-bounded",
                    content="Other conversation",
                )
            )
            for i in range(120):
                at = timestamp + timedelta(seconds=200 + i)
                source = "worker" if i % 2 else "api"
                line = f"Artifact: report-{i}" if source == "api" else f"Raw {i}"
                message = Message(
                    guild_id=guild_pk,
                    conversation_id=conv_id,
                    task_id=task_id,
                    created_at=at,
                    message_type="activity",
                    source=source,
                    from_agent="w-bounded",
                    content=line,
                )
                db.add(message)
                await db.flush()
                expected.append((at, 1, message.id, message.id))
                # Worker mirrors ignore text and suppress every sender/time match;
                # API mirrors suppress only the exact Artifact line.
                duplicate = TaskLog(
                    task_id=task_id,
                    timestamp=at,
                    line=line,
                    agent_id="",
                    worker_id="w-bounded",
                )
                db.add(duplicate)
                await db.flush()
                suppressed.append(f"log:{duplicate.id}")
                extra = TaskLog(
                    task_id=task_id,
                    timestamp=at,
                    line="Different text",
                    worker_id="w-bounded",
                )
                db.add(extra)
                await db.flush()
                if source == "api":
                    expected.append((at, 0, extra.id, f"log:{extra.id}"))
                else:
                    suppressed.append(f"log:{extra.id}")
                db.add(
                    TaskLog(
                        task_id=task_id,
                        timestamp=at + timedelta(days=1),
                        line="Hidden",
                        level="debug",
                    )
                )
                db.add(
                    TaskLog(
                        task_id=task_id,
                        timestamp=at + timedelta(days=1),
                        line=" \t\n",
                    )
                )
        await db.commit()
    expected_ids = [entry[3] for entry in sorted(expected)]
    url = f"/api/guilds/{slug}/conversations/{conv_id}/messages"
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    response = test_client.get(url, headers=headers)
    assert response.status_code == 200
    assert [row["id"] for row in response.json()] == expected_ids
    since = timestamp + timedelta(seconds=250)
    recent = test_client.get(url, headers=headers, params={"since": since.isoformat()}).json()
    assert [row["id"] for row in recent] == [
        entry[3] for entry in sorted(expected) if entry[0] > since
    ]
    assert not set(suppressed).intersection(row["id"] for row in recent)


async def test_legacy_worker_messages_represent_logs_without_deleting_either(client):
    test_client, db_url = client
    slug = "g-legacy-worker"
    insert_guild(db_url, slug)
    conv_id = insert_conversation(db_url, slug)
    insert_task(db_url, slug, "t-legacy-worker", conversation_id=conv_id)
    timestamp = datetime(2026, 1, 1, tzinfo=UTC)
    async with database.AsyncSessionLocal() as db:
        guild_pk = (await db.exec(select(Guild.id).where(Guild.slug == slug))).one()
        log = TaskLog(
            task_id="t-legacy-worker",
            timestamp=timestamp,
            line="Raw log",
            agent_id="a-legacy",
            data='{"output":"raw"}',
            level="info",
        )
        legacy = Message(
            guild_id=guild_pk,
            conversation_id=conv_id,
            task_id="t-legacy-worker",
            from_agent="a-legacy",
            to_agent="user",
            content="Externalized legacy content",
            message_type="activity",
            source="worker",
            created_at=timestamp,
            meta=json.dumps({"detail": {"output": "legacy"}, "level": "info"}),
        )
        orphan = Message(
            guild_id=guild_pk,
            conversation_id=conv_id,
            from_agent="worker",
            content="Legacy without task",
            message_type="activity",
            source="worker",
            created_at=timestamp + timedelta(seconds=1),
        )
        unmatched = Message(
            guild_id=guild_pk,
            conversation_id=conv_id,
            task_id="t-legacy-worker",
            from_agent="a-legacy",
            content="Legacy without log",
            message_type="activity",
            source="worker",
            created_at=timestamp + timedelta(seconds=2),
        )
        # Same text at a different timestamp is a real repeated line, not a duplicate.
        repeated = TaskLog(
            task_id="t-legacy-worker",
            timestamp=timestamp + timedelta(seconds=3),
            line="Externalized legacy content",
            agent_id="a-legacy",
            level="info",
        )
        db.add_all([log, legacy, orphan, unmatched, repeated])
        await db.commit()
        expected_ids = [legacy.id, orphan.id, unmatched.id, f"log:{repeated.id}"]
    url = f"/api/guilds/{slug}/conversations/{conv_id}/messages"
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    rows = test_client.get(url, headers=headers).json()
    assert [row["id"] for row in rows] == expected_ids
    assert rows[0]["detail"] == {"output": "legacy"}
    assert [
        row["id"]
        for row in test_client.get(
            url, headers=headers, params={"since": timestamp.isoformat()}
        ).json()
    ] == expected_ids[1:]
    async with database.AsyncSessionLocal() as db:
        assert await db.get(TaskLog, log.id) is not None
        assert await db.get(Message, legacy.id) is not None


async def test_log_history_uses_primary_binding_and_filters_unsafe_or_orphan_logs(client):
    test_client, db_url = client
    slug, foreign_slug = "g-log-scope", "g-log-foreign"
    insert_guild(db_url, slug)
    insert_guild(db_url, foreign_slug)
    conv_id = insert_conversation(db_url, slug)
    secondary_id = insert_conversation(db_url, slug)
    other_id = insert_conversation(db_url, slug)
    foreign_id = insert_conversation(db_url, foreign_slug)
    insert_task(db_url, slug, "t-log-primary", conversation_id=conv_id, state="done")
    insert_task(db_url, slug, "t-log-other", conversation_id=other_id)
    insert_task(db_url, slug, "t-log-unlinked")
    insert_task(db_url, foreign_slug, "t-log-foreign")
    timestamp = datetime(2026, 1, 1, tzinfo=UTC)
    async with database.AsyncSessionLocal() as db:
        await db.execute(link_conversation_task(secondary_id, "t-log-primary"))
        # Even a primary cross-guild binding must not expose the foreign task.
        await db.execute(link_conversation_task(conv_id, "t-log-foreign"))
        levels = [None, "info", "thinking", "worker", "claude", "error", "warning"]
        for i, level in enumerate(levels):
            db.add(
                TaskLog(
                    task_id="t-log-primary",
                    timestamp=timestamp + timedelta(seconds=i),
                    line=f"Visible {level}",
                    worker_id="w-primary",
                    level=level,
                )
            )
        hidden = []
        for level in ["auth", "debug", "internal", ""]:
            hidden.append(
                TaskLog(
                    task_id="t-log-primary",
                    timestamp=timestamp,
                    line=f"Hidden {level}",
                    level=level,
                )
            )
        for task_id in ["t-log-other", "t-log-unlinked", "t-log-foreign", None]:
            hidden.append(TaskLog(task_id=task_id, timestamp=timestamp, line="Hidden"))
        hidden.append(TaskLog(task_id="t-log-primary", timestamp=timestamp, line=" \n\t"))
        db.add_all(hidden)
        await db.commit()
    url = f"/api/guilds/{slug}/conversations/{conv_id}/messages"
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    response = test_client.get(url, headers=headers)
    assert response.status_code == 200
    assert [row["level"] for row in response.json()] == levels
    assert all(row["from_agent"] == "w-primary" for row in response.json())
    assert (
        test_client.get(
            f"/api/guilds/{slug}/conversations/{secondary_id}/messages", headers=headers
        ).json()
        == []
    )
    assert (
        test_client.get(
            f"/api/guilds/{slug}/conversations/{foreign_id}/messages", headers=headers
        ).status_code
        == 404
    )


async def test_log_primary_binding_uses_created_at_then_conversation_id_even_if_archived(client):
    test_client, db_url = client
    slug = "g-log-binding-ties"
    insert_guild(db_url, slug)
    lower_id = insert_conversation(db_url, slug)
    higher_id = insert_conversation(db_url, slug)
    timestamp = datetime(2026, 1, 1, tzinfo=UTC)
    for task_id in ["t-binding-tie", "t-binding-earlier"]:
        insert_task(db_url, slug, task_id)
    async with database.AsyncSessionLocal() as db:
        db.add_all(
            [
                ConversationTask(
                    conversation_id=higher_id,
                    task_id="t-binding-tie",
                    created_at=timestamp,
                ),
                ConversationTask(
                    conversation_id=lower_id,
                    task_id="t-binding-tie",
                    created_at=timestamp,
                    archived_at=timestamp,
                ),
                ConversationTask(
                    conversation_id=lower_id,
                    task_id="t-binding-earlier",
                    created_at=timestamp,
                ),
                ConversationTask(
                    conversation_id=higher_id,
                    task_id="t-binding-earlier",
                    created_at=timestamp - timedelta(seconds=1),
                    archived_at=timestamp,
                ),
                TaskLog(task_id="t-binding-tie", timestamp=timestamp, line="Tie winner"),
                TaskLog(task_id="t-binding-earlier", timestamp=timestamp, line="Earlier winner"),
            ]
        )
        await db.commit()
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    for conv_id, expected in [(lower_id, "Tie winner"), (higher_id, "Earlier winner")]:
        rows = test_client.get(
            f"/api/guilds/{slug}/conversations/{conv_id}/messages", headers=headers
        ).json()
        assert [row["content"] for row in rows] == [expected]


@pytest.mark.parametrize("task_id", ["t-ingest-foreign", "t-ingest-missing"])
async def test_terminal_output_rejects_foreign_or_unknown_tasks_before_storage(client, task_id):
    _, db_url = client
    slug = f"g-ingest-{task_id}"
    insert_guild(db_url, slug)
    if task_id == "t-ingest-foreign":
        insert_guild(db_url, "g-ingest-foreign-owner")
        insert_task(db_url, "g-ingest-foreign-owner", task_id)
    with (
        patch("ws_handlers.externalize_images", new_callable=AsyncMock) as externalize,
        patch("ws_handlers.broadcast_msg", new_callable=AsyncMock) as terminal,
        patch("conversation_activity.broadcast_msg", new_callable=AsyncMock) as chat,
        patch.object(discord_notifier, "notify_task_stream", new_callable=AsyncMock) as stream,
    ):
        async with database.AsyncSessionLocal() as db:
            guild_pk = (await db.exec(select(Guild.id).where(Guild.slug == slug))).one()
            ctx = WSContext(websocket=AsyncMock(), db=db, guild_id=slug, guild_pk=guild_pk)
            await handle_terminal_output(ctx, TerminalOutputMsg(taskId=task_id, line="Injected"))
            assert not (await db.exec(select(TaskLog).where(TaskLog.task_id == task_id))).all()
        externalize.assert_not_awaited()
        terminal.assert_not_awaited()
        chat.assert_not_awaited()
        stream.assert_not_awaited()


async def test_worker_logs_remain_searchable_and_preserve_participants_without_touching_activity(
    client,
):
    test_client, db_url = client
    slug = "g-log-discovery"
    insert_guild(db_url, slug)
    conv_id = insert_conversation(db_url, slug)
    secondary_id = insert_conversation(db_url, slug)
    insert_task(db_url, slug, "t-log-discovery", conversation_id=conv_id)
    with (
        patch("conversation_activity.broadcast_msg", new_callable=AsyncMock),
        patch.object(discord_notifier, "notify_task_stream", new_callable=AsyncMock),
    ):
        async with database.AsyncSessionLocal() as db:
            guild_pk = (await db.exec(select(Guild.id).where(Guild.slug == slug))).one()
            await db.execute(link_conversation_task(secondary_id, "t-log-discovery"))
            before = (await db.get(Conversation, conv_id)).updated_at
            binding_before = (
                (
                    await db.exec(
                        select(ConversationTask).where(ConversationTask.conversation_id == conv_id)
                    )
                )
                .one()
                .last_message_at
            )
            ctx = WSContext(websocket=AsyncMock(), db=db, guild_id=slug, guild_pk=guild_pk)
            await handle_terminal_output(
                ctx,
                TerminalOutputMsg(
                    taskId="t-log-discovery",
                    workerId="w-search",
                    line="Deployments failing",
                    level="info",
                ),
            )
            await handle_terminal_output(
                ctx,
                TerminalOutputMsg(
                    taskId="t-log-discovery",
                    workerId="w-secret",
                    line="Confidential password",
                    level="auth",
                ),
            )
            assert (await db.get(Conversation, conv_id)).updated_at == before
            assert (
                await db.exec(
                    select(ConversationTask).where(ConversationTask.conversation_id == conv_id)
                )
            ).one().last_message_at == binding_before
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    url = f"/api/guilds/{slug}/conversations"
    response = test_client.get(url, params={"q": "deployment fail"}, headers=headers)
    assert response.status_code == 200
    assert [row["id"] for row in response.json()] == [conv_id]
    assert response.json()[0]["participants"] == ["w-search"]
    for query in ["confidential", "deploym", "the"]:
        assert test_client.get(url, params={"q": query}, headers=headers).json() == []
