"""Integration tests for the Discord slash command interaction endpoint.

Tests use mocked Ed25519 keys — no real Discord credentials are needed.
HTTP endpoint tests rely on the conftest ``client`` fixture (postgres-test DB).
Pure-unit tests run without any DB.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _generate_keypair():
    """Return (private_key, public_key_hex)."""
    priv = Ed25519PrivateKey.generate()
    pub_bytes = priv.public_key().public_bytes_raw()
    return priv, pub_bytes.hex()


def _sign(private_key, timestamp: str, body: bytes) -> str:
    """Hex Ed25519 signature of timestamp||body."""
    return private_key.sign(timestamp.encode() + body).hex()


@pytest.fixture(autouse=True)
def _stub_link_task_context():
    """These tests mock the whole DB session; link_task_context needs a real one
    (covered in test_conversation_routing_regressions)."""
    with patch("routes.discord.link_task_context", AsyncMock()):
        yield


@pytest.fixture()
def keypair():
    return _generate_keypair()


def _post_signed(c, priv, body: dict, timestamp: str = "1234567890"):
    raw = json.dumps(body).encode()
    sig = _sign(priv, timestamp, raw)
    return c.post(
        "/discord/interactions",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Signature-Ed25519": sig,
            "X-Signature-Timestamp": timestamp,
        },
    )


# ---------------------------------------------------------------------------
# Signature verification (pure unit)
# ---------------------------------------------------------------------------


def test_verify_signature_correct():
    from routes.discord import _verify_signature

    priv, pub_hex = _generate_keypair()
    body = b'{"type":1}'
    ts = "1700000000"
    sig = _sign(priv, ts, body)
    assert _verify_signature(pub_hex, sig, ts, body) is True


def test_verify_signature_tampered_body():
    from routes.discord import _verify_signature

    priv, pub_hex = _generate_keypair()
    body = b'{"type":1}'
    ts = "1700000000"
    sig = _sign(priv, ts, body)
    assert _verify_signature(pub_hex, sig, ts, b'{"type":2}') is False


def test_verify_signature_wrong_key():
    from routes.discord import _verify_signature

    priv, _ = _generate_keypair()
    _, other_pub = _generate_keypair()
    body = b'{"type":1}'
    ts = "1700000000"
    sig = _sign(priv, ts, body)
    assert _verify_signature(other_pub, sig, ts, body) is False


# ---------------------------------------------------------------------------
# URL parsers (pure unit)
# ---------------------------------------------------------------------------


def test_parse_issue_url_valid():
    from routes.discord import _parse_issue_url

    assert _parse_issue_url("https://github.com/my-org/my-repo/issues/42") == (
        "my-org/my-repo",
        42,
    )


def test_parse_issue_url_invalid():
    from routes.discord import _parse_issue_url

    assert _parse_issue_url("https://github.com/org/repo/pull/1") is None
    assert _parse_issue_url("not-a-url") is None


def test_parse_pr_url_valid():
    from routes.discord import _parse_pr_url

    assert _parse_pr_url("https://github.com/org/repo/pull/99") == ("org/repo", 99)


def test_parse_pr_url_invalid():
    from routes.discord import _parse_pr_url

    assert _parse_pr_url("https://github.com/org/repo/issues/1") is None


# ---------------------------------------------------------------------------
# Authorization (pure unit)
# ---------------------------------------------------------------------------


def test_is_authorized_no_restriction():
    """Empty DISCORD_ALLOWED_ROLE_IDS → allow all."""
    from routes.discord import _is_authorized

    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("DISCORD_ALLOWED_ROLE_IDS", None)
        assert _is_authorized({"member": {"roles": []}}) is True
        assert _is_authorized({}) is True


def test_is_authorized_matching_role(monkeypatch):
    monkeypatch.setenv("DISCORD_ALLOWED_ROLE_IDS", "role-a,role-b")
    from routes.discord import _is_authorized

    assert _is_authorized({"member": {"roles": ["role-b", "role-c"]}}) is True


def test_is_authorized_no_matching_role(monkeypatch):
    monkeypatch.setenv("DISCORD_ALLOWED_ROLE_IDS", "role-a,role-b")
    from routes.discord import _is_authorized

    assert _is_authorized({"member": {"roles": ["role-x"]}}) is False


def test_is_authorized_dm_denied_when_roles_required(monkeypatch):
    """DM interaction (no member) is denied when role restrictions are set."""
    monkeypatch.setenv("DISCORD_ALLOWED_ROLE_IDS", "some-role")
    from routes.discord import _is_authorized

    assert _is_authorized({}) is False


# ---------------------------------------------------------------------------
# HTTP endpoint tests (use conftest client with real DB)
# ---------------------------------------------------------------------------


def test_invalid_signature_returns_401(client, keypair, monkeypatch):
    """A wrong signature must return HTTP 401."""
    c, _ = client
    priv, pub_hex = keypair
    monkeypatch.setenv("DISCORD_PUBLIC_KEY", pub_hex)
    body = json.dumps({"type": 1}).encode()
    resp = c.post(
        "/discord/interactions",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Signature-Ed25519": "deadbeef" * 8,
            "X-Signature-Timestamp": "1234567890",
        },
    )
    assert resp.status_code == 401


def test_missing_signature_headers_returns_401(client, keypair, monkeypatch):
    """Missing signature headers → HTTP 401."""
    c, _ = client
    _, pub_hex = keypair
    monkeypatch.setenv("DISCORD_PUBLIC_KEY", pub_hex)
    body = json.dumps({"type": 1}).encode()
    resp = c.post("/discord/interactions", content=body)
    assert resp.status_code == 401


def test_valid_ping_returns_pong(client, keypair, monkeypatch):
    """Type-1 PING with a valid signature → type-1 PONG."""
    c, _ = client
    priv, pub_hex = keypair
    monkeypatch.setenv("DISCORD_PUBLIC_KEY", pub_hex)
    resp = _post_signed(c, priv, {"type": 1})
    assert resp.status_code == 200
    assert resp.json() == {"type": 1}


def test_no_public_key_returns_401(client, monkeypatch):
    """When DISCORD_PUBLIC_KEY is absent, all requests are rejected with 401."""
    c, _ = client
    monkeypatch.delenv("DISCORD_PUBLIC_KEY", raising=False)
    body = json.dumps({"type": 1}).encode()
    resp = c.post(
        "/discord/interactions", content=body, headers={"Content-Type": "application/json"}
    )
    assert resp.status_code == 401


def test_unauthorized_user_gets_ephemeral_denied(client, keypair, monkeypatch):
    """User without an allowed role receives ephemeral 'not authorized' message."""
    c, _ = client
    priv, pub_hex = keypair
    monkeypatch.setenv("DISCORD_PUBLIC_KEY", pub_hex)
    monkeypatch.setenv("DISCORD_ALLOWED_ROLE_IDS", "allowed-role-1,allowed-role-2")
    interaction = {
        "type": 2,
        "token": "tok",
        "data": {
            "name": "ps",
            "type": 1,
            "options": [{"name": "status", "type": 1, "options": []}],
        },
        "member": {"roles": ["some-other-role"]},
    }
    resp = _post_signed(c, priv, interaction)
    assert resp.status_code == 200
    data = resp.json()
    assert data["type"] == 4
    assert data["data"]["flags"] == 64
    assert "not authorized" in data["data"]["content"].lower()


def test_authorized_user_gets_deferred_ack(client, keypair, monkeypatch):
    """User with an allowed role gets a deferred ephemeral ack (type 5)."""
    c, _ = client
    priv, pub_hex = keypair
    monkeypatch.setenv("DISCORD_PUBLIC_KEY", pub_hex)
    monkeypatch.setenv("DISCORD_ALLOWED_ROLE_IDS", "allowed-role")
    interaction = {
        "type": 2,
        "token": "tok",
        "data": {
            "name": "ps",
            "type": 1,
            "options": [{"name": "status", "type": 1, "options": []}],
        },
        "member": {"roles": ["allowed-role"]},
    }
    with patch("routes.discord._dispatch_command", new=AsyncMock()):
        resp = _post_signed(c, priv, interaction)
    assert resp.status_code == 200
    data = resp.json()
    assert data["type"] == 5
    assert data["data"]["flags"] == 64


def test_no_roles_configured_allows_everyone(client, keypair, monkeypatch):
    """No DISCORD_ALLOWED_ROLE_IDS → anyone is allowed (deferred ack)."""
    c, _ = client
    priv, pub_hex = keypair
    monkeypatch.setenv("DISCORD_PUBLIC_KEY", pub_hex)
    monkeypatch.delenv("DISCORD_ALLOWED_ROLE_IDS", raising=False)
    interaction = {
        "type": 2,
        "token": "tok",
        "data": {
            "name": "ps",
            "type": 1,
            "options": [{"name": "status", "type": 1, "options": []}],
        },
        "member": {"roles": []},
    }
    with patch("routes.discord._dispatch_command", new=AsyncMock()):
        resp = _post_signed(c, priv, interaction)
    assert resp.status_code == 200
    assert resp.json()["type"] == 5


# ---------------------------------------------------------------------------
# _cmd_* unit tests — all DB calls mocked
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cmd_status_sends_embed(monkeypatch):
    """_cmd_status sends an embed with worker and task summary."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    guild = MagicMock()
    guild.id = 1

    w_online = MagicMock()
    w_online.state = "online"
    w_idle = MagicMock()
    w_idle.state = "idle"

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(
        side_effect=[
            MagicMock(one_or_none=MagicMock(return_value=guild)),
            MagicMock(all=MagicMock(return_value=[w_online, w_idle])),
            MagicMock(all=MagicMock(return_value=[])),
        ]
    )

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
    ):
        from routes.discord import _cmd_status

        await _cmd_status("tok-123", "test-guild")

    assert sent
    assert sent[0]["embeds"][0]["title"] == "Pioneer Square Status"


