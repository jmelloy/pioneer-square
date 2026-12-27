"""Tests for POST /api/guilds/{guild_id}/conversations/{conversation_id}/messages (#1297).

Covers authorization (guild membership + conversation ownership), Message
persistence, the WebSocket broadcast, and the Foreman trigger this endpoint
dispatches — the "user comments inside a conversation are treated as
followups" pattern from Epic #1271.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from foreman import triggers  # noqa: E402
from helpers import (  # noqa: E402
    _sync_session,
    insert_conversation,
    insert_guild,
    insert_member,
    insert_task,
    make_auth_token,
)
from models import Conversation, Message, TaskLog, User  # noqa: E402
from routes import conversations as conversations_route  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlmodel import col  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_rate_limit():
    """Tests share the default ``gh-user-test`` user id, so the module-level
    rate-limit state (#1311) must not leak between tests in this file."""
    conversations_route._recent_message_times.clear()
    yield
    conversations_route._recent_message_times.clear()


def _url(guild_id: str, conversation_id: int) -> str:
    return f"/api/guilds/{guild_id}/conversations/{conversation_id}/messages"


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------


def test_requires_auth(client):
    test_client, db_url = client
    insert_guild(db_url, "g-cm-auth")
    conv_id = insert_conversation(db_url, "g-cm-auth", user_id="gh-user-test")

    resp = test_client.post(_url("g-cm-auth", conv_id), json={"content": "hi"})

    assert resp.status_code == 401


def test_guild_not_found(client):
    test_client, db_url = client
    token = make_auth_token(db_url)

    resp = test_client.post(
        _url("doesnotexist", 1),
        json={"content": "hi"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert resp.status_code == 404


def test_requires_guild_membership(client):
    test_client, db_url = client
    insert_guild(db_url, "g-cm-member", owner_user_id="owner-x")
    conv_id = insert_conversation(db_url, "g-cm-member", user_id="owner-x")
    token = make_auth_token(db_url, user_id="not-a-member", username="outsider")

    resp = test_client.post(
        _url("g-cm-member", conv_id),
        json={"content": "hi"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert resp.status_code == 403


def test_conversation_not_found(client):
    test_client, db_url = client
    insert_guild(db_url, "g-cm-missing")
    token = make_auth_token(db_url)

    resp = test_client.post(
        _url("g-cm-missing", 999999),
        json={"content": "hi"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert resp.status_code == 404


def test_rejects_non_owner(client):
    """A guild member who does not own the conversation cannot post into it."""
    test_client, db_url = client
    insert_guild(db_url, "g-cm-owner", owner_user_id="owner-a")
    insert_member(db_url, "g-cm-owner", "user-b", role="member")
    conv_id = insert_conversation(db_url, "g-cm-owner", user_id="owner-a")
    token_b = make_auth_token(db_url, user_id="user-b", username="userb")

    with patch.object(triggers, "trigger_foreman", new=AsyncMock()):
        resp = test_client.post(
            _url("g-cm-owner", conv_id),
            json={"content": "hi"},
            headers={"Authorization": f"Bearer {token_b}"},
        )

    assert resp.status_code == 403


def test_allows_posting_to_unowned_conversation(client):
    """A Conversation with no user_id (system-owned) has no single owner to enforce."""
    test_client, db_url = client
    guild_id = "g-cm-unowned"
    insert_guild(db_url, guild_id, owner_user_id="owner-c")
    insert_member(db_url, guild_id, "user-d", role="member")
    conv_id = insert_conversation(db_url, guild_id, user_id=None)
    token = make_auth_token(db_url, user_id="user-d", username="userd")

    with patch.object(triggers, "trigger_foreman", new=AsyncMock()):
        resp = test_client.post(
            _url(guild_id, conv_id),
            json={"content": "hi"},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert resp.status_code == 200


def test_rejects_empty_content(client):
    test_client, db_url = client
    insert_guild(db_url, "g-cm-empty")
    conv_id = insert_conversation(db_url, "g-cm-empty", user_id="gh-user-test")
    token = make_auth_token(db_url)

    resp = test_client.post(
        _url("g-cm-empty", conv_id),
        json={"content": "   "},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Persistence + Foreman trigger
# ---------------------------------------------------------------------------


def test_persists_message_and_triggers_foreman(client):
    test_client, db_url = client
    guild_id = "g-cm-ok"
    insert_guild(db_url, guild_id)
    conv_id = insert_conversation(db_url, guild_id, user_id="gh-user-test")
    token = make_auth_token(db_url)

    triggered: list[tuple[str, str, str, dict]] = []

    async def fake_trigger(guild_id_arg, event, message, **kwargs):
        triggered.append((guild_id_arg, event, message, kwargs))

    with (
        patch.object(triggers, "trigger_foreman", new=fake_trigger),
        patch.object(
            conversations_route.discord_notifier, "notify_foreman_chat", new=AsyncMock()
        ) as mirror,
    ):
        resp = test_client.post(
            _url(guild_id, conv_id),
            json={"content": "please continue the task"},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["conversationId"] == conv_id
    assert body["content"] == "please continue the task"
    assert body["id"] is not None
    mirror.assert_awaited_once_with(
        guild_id, "**User:** please continue the task", conversation_id=conv_id
    )

    with _sync_session(db_url) as session:
        row = session.execute(
            select(Message).where(col(Message.conversation_id) == conv_id)
        ).scalar_one()
    assert row.from_agent == "user"
    assert row.to_agent == "foreman"
    assert row.content == "please continue the task"
    assert row.user_id == "gh-user-test"
    assert row.source == "api"
    assert row.message_type == "chat"

    list_resp = test_client.get(
        _url(guild_id, conv_id),
        headers={"Authorization": f"Bearer {token}"},
    )
    assert list_resp.status_code == 200
    assert list_resp.json()["messages"][0]["conversationId"] == conv_id

    assert len(triggered) == 1
    guild_id_arg, event, message, kwargs = triggered[0]
    assert guild_id_arg == guild_id
    assert event == "conversation-message"
    assert kwargs["conversation_id"] == conv_id
    assert kwargs["user_id"] == "gh-user-test"
    assert str(conv_id) in message
    assert "please continue the task" in message


def test_trims_and_rejects_whitespace_only_content_without_persisting(client):
    test_client, db_url = client
    guild_id = "g-cm-trim"
    insert_guild(db_url, guild_id)
    conv_id = insert_conversation(db_url, guild_id, user_id="gh-user-test")
    token = make_auth_token(db_url)

    with patch.object(triggers, "trigger_foreman", new=AsyncMock()) as mock_trigger:
        resp = test_client.post(
            _url(guild_id, conv_id),
            json={"content": "\n\t  "},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert resp.status_code == 400
    mock_trigger.assert_not_called()
    with _sync_session(db_url) as session:
        count = (
            session.execute(select(Message).where(col(Message.conversation_id) == conv_id))
            .scalars()
            .all()
        )
    assert count == []


# ---------------------------------------------------------------------------
# Rate limiting (#1311)
# ---------------------------------------------------------------------------


def test_rate_limits_rapid_posting(client):
    test_client, db_url = client
    guild_id = "g-cm-rate"
    insert_guild(db_url, guild_id)
    conv_id = insert_conversation(db_url, guild_id, user_id="gh-user-test")
    token = make_auth_token(db_url)

    with patch.object(triggers, "trigger_foreman", new=AsyncMock()):
        for _ in range(conversations_route._RATE_LIMIT_MAX_MESSAGES):
            resp = test_client.post(
                _url(guild_id, conv_id),
                json={"content": "hi"},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 200

        resp = test_client.post(
            _url(guild_id, conv_id),
            json={"content": "one too many"},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert resp.status_code == 429


# ---------------------------------------------------------------------------
# WebSocket broadcast
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("avatar_url", ["https://avatars.githubusercontent.com/u/42?v=4", None])
def test_broadcasts_to_websocket(client, avatar_url):
    test_client, db_url = client
    guild_id = "g-cm-ws"
    insert_guild(db_url, guild_id)
    conv_id = insert_conversation(db_url, guild_id, user_id="gh-user-test")
    token = make_auth_token(db_url)
    with _sync_session(db_url) as session:
        user = session.get(User, "gh-user-test")
        user.github_id = "42"
        user.display_name = "Octocat"
        user.avatar_url = avatar_url
        session.add(user)
        session.commit()

    with patch.object(triggers, "trigger_foreman", new=AsyncMock()):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws:
            resp = test_client.post(
                _url(guild_id, conv_id),
                json={"content": "broadcast me"},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 200
            data = ws.receive_json()

    assert data["type"] == "chat"
    assert data["content"] == "broadcast me"
    assert data["from"] == "user"
    assert data["to"] == "foreman"
    assert data["userId"] == "gh-user-test"
    history = test_client.get(_url(guild_id, conv_id), headers={"Authorization": f"Bearer {token}"})
    assert history.status_code == 200
    for message in (data, resp.json(), history.json()["messages"][0]):
        assert message["authorName"] == "Octocat"
        assert message["authorAvatar"] == "https://avatars.githubusercontent.com/u/42?v=4"


def test_history_resolves_incomplete_authors(client, monkeypatch):
    monkeypatch.setattr("message_authors.FRONTEND_URL", "https://pioneer.example/")
    api, db_url = client
    guild_id = "g-cm-authors"
    insert_guild(db_url, guild_id)
    conv_id = insert_conversation(db_url, guild_id, user_id="gh-user-test")
    insert_task(db_url, guild_id, "t-cm-authors", conversation_id=conv_id)
    token = make_auth_token(db_url)
    github_avatar = "https://avatars.githubusercontent.com/u/42?v=4"
    cases = [
        ("user", "web", "gh-user-test", {}, "Octocat", github_avatar),
        ("user", "api", "gh-user-test", {"authorName": "Saved name"}, "Saved name", github_avatar),
        ("user", "web", "gh-user-test", {"authorAvatar": "saved.png"}, "Octocat", "saved.png"),
        ("user", "web", None, {}, "USER", None),
        ("user", "web", "missing-user", {}, "USER", None),
        ("foreman", "web", None, {}, "FOREMAN", "https://pioneer.example/assets/foreman.jpg"),
        ("system", "web", None, {}, "SYS", None),
        ("a-legacy", "worker", None, {}, "WORKER · a-legacy", None),
        ("other", "web", None, {}, "OTHER", None),
        (None, "web", None, {}, "UNKNOWN", None),
        (
            "github",
            "github",
            None,
            {"authorName": "Reviewer", "authorAvatar": "bot.png"},
            "Reviewer",
            "bot.png",
        ),
        ("user", "discord", "gh-user-test", {"authorName": "Discord name"}, "Discord name", None),
        (
            "user",
            "discord",
            None,
            {"authorName": "Discord name", "authorAvatar": "discord.png"},
            "Discord name",
            "discord.png",
        ),
    ]
    now = datetime.now(UTC)
    with _sync_session(db_url) as db:
        user = db.get(User, "gh-user-test")
        user.github_id = "42"
        user.display_name = "Octocat"
        user.avatar_url = None
        guild_pk = db.get(Conversation, conv_id).guild_id
        for index, (sender, source, user_id, meta, _, _) in enumerate(cases):
            db.add(
                Message(
                    guild_id=guild_pk,
                    conversation_id=conv_id,
                    from_agent=sender,
                    source=source,
                    user_id=user_id,
                    meta=json.dumps(meta),
                    content=str(index),
                    message_type="chat",
                    created_at=now,
                )
            )
        for agent_id, worker_id, line in [
            ("a-log", "w-log", "agent log"),
            (None, "w-log", "worker log"),
            (None, None, "anonymous log"),
        ]:
            db.add(
                TaskLog(
                    task_id="t-cm-authors",
                    timestamp=now,
                    line=line,
                    agent_id=agent_id,
                    worker_id=worker_id,
                )
            )
        db.commit()

    response = api.get(_url(guild_id, conv_id), headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    messages = {message["content"]: message for message in response.json()["messages"]}
    for index, (*_, name, avatar) in enumerate(cases):
        assert messages[str(index)]["authorName"] == name
        assert messages[str(index)]["authorAvatar"] == avatar
    for line, sender in [
        ("agent log", "a-log"),
        ("worker log", "w-log"),
        ("anonymous log", "worker"),
    ]:
        assert messages[line]["authorName"] == f"WORKER · {sender}"
        assert messages[line]["authorAvatar"] is None


# ---------------------------------------------------------------------------
# Reactivation (audit B1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["archived", "closed"])
def test_post_reactivates_inactive_conversation(client, status):
    test_client, db_url = client
    guild_id = f"g-cm-react-{status}"
    insert_guild(db_url, guild_id)
    conv_id = insert_conversation(db_url, guild_id, user_id="gh-user-test")
    with _sync_session(db_url) as session:
        conv = session.get(Conversation, conv_id)
        conv.status = status
        session.add(conv)
        session.commit()
    token = make_auth_token(db_url)

    with patch.object(triggers, "trigger_foreman", new=AsyncMock()):
        resp = test_client.post(
            _url(guild_id, conv_id),
            json={"content": "back again"},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert resp.status_code == 200
    with _sync_session(db_url) as session:
        assert session.get(Conversation, conv_id).status == "active"


def test_post_leaves_active_conversation_active(client):
    test_client, db_url = client
    guild_id = "g-cm-react-active"
    insert_guild(db_url, guild_id)
    conv_id = insert_conversation(db_url, guild_id, user_id="gh-user-test")
    token = make_auth_token(db_url)

    with patch.object(triggers, "trigger_foreman", new=AsyncMock()):
        resp = test_client.post(
            _url(guild_id, conv_id),
            json={"content": "hello"},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert resp.status_code == 200
    with _sync_session(db_url) as session:
        assert session.get(Conversation, conv_id).status == "active"