@pytest.mark.asyncio
async def test_cmd_workers_sends_embed(monkeypatch):
    """_cmd_workers lists all workers in an embed."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    guild = MagicMock()
    guild.id = 2

    row = MagicMock()
    row.id = "w-abc123"
    row.state = "online"
    row.repos = '["org/repo"]'
    row.name = "my-worker"
    row.org = None
    row.agent_count = 2

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(
        side_effect=[
            MagicMock(one_or_none=MagicMock(return_value=guild)),
            MagicMock(all=MagicMock(return_value=[row])),
        ]
    )

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
    ):
        from routes.discord import _cmd_workers

        await _cmd_workers("tok-w", "test-guild")

    assert sent
    assert "Workers" in sent[0]["embeds"][0]["title"]


@pytest.mark.asyncio
async def test_cmd_pickup_creates_task_and_broadcasts(monkeypatch):
    """_cmd_pickup creates a Task row and broadcasts TaskCreatedMsg."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    guild = MagicMock()
    guild.id = 7

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(return_value=MagicMock(one_or_none=MagicMock(return_value=guild)))
    mock_db.add = MagicMock()
    mock_db.commit = AsyncMock()

    sent = []
    broadcast_calls = []

    async def fake_patch(path, payload):
        sent.append(payload)

    async def fake_broadcast(guild_slug, msg):
        broadcast_calls.append((guild_slug, msg))

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
        patch("routes.discord.broadcast_msg", new=fake_broadcast),
    ):
        from routes.discord import _cmd_pickup

        await _cmd_pickup({"token": "tok-p"}, "test-guild", "https://github.com/org/repo/issues/10")

    assert mock_db.add.called
    assert mock_db.commit.called
    assert broadcast_calls
    assert sent
    assert "10" in sent[0]["embeds"][0]["title"]


@pytest.mark.asyncio
async def test_cmd_pickup_no_linked_account_leaves_conversation_unset(monkeypatch):
    """/ps pickup from an unlinked Discord account leaves user_id/conversation_id null (#1300)."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    guild = MagicMock()
    guild.id = 7

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(
        side_effect=[
            MagicMock(one_or_none=MagicMock(return_value=guild)),
            MagicMock(one_or_none=MagicMock(return_value=None)),
        ]
    )
    mock_db.add = MagicMock()
    mock_db.commit = AsyncMock()

    async def fake_patch(path, payload):
        pass

    async def fake_broadcast(guild_slug, msg):
        pass

    interaction = {
        "token": "tok-p",
        "member": {"user": {"id": "d-999", "username": "unlinked"}},
    }

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
        patch("routes.discord.broadcast_msg", new=fake_broadcast),
    ):
        from routes.discord import _cmd_pickup

        await _cmd_pickup(interaction, "test-guild", "https://github.com/org/repo/issues/12")

    added_task = mock_db.add.call_args[0][0]
    assert added_task.user_id is None
    assert mock_db.add.call_count == 1  # no ConversationTask link


@pytest.mark.asyncio
async def test_cmd_pickup_linked_account_stamps_conversation_id(monkeypatch):
    """/ps pickup from a linked Discord account resolves a conversation for the task (#1300)."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    guild = MagicMock()
    guild.id = 7

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(
        side_effect=[
            MagicMock(one_or_none=MagicMock(return_value=guild)),
            MagicMock(one_or_none=MagicMock(return_value="u-123")),
        ]
    )
    mock_db.add = MagicMock()
    mock_db.commit = AsyncMock()

    async def fake_patch(path, payload):
        pass

    broadcasts = []

    async def fake_broadcast(guild_slug, msg):
        broadcasts.append(msg)

    async def fake_resolve_conversation_id(db, guild_pk, **kwargs):
        assert kwargs.get("user_id") == "u-123"
        return 42

    interaction = {
        "token": "tok-p",
        "member": {"user": {"id": "d-1", "username": "alice"}},
    }

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
        patch("routes.discord.broadcast_msg", new=fake_broadcast),
        patch("routes.discord.resolve_conversation_id", new=fake_resolve_conversation_id),
    ):
        from routes.discord import _cmd_pickup

        await _cmd_pickup(interaction, "test-guild", "https://github.com/org/repo/issues/13")

    added_task, link = (c.args[0] for c in mock_db.add.call_args_list)
    assert added_task.user_id == "u-123"
    assert (link.conversation_id, link.task_id) == (42, added_task.id)
    assert broadcasts[0].conversationId == 42


@pytest.mark.asyncio
async def test_cmd_pickup_invalid_url_sends_error(monkeypatch):
    """_cmd_pickup rejects invalid issue URLs without touching the DB."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    with patch("discord_notifier.patch", new=fake_patch):
        from routes.discord import _cmd_pickup

        await _cmd_pickup({"token": "tok-bad"}, "test-guild", "not-a-url")

    assert sent
    assert "Invalid" in sent[0]["content"]


@pytest.mark.asyncio
async def test_cmd_review_creates_task(monkeypatch):
    """_cmd_review creates a review-phase Task row."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    guild = MagicMock()
    guild.id = 5

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(return_value=MagicMock(one_or_none=MagicMock(return_value=guild)))
    mock_db.add = MagicMock()
    mock_db.commit = AsyncMock()

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    async def fake_broadcast(guild_slug, msg):
        pass

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
        patch("routes.discord.broadcast_msg", new=fake_broadcast),
    ):
        from routes.discord import _cmd_review

        await _cmd_review({"token": "tok-r"}, "test-guild", "https://github.com/org/repo/pull/99")

    assert mock_db.add.called
    added_task = mock_db.add.call_args[0][0]
    assert added_task.phase == "review"
    assert added_task.pr_number == 99
    assert added_task.user_id is None
    assert mock_db.add.call_count == 1  # no ConversationTask link
    assert sent
    assert "99" in sent[0]["embeds"][0]["title"]


@pytest.mark.asyncio
async def test_cmd_review_linked_account_stamps_conversation_id(monkeypatch):
    """/ps review from a linked Discord account resolves a conversation for the task (#1300)."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    guild = MagicMock()
    guild.id = 5

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(
        side_effect=[
            MagicMock(one_or_none=MagicMock(return_value=guild)),
            MagicMock(one_or_none=MagicMock(return_value="u-456")),
        ]
    )
    mock_db.add = MagicMock()
    mock_db.commit = AsyncMock()

    async def fake_patch(path, payload):
        pass

    broadcasts = []

    async def fake_broadcast(guild_slug, msg):
        broadcasts.append(msg)

    async def fake_resolve_conversation_id(db, guild_pk, **kwargs):
        assert kwargs.get("user_id") == "u-456"
        return 77

    interaction = {
        "token": "tok-r",
        "member": {"user": {"id": "d-2", "username": "bob"}},
    }

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
        patch("routes.discord.broadcast_msg", new=fake_broadcast),
        patch("routes.discord.resolve_conversation_id", new=fake_resolve_conversation_id),
    ):
        from routes.discord import _cmd_review

        await _cmd_review(interaction, "test-guild", "https://github.com/org/repo/pull/100")

    added_task, link = (c.args[0] for c in mock_db.add.call_args_list)
    assert added_task.user_id == "u-456"
    assert (link.conversation_id, link.task_id) == (77, added_task.id)
    assert broadcasts[0].conversationId == 77


@pytest.mark.asyncio
async def test_cmd_cancel_cancels_task(monkeypatch):
    """_cmd_cancel sets task state to cancelled and broadcasts."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    guild = MagicMock()
    guild.id = 3

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(
        side_effect=[
            MagicMock(one_or_none=MagicMock(return_value=guild)),
            MagicMock(
                one_or_none=MagicMock(
                    return_value=MagicMock(
                        worker_id="w-worker1",
                        state="working",
                        issue_repo="org/repo",
                        issue_number=1,
                        phase="execute",
                    )
                )
            ),
            MagicMock(),
        ]
    )
    mock_db.commit = AsyncMock()

    sent = []
    broadcast_calls = []

    async def fake_patch(path, payload):
        sent.append(payload)

    async def fake_broadcast(guild_slug, msg):
        broadcast_calls.append((guild_slug, msg))

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
        patch("routes.discord.broadcast_msg", new=fake_broadcast),
        patch("routes.discord.finalize_issue_phase", new_callable=AsyncMock) as labels,
    ):
        from routes.discord import _cmd_cancel

        await _cmd_cancel("tok-c", "test-guild", "t-abc123")

    labels.assert_awaited_once_with("test-guild", "org/repo", 1, "execute", "cancelled")
    assert mock_db.commit.called
    assert len(broadcast_calls) == 2
    assert sent
    assert "t-abc123" in sent[0]["embeds"][0]["title"]


@pytest.mark.asyncio
async def test_cmd_cancel_already_done(monkeypatch):
    """_cmd_cancel returns informational message when task is already done."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    guild = MagicMock()
    guild.id = 3

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(
        side_effect=[
            MagicMock(one_or_none=MagicMock(return_value=guild)),
            MagicMock(
                one_or_none=MagicMock(return_value=MagicMock(worker_id="w-w1", state="done"))
            ),
        ]
    )

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
    ):
        from routes.discord import _cmd_cancel

        await _cmd_cancel("tok-done", "test-guild", "t-done1")

    assert sent
    assert "already" in sent[0]["content"]


# ---------------------------------------------------------------------------
# _cmd_worker_spawn — all DB calls and routes.discord.spawn_worker mocked
# ---------------------------------------------------------------------------


def _worker_spawn_interaction(repos: str | None = "org/repo", tools: str | None = "claude"):
    options = []
    if repos is not None:
        options.append({"name": "repos", "value": repos})
    if tools is not None:
        options.append({"name": "tools", "value": tools})
    return {
        "token": "tok-spawn",
        "data": {"name": "worker-spawn", "options": options},
        "member": {"user": {"id": "discord-1", "username": "alice"}},
    }


@pytest.mark.asyncio
async def test_cmd_worker_spawn_success(monkeypatch):
    """_cmd_worker_spawn spawns a worker and reports its id and status."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")
    monkeypatch.setenv("DISCORD_PIONEER_GUILD_SLUG", "test-guild")

    guild = MagicMock()
    guild.id = 1

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(
        side_effect=[
            MagicMock(one_or_none=MagicMock(return_value="ps-user-1")),  # account link lookup
            MagicMock(one_or_none=MagicMock(return_value=guild)),  # guild lookup
            MagicMock(one_or_none=MagicMock(return_value="online")),  # worker state lookup
        ]
    )

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    fake_spawn_worker = AsyncMock(
        return_value=(json.dumps({"worker_id": "w-abc123", "repos": ["org/repo"]}), False)
    )
    fake_cooldown = AsyncMock(return_value=None)

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
        patch("routes.discord.spawn_worker", new=fake_spawn_worker),
        patch("worker_lifecycle.check_worker_spawn_cooldown", new=fake_cooldown),
    ):
        from routes.discord import _cmd_worker_spawn

        await _cmd_worker_spawn(_worker_spawn_interaction())

    assert fake_spawn_worker.called
    call_kwargs = fake_spawn_worker.call_args.kwargs
    assert call_kwargs["inp"] == {"repos": ["org/repo"], "tools": ["claude"]}
    assert call_kwargs["guild_id"] == "test-guild"
    assert call_kwargs["guild_pk"] == 1
    assert call_kwargs["user_id"] == "ps-user-1"

    assert sent
    embed = sent[0]["embeds"][0]
    assert "w-abc123" in embed["title"]
    assert "online" in embed["description"]


@pytest.mark.asyncio
async def test_cmd_worker_spawn_reports_queued_status(monkeypatch):
    """_cmd_worker_spawn reports 'queued' (not 'online') for a freshly-spawned worker."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")
    monkeypatch.setenv("DISCORD_PIONEER_GUILD_SLUG", "test-guild")

    guild = MagicMock()
    guild.id = 1

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(
        side_effect=[
            MagicMock(one_or_none=MagicMock(return_value="ps-user-1")),  # account link lookup
            MagicMock(one_or_none=MagicMock(return_value=guild)),  # guild lookup
            MagicMock(one_or_none=MagicMock(return_value="spawning")),  # worker state lookup
        ]
    )

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    fake_spawn_worker = AsyncMock(
        return_value=(json.dumps({"worker_id": "w-abc123", "repos": ["org/repo"]}), False)
    )
    fake_cooldown = AsyncMock(return_value=None)

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
        patch("routes.discord.spawn_worker", new=fake_spawn_worker),
        patch("worker_lifecycle.check_worker_spawn_cooldown", new=fake_cooldown),
    ):
        from routes.discord import _cmd_worker_spawn

        await _cmd_worker_spawn(_worker_spawn_interaction())

    assert sent
    embed = sent[0]["embeds"][0]
    assert "queued" in embed["description"]
    assert "online" not in embed["description"]


@pytest.mark.asyncio
async def test_cmd_worker_spawn_requires_connected_account(monkeypatch):
    """_cmd_worker_spawn refuses when the Discord account isn't linked."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")
    monkeypatch.setenv("DISCORD_PIONEER_GUILD_SLUG", "test-guild")

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(return_value=MagicMock(one_or_none=MagicMock(return_value=None)))

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    fake_spawn_worker = AsyncMock()

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
        patch("routes.discord.spawn_worker", new=fake_spawn_worker),
    ):
        from routes.discord import _cmd_worker_spawn

        await _cmd_worker_spawn(_worker_spawn_interaction())

    fake_spawn_worker.assert_not_called()
    assert sent
    assert "isn't linked" in sent[0]["content"]
    assert "/connect-account" in sent[0]["content"]


@pytest.mark.asyncio
async def test_cmd_worker_spawn_unknown_guild(monkeypatch):
    """_cmd_worker_spawn reports an error when the configured guild slug is missing."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")
    monkeypatch.setenv("DISCORD_PIONEER_GUILD_SLUG", "missing-guild")

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(
        side_effect=[
            MagicMock(one_or_none=MagicMock(return_value="ps-user-1")),
            MagicMock(one_or_none=MagicMock(return_value=None)),
        ]
    )

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
    ):
        from routes.discord import _cmd_worker_spawn

        await _cmd_worker_spawn(_worker_spawn_interaction())

    assert sent
    assert "not found" in sent[0]["content"]


@pytest.mark.asyncio
async def test_cmd_worker_spawn_reports_tool_error(monkeypatch):
    """_cmd_worker_spawn surfaces the tool's error message (e.g. missing repos)."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")
    monkeypatch.setenv("DISCORD_PIONEER_GUILD_SLUG", "test-guild")

    guild = MagicMock()
    guild.id = 1

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(
        side_effect=[
            MagicMock(one_or_none=MagicMock(return_value="ps-user-1")),
            MagicMock(one_or_none=MagicMock(return_value=guild)),
        ]
    )

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    fake_spawn_worker = AsyncMock(
        return_value=("spawn_worker requires at least one repo in the 'repos' list.", True)
    )
    fake_cooldown = AsyncMock(return_value=None)

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
        patch("routes.discord.spawn_worker", new=fake_spawn_worker),
        patch("worker_lifecycle.check_worker_spawn_cooldown", new=fake_cooldown),
    ):
        from routes.discord import _cmd_worker_spawn

        await _cmd_worker_spawn(_worker_spawn_interaction(repos=None, tools=None))

    assert sent
    assert "Failed to spawn worker" in sent[0]["content"]
    assert "at least one repo" in sent[0]["content"]


@pytest.mark.asyncio
async def test_cmd_worker_spawn_cooldown_active(monkeypatch):
    """_cmd_worker_spawn refuses (without calling spawn_worker) when the guild is in cooldown."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")
    monkeypatch.setenv("DISCORD_PIONEER_GUILD_SLUG", "test-guild")

    guild = MagicMock()
    guild.id = 1

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(
        side_effect=[
            MagicMock(one_or_none=MagicMock(return_value="ps-user-1")),  # account link lookup
            MagicMock(one_or_none=MagicMock(return_value=guild)),  # guild lookup
        ]
    )

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    fake_spawn_worker = AsyncMock()
    fake_cooldown = AsyncMock(return_value=timedelta(seconds=150))

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
        patch("routes.discord.spawn_worker", new=fake_spawn_worker),
        patch("worker_lifecycle.check_worker_spawn_cooldown", new=fake_cooldown),
    ):
        from routes.discord import _cmd_worker_spawn

        await _cmd_worker_spawn(_worker_spawn_interaction())

    fake_spawn_worker.assert_not_called()
    assert sent
    assert "cooldown" in sent[0]["content"].lower()
    assert "3 minutes" in sent[0]["content"]


# ---------------------------------------------------------------------------
# _await_worker_online — background poller that keeps the spawn popup updated
# until the worker actually joins (see issue #991)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_await_worker_online_updates_message_once_joined(monkeypatch):
    """_await_worker_online edits the popup to 'online' once the worker joins."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    import routes.discord as discord_routes

    monkeypatch.setattr(discord_routes, "_WORKER_ONLINE_POLL_INTERVAL", 0)
    monkeypatch.setattr(discord_routes, "_WORKER_ONLINE_TIMEOUT", timedelta(seconds=5))

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(
        side_effect=[
            MagicMock(one_or_none=MagicMock(return_value="spawning")),  # still starting up
            MagicMock(one_or_none=MagicMock(return_value="online")),  # joined
        ]
    )

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
    ):
        await discord_routes._await_worker_online("tok-spawn", "w-abc123", ["org/repo"], ["claude"])

    assert sent
    embed = sent[-1]["embeds"][0]
    assert "w-abc123" in embed["title"]
    assert "online" in embed["description"]


@pytest.mark.asyncio
async def test_await_worker_online_times_out(monkeypatch):
    """_await_worker_online reports a timeout instead of polling forever."""
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    import routes.discord as discord_routes

    monkeypatch.setattr(discord_routes, "_WORKER_ONLINE_POLL_INTERVAL", 0)
    monkeypatch.setattr(discord_routes, "_WORKER_ONLINE_TIMEOUT", timedelta(seconds=0))

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(return_value=MagicMock(one_or_none=MagicMock(return_value="spawning")))

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
    ):
        await discord_routes._await_worker_online("tok-spawn", "w-abc123", ["org/repo"], ["claude"])

    mock_db.exec.assert_not_called()
    assert sent
    assert "w-abc123" in sent[0]["content"]
    assert "taking longer" in sent[0]["content"]


# ---------------------------------------------------------------------------
# Permission helpers for /join-channel and /leave-channel (pure unit)
# ---------------------------------------------------------------------------


def test_has_manage_channels_true():
    from routes.discord import _has_manage_channels

    # 0x10 (MANAGE_CHANNELS) is set among other bits
    assert _has_manage_channels({"permissions": str(0x10 | 0x8)}) is True


def test_has_manage_channels_false():
    from routes.discord import _has_manage_channels

    assert _has_manage_channels({"permissions": str(0x8)}) is False
    assert _has_manage_channels({}) is False
    assert _has_manage_channels({"permissions": "not-a-number"}) is False


@pytest.mark.asyncio
async def test_has_operator_role_matches(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")
    from routes.discord import _has_operator_role

    interaction = {
        "guild_id": "g1",
        "member": {"roles": ["role-1", "role-2"]},
    }
    roles = [
        {"id": "role-1", "name": "Someone Else"},
        {"id": "role-2", "name": "Pioneer Square Operator"},
    ]
    with patch("discord_notifier.get", new=AsyncMock(return_value=roles)):
        assert await _has_operator_role(interaction) is True


@pytest.mark.asyncio
async def test_has_operator_role_no_match(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")
    from routes.discord import _has_operator_role

    interaction = {"guild_id": "g1", "member": {"roles": ["role-1"]}}
    roles = [{"id": "role-1", "name": "Someone Else"}]
    with patch("discord_notifier.get", new=AsyncMock(return_value=roles)):
        assert await _has_operator_role(interaction) is False


@pytest.mark.asyncio
async def test_has_operator_role_no_roles_short_circuits():
    """No member roles at all → deny without calling the Discord API."""
    from routes.discord import _has_operator_role

    with patch("discord_notifier.get", new=AsyncMock()) as mock_get:
        assert await _has_operator_role({"guild_id": "g1", "member": {"roles": []}}) is False
        mock_get.assert_not_called()


@pytest.mark.asyncio
async def test_can_manage_channel_bindings_via_permission():
    from routes.discord import _can_manage_channel_bindings

    interaction = {"member": {"permissions": str(0x10)}}
    with patch("routes.discord._has_operator_role", new=AsyncMock()) as mock_role:
        assert await _can_manage_channel_bindings(interaction) is True
        mock_role.assert_not_called()


@pytest.mark.asyncio
async def test_can_manage_channel_bindings_via_role():
    from routes.discord import _can_manage_channel_bindings

    interaction = {"member": {"permissions": "0"}}
    with patch("routes.discord._has_operator_role", new=AsyncMock(return_value=True)):
        assert await _can_manage_channel_bindings(interaction) is True


@pytest.mark.asyncio
async def test_can_manage_channel_bindings_denied():
    from routes.discord import _can_manage_channel_bindings

    interaction = {"member": {"permissions": "0"}}
    with patch("routes.discord._has_operator_role", new=AsyncMock(return_value=False)):
        assert await _can_manage_channel_bindings(interaction) is False


# ---------------------------------------------------------------------------
# _cmd_join_channel / _cmd_leave_channel — all DB calls mocked
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cmd_join_channel_creates_new_binding(monkeypatch):
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    guild = MagicMock()
    guild.slug = "my-guild"

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(
        side_effect=[
            MagicMock(one_or_none=MagicMock(return_value=guild)),  # Guild lookup
            MagicMock(one_or_none=MagicMock(return_value=None)),  # existing binding lookup
        ]
    )
    mock_db.add = MagicMock()
    mock_db.commit = AsyncMock()

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    interaction = {
        "token": "tok-join",
        "guild_id": "dg-1",
        "data": {
            "name": "join-channel",
            "options": [
                {"name": "channel", "value": "12345"},
                {"name": "guild", "value": "my-guild"},
            ],
        },
        "member": {"permissions": str(0x10)},
    }

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
    ):
        from routes.discord import _cmd_join_channel

        await _cmd_join_channel(interaction)

    assert mock_db.add.called
    added = mock_db.add.call_args[0][0]
    assert added.discord_guild_id == "dg-1"
    assert added.discord_channel_id == "12345"
    assert added.ps_guild_id == "my-guild"
    assert mock_db.commit.called
    assert sent
    assert "✅" in sent[0]["content"]
    assert "my-guild" in sent[0]["content"]


@pytest.mark.asyncio
async def test_cmd_join_channel_updates_existing_binding(monkeypatch):
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    guild = MagicMock()
    guild.slug = "new-guild"

    existing = MagicMock()
    existing.ps_guild_id = "old-guild"

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(
        side_effect=[
            MagicMock(one_or_none=MagicMock(return_value=guild)),
            MagicMock(one_or_none=MagicMock(return_value=existing)),
        ]
    )
    mock_db.add = MagicMock()
    mock_db.commit = AsyncMock()

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    interaction = {
        "token": "tok-join2",
        "guild_id": "dg-1",
        "data": {
            "name": "join-channel",
            "options": [
                {"name": "channel", "value": "12345"},
                {"name": "guild", "value": "new-guild"},
            ],
        },
        "member": {"permissions": str(0x10)},
    }

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
    ):
        from routes.discord import _cmd_join_channel

        await _cmd_join_channel(interaction)

    assert existing.ps_guild_id == "new-guild"
    assert mock_db.commit.called
    assert sent
    assert "Updated binding" in sent[0]["content"]


@pytest.mark.asyncio
async def test_cmd_join_channel_unknown_guild_slug(monkeypatch):
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(return_value=MagicMock(one_or_none=MagicMock(return_value=None)))

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    interaction = {
        "token": "tok-join3",
        "guild_id": "dg-1",
        "data": {
            "name": "join-channel",
            "options": [
                {"name": "channel", "value": "12345"},
                {"name": "guild", "value": "nonexistent"},
            ],
        },
        "member": {"permissions": str(0x10)},
    }

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
    ):
        from routes.discord import _cmd_join_channel

        await _cmd_join_channel(interaction)

    assert sent
    assert "not found" in sent[0]["content"]


@pytest.mark.asyncio
async def test_cmd_join_channel_denies_without_permission(monkeypatch):
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    interaction = {
        "token": "tok-join4",
        "guild_id": "dg-1",
        "data": {
            "name": "join-channel",
            "options": [{"name": "channel", "value": "12345"}],
        },
        "member": {"permissions": "0", "roles": []},
    }

    with (
        patch("discord_notifier.patch", new=fake_patch),
        patch("routes.discord._has_operator_role", new=AsyncMock(return_value=False)),
    ):
        from routes.discord import _cmd_join_channel

        await _cmd_join_channel(interaction)

    assert sent
    assert "Manage Channels" in sent[0]["content"]


@pytest.mark.asyncio
async def test_cmd_join_channel_requires_guild_context(monkeypatch):
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    interaction = {
        "token": "tok-join5",
        "data": {"name": "join-channel", "options": [{"name": "channel", "value": "12345"}]},
        "member": {"permissions": str(0x10)},
    }

    with patch("discord_notifier.patch", new=fake_patch):
        from routes.discord import _cmd_join_channel

        await _cmd_join_channel(interaction)

    assert sent
    assert "only be used in a server" in sent[0]["content"]


@pytest.mark.asyncio
async def test_cmd_leave_channel_deletes_binding(monkeypatch):
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    existing = MagicMock()

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(return_value=MagicMock(one_or_none=MagicMock(return_value=existing)))
    mock_db.delete = AsyncMock()
    mock_db.commit = AsyncMock()

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    interaction = {
        "token": "tok-leave",
        "guild_id": "dg-1",
        "channel_id": "12345",
        "data": {"name": "leave-channel", "options": []},
        "member": {"permissions": str(0x10)},
    }

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
    ):
        from routes.discord import _cmd_leave_channel

        await _cmd_leave_channel(interaction)

    mock_db.delete.assert_called_once_with(existing)
    assert mock_db.commit.called
    assert sent
    assert "✅" in sent[0]["content"]
    assert "unwired" in sent[0]["content"]


@pytest.mark.asyncio
async def test_cmd_leave_channel_explicit_channel_option(monkeypatch):
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    existing = MagicMock()

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(return_value=MagicMock(one_or_none=MagicMock(return_value=existing)))
    mock_db.delete = AsyncMock()
    mock_db.commit = AsyncMock()

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    interaction = {
        "token": "tok-leave2",
        "guild_id": "dg-1",
        "channel_id": "current-chan",
        "data": {
            "name": "leave-channel",
            "options": [{"name": "channel", "value": "other-chan"}],
        },
        "member": {"permissions": str(0x10)},
    }

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
    ):
        from routes.discord import _cmd_leave_channel

        await _cmd_leave_channel(interaction)

    assert sent
    assert "other-chan" in sent[0]["content"]


@pytest.mark.asyncio
async def test_cmd_leave_channel_no_binding_found(monkeypatch):
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    mock_db = AsyncMock()
    mock_db.__aenter__ = AsyncMock(return_value=mock_db)
    mock_db.__aexit__ = AsyncMock(return_value=False)
    mock_db.exec = AsyncMock(return_value=MagicMock(one_or_none=MagicMock(return_value=None)))

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    interaction = {
        "token": "tok-leave3",
        "guild_id": "dg-1",
        "channel_id": "12345",
        "data": {"name": "leave-channel", "options": []},
        "member": {"permissions": str(0x10)},
    }

    with (
        patch("routes.discord.AsyncSessionLocal", return_value=mock_db),
        patch("discord_notifier.patch", new=fake_patch),
    ):
        from routes.discord import _cmd_leave_channel

        await _cmd_leave_channel(interaction)

    assert sent
    assert "No binding found" in sent[0]["content"]


@pytest.mark.asyncio
async def test_cmd_leave_channel_denies_without_permission(monkeypatch):
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app-id")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    sent = []

    async def fake_patch(path, payload):
        sent.append(payload)

    interaction = {
        "token": "tok-leave4",
        "guild_id": "dg-1",
        "channel_id": "12345",
        "data": {"name": "leave-channel", "options": []},
        "member": {"permissions": "0", "roles": []},
    }

    with (
        patch("discord_notifier.patch", new=fake_patch),
        patch("routes.discord._has_operator_role", new=AsyncMock(return_value=False)),
    ):
        from routes.discord import _cmd_leave_channel

        await _cmd_leave_channel(interaction)

    assert sent
    assert "Manage Channels" in sent[0]["content"]


# ---------------------------------------------------------------------------
# Slash-command guild resolution (shares discord.router.resolve_guild_slug)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_command_guild_slug_env_override_wins(monkeypatch):
    """An explicitly set DISCORD_PIONEER_GUILD_SLUG still pins the instance,
    without consulting the channel/server bindings at all."""
    monkeypatch.setenv("DISCORD_PIONEER_GUILD_SLUG", "pinned-guild")

    from routes.discord import _resolve_command_guild_slug

    resolver = AsyncMock(return_value="context-guild")
    with patch("discord.router.resolve_guild_slug", new=resolver):
        slug = await _resolve_command_guild_slug(
            {"channel_id": "chan-1", "guild_id": "dg-1", "data": {}}
        )

    assert slug == "pinned-guild"
    assert resolver.await_count == 0


@pytest.mark.asyncio
async def test_command_guild_slug_resolves_from_context_when_unset(monkeypatch):
    """With the env var unset the command resolves its own target from the
    channel/server it was invoked in, like an inbound bot @-mention."""
    monkeypatch.delenv("DISCORD_PIONEER_GUILD_SLUG", raising=False)

    from routes.discord import _resolve_command_guild_slug

    resolver = AsyncMock(return_value="context-guild")
    with patch("discord.router.resolve_guild_slug", new=resolver):
        slug = await _resolve_command_guild_slug(
            {"channel_id": "chan-1", "guild_id": "dg-1", "data": {}}
        )

    assert slug == "context-guild"
    resolver.assert_awaited_once_with("chan-1", "dg-1")


@pytest.mark.asyncio
async def test_command_guild_slug_empty_when_nothing_resolves(monkeypatch):
    """Nothing bound and no default — callers get "" exactly as they did for an
    unset env var before, so downstream handling is unchanged."""
    monkeypatch.delenv("DISCORD_PIONEER_GUILD_SLUG", raising=False)

    from routes.discord import _resolve_command_guild_slug

    with patch("discord.router.resolve_guild_slug", new=AsyncMock(return_value=None)):
        slug = await _resolve_command_guild_slug({"channel_id": None, "data": {}})

    assert slug == ""
