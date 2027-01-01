"""Tests that worker join/leave events trigger foreman notifications.

Verifies that:
- handle_worker_register triggers [worker-online] to the foreman
- handle_worker_disconnect triggers [worker-offline] reason=shutdown
- abrupt WebSocket disconnect triggers [worker-offline] reason=disconnect
- task-complete with stopReason=max_turns triggers a max-turns foreman message
- worker-online/worker-offline events never post to the Discord webhook
  (they still notify the foreman, but Discord notifications are internal-only
  noise — see #740)
"""

from __future__ import annotations

import os
import sys
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel.ext.asyncio.session import AsyncSession
from starlette.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import database as database_module  # noqa: E402
import discord_notifier  # noqa: E402
import main as main_module  # noqa: E402
from _test_config import TEST_DATABASE_URL  # noqa: E402
from events import broadcast_msg  # noqa: E402
from foreman import triggers  # noqa: E402
from helpers import _sync_session, insert_guild, insert_task, insert_worker, raw_conn  # noqa: E402
from models import Worker  # noqa: E402


@pytest.fixture(scope="module")
def client(_setup_schema):
    """Module-scoped TestClient shared by all notify tests."""
    db_url = TEST_DATABASE_URL
    new_engine = create_async_engine(db_url, echo=False, poolclass=NullPool)
    new_session = async_sessionmaker(new_engine, expire_on_commit=False, class_=AsyncSession)
    mp = pytest.MonkeyPatch()
    mp.setattr(database_module, "AsyncSessionLocal", new_session)
    mp.setattr(main_module, "AsyncSessionLocal", new_session)

    async def _stubbed_reset_connection_state() -> None:
        pass

    mp.setattr(main_module, "reset_connection_state", _stubbed_reset_connection_state)
    mp.setenv("DATABASE_URL", db_url)

    with TestClient(main_module.app) as c:
        yield c, db_url

    mp.undo()


def _make_trigger_spy():
    """Return (spy_list, async_fake) where spy_list accumulates (event, msg) calls."""
    triggered: list[tuple[str, str]] = []

    async def fake_trigger(
        guild_id: str,
        event: str,
        msg: str,
        *,
        user_id: str | None = None,
        task_id: str | None = None,
        task_name: str = "",
    ) -> None:
        triggered.append((event, msg))

    return triggered, fake_trigger


@pytest.mark.parametrize(
    "suffix,org_fields,expected_org",
    [("a", {}, "old-org"), ("b", {"org": "new-org"}, "new-org"), ("c", {"org": None}, None)],
)
def test_worker_online_notifies_foreman(client, suffix, org_fields, expected_org):
    """worker-register triggers [worker-online] with worker_id, repos, agent_count, and tools."""
    test_client, db_url = client
    guild_id = f"nfy01{suffix}"
    worker_id = f"w-nfy01{suffix}"
    agent_id = f"a-nfy01{suffix}"

    insert_guild(db_url, guild_id, owner_user_id=None)
    insert_worker(db_url, guild_id, worker_id, state="online")
    with raw_conn(db_url) as (_conn, cur):
        cur.execute("UPDATE workers SET org = 'old-org' WHERE id = %s", (worker_id,))

    triggered, fake_trigger = _make_trigger_spy()

    with patch.object(triggers, "trigger_foreman", new=fake_trigger):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws:
            ws.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Test Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            ws.receive_json()  # agent-joined broadcast

            ws.send_json(
                {
                    "type": "worker-register",
                    "workerId": worker_id,
                    "repos": ["org/repo1", "org/repo2"],
                    "tools": ["claude", "codex", "pi"],
                    "models": {"pi": [{"provider": "openai-codex", "id": "gpt-5.5"}]},
                    **org_fields,
                }
            )
            assert ws.receive_json()["type"] == "worker-state"
            # Sync: ping/pong ensures the server has fully processed
            # worker-register (including db.commit()) before we close the
            # WebSocket.  Without this, the close frame can arrive while
            # handle_worker_register is still awaiting inside db.commit(),
            # which delivers a CancelledError that corrupts the asyncpg
            # connection and causes InterfaceError in the finally block.
            ws.send_json({"type": "ping"})
            while ws.receive_json()["type"] != "pong":
                pass

    online = [(e, m) for e, m in triggered if e == "worker-online"]
    assert online, f"Expected worker-online trigger, got: {triggered}"
    _event, msg = online[0]
    assert f"worker_id={worker_id}" in msg, msg
    assert "repos=org/repo1,org/repo2" in msg, msg
    assert "agent_count=1" in msg, msg
    assert "tools=claude,codex,pi" in msg, msg
    assert "models=pi:1" in msg, msg
    assert "gpt-5.5" not in msg, msg
    assert "\n" not in msg, msg
    with raw_conn(db_url) as (_conn, cur):
        cur.execute("SELECT available_models FROM workers WHERE id = %s", (worker_id,))
        assert cur.fetchone()["available_models"] == {
            "pi": [{"provider": "openai-codex", "id": "gpt-5.5"}]
        }
        cur.execute("SELECT org, state FROM workers WHERE id = %s", (worker_id,))
        row = cur.fetchone()
        assert row["org"] == expected_org
        assert row["state"] == "offline"


def test_worker_register_broadcasts_committed_capabilities_and_preserves_identity(client):
    test_client, db_url = client
    guild_id = "nfy-capabilities"
    worker_id = "w-nfy-capabilities"
    insert_guild(db_url, guild_id, owner_user_id=None)
    insert_worker(db_url, guild_id, worker_id)
    with _sync_session(db_url) as db:
        worker = db.get(Worker, worker_id)
        worker.name = "Steamwright"
        worker.avatar_id = "existing-avatar"
        db.commit()
    models = {"pi": [{"provider": "openai-codex", "id": "gpt-5.5"}]}

    async def broadcast_after_commit(guild, message, *args, **kwargs):
        if message.type == "worker-state":
            # A separate connection must see the catalog before the event is sent.
            with _sync_session(db_url) as db:
                worker = db.get(Worker, worker_id)
                assert worker.available_models == models
                assert worker.tool == "pi"
                assert worker.tools == '["pi"]'
        await broadcast_msg(guild, message, *args, **kwargs)

    with (
        patch("ws_handlers.broadcast_msg", side_effect=broadcast_after_commit),
        patch.object(triggers, "trigger_foreman", new=AsyncMock()),
    ):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws:
            ws.send_json(
                {
                    "type": "join",
                    "agentId": "a-nfy-capabilities",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            assert ws.receive_json()["type"] == "agent-joined"
            ws.send_json(
                {
                    "type": "worker-register",
                    "workerId": worker_id,
                    "tool": "pi",
                    "tools": ["pi"],
                    "models": models,
                }
            )
            assert ws.receive_json() == {
                "type": "worker-state",
                "workerId": worker_id,
                "state": "online",
                "name": "Steamwright",
                "avatarId": "existing-avatar",
            }
            ws.send_json({"type": "ping"})
            assert ws.receive_json()["type"] == "pong"


def test_worker_graceful_offline_notifies_foreman(client):
    """worker-disconnect triggers [worker-offline] reason=shutdown."""
    test_client, db_url = client
    guild_id = "nfy002"
    worker_id = "w-nfy002"
    agent_id = "a-nfy002"

    insert_guild(db_url, guild_id, owner_user_id=None)
    insert_worker(db_url, guild_id, worker_id, state="online")

    triggered, fake_trigger = _make_trigger_spy()

    with patch.object(triggers, "trigger_foreman", new=fake_trigger):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws:
            ws.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Test Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            ws.receive_json()  # agent-joined broadcast

            ws.send_json({"type": "worker-disconnect", "workerId": worker_id})
            ws.receive_json()  # agent-state offline broadcast

    offline = [(e, m) for e, m in triggered if e == "worker-offline"]
    assert offline, f"Expected worker-offline trigger, got: {triggered}"
    _event, msg = offline[0]
    assert f"worker_id={worker_id}" in msg, msg
    assert "reason=shutdown" in msg, msg


def test_abrupt_disconnect_notifies_foreman(client):
    """Abrupt WebSocket close (no worker-disconnect) triggers [worker-offline] reason=disconnect."""
    test_client, db_url = client
    guild_id = "nfy003"
    worker_id = "w-nfy003"
    agent_id = "a-nfy003"

    insert_guild(db_url, guild_id, owner_user_id=None)
    insert_worker(db_url, guild_id, worker_id, state="online")

    triggered, fake_trigger = _make_trigger_spy()

    with patch.object(triggers, "trigger_foreman", new=fake_trigger):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws:
            ws.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Test Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            ws.receive_json()  # agent-joined broadcast
            # Close without sending worker-disconnect — simulates container crash.

    offline = [(e, m) for e, m in triggered if e == "worker-offline"]
    assert offline, f"Expected worker-offline trigger on abrupt disconnect, got: {triggered}"
    _event, msg = offline[0]
    assert f"worker_id={worker_id}" in msg, msg
    assert "reason=disconnect" in msg, msg


def test_worker_online_does_not_notify_discord(client):
    """worker-register must not post a Discord webhook notification."""
    test_client, db_url = client
    guild_id = "nfy005"
    worker_id = "w-nfy005"
    agent_id = "a-nfy005"

    insert_guild(db_url, guild_id, owner_user_id=None)
    insert_worker(db_url, guild_id, worker_id, state="online")

    _triggered, fake_trigger = _make_trigger_spy()

    with (
        patch.object(triggers, "trigger_foreman", new=fake_trigger),
        patch.object(discord_notifier, "notify", new=AsyncMock()) as mock_notify,
    ):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws:
            ws.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Test Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            ws.receive_json()  # agent-joined broadcast

            ws.send_json(
                {
                    "type": "worker-register",
                    "workerId": worker_id,
                    "repos": ["org/repo1"],
                    "tools": ["claude"],
                }
            )
            assert ws.receive_json()["type"] == "worker-state"
            # The pong proves the registration handler finished before checking notify().
            ws.send_json({"type": "ping"})
            while ws.receive_json()["type"] != "pong":
                pass

        mock_notify.assert_not_called()


def test_worker_graceful_offline_does_not_notify_discord(client):
    """worker-disconnect must not post a Discord webhook notification."""
    test_client, db_url = client
    guild_id = "nfy006"
    worker_id = "w-nfy006"
    agent_id = "a-nfy006"

    insert_guild(db_url, guild_id, owner_user_id=None)
    insert_worker(db_url, guild_id, worker_id, state="online")

    _triggered, fake_trigger = _make_trigger_spy()

    with (
        patch.object(triggers, "trigger_foreman", new=fake_trigger),
        patch.object(discord_notifier, "notify", new=AsyncMock()) as mock_notify,
    ):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws:
            ws.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Test Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            ws.receive_json()  # agent-joined broadcast

            ws.send_json({"type": "worker-disconnect", "workerId": worker_id})
            ws.receive_json()  # agent-state offline broadcast

        mock_notify.assert_not_called()


def test_abrupt_disconnect_does_not_notify_discord(client):
    """Abrupt WebSocket close must not post a Discord webhook notification."""
    test_client, db_url = client
    guild_id = "nfy007"
    worker_id = "w-nfy007"
    agent_id = "a-nfy007"

    insert_guild(db_url, guild_id, owner_user_id=None)
    insert_worker(db_url, guild_id, worker_id, state="online")

    _triggered, fake_trigger = _make_trigger_spy()

    with (
        patch.object(triggers, "trigger_foreman", new=fake_trigger),
        patch.object(discord_notifier, "notify", new=AsyncMock()) as mock_notify,
    ):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws:
            ws.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Test Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            ws.receive_json()  # agent-joined broadcast
            # Close without sending worker-disconnect — simulates container crash.

        mock_notify.assert_not_called()


def test_task_complete_max_turns_notifies_foreman(client):
    """task-complete with stopReason=max_turns sends a truncation-aware foreman trigger."""
    test_client, db_url = client
    guild_id = "nfy004"
    worker_id = "w-nfy004"
    task_id = "t-nfy004"
    agent_id = "a-nfy004"

    insert_guild(db_url, guild_id, owner_user_id=None)
    insert_worker(db_url, guild_id, worker_id, state="online")
    insert_task(db_url, guild_id, task_id, worker_id=worker_id, state="working")

    triggered, fake_trigger = _make_trigger_spy()

    with patch.object(triggers, "trigger_foreman", new=fake_trigger):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws_worker:
            ws_worker.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Test Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            # The task is pre-assigned in "working" state, so the join handler
            # replays a task-assigned message before the agent-joined broadcast.
            ws_worker.receive_json()  # task-assigned replay
            ws_worker.receive_json()  # agent-joined broadcast

            with test_client.websocket_connect(f"/ws/{guild_id}") as ws_obs:
                ws_obs.send_json(
                    {
                        "type": "join",
                        "agentId": "a-nfy004-obs",
                        "agentName": "Observer",
                        "agentType": "browser",
                    }
                )
                ws_obs.receive_json()  # agent-joined for observer
                ws_worker.receive_json()  # observer's agent-joined broadcast to worker

                ws_worker.send_json(
                    {
                        "type": "task-complete",
                        "workerId": worker_id,
                        "taskId": task_id,
                        "branch": "feature/partial-work",
                        "stopReason": "max_turns",
                        "lastText": "I was working on the migration when I ran out of turns.",
                        "prUrl": "",
                        "sessionId": "",
                    }
                )
                ws_obs.receive_json()  # task-complete broadcast

                ws_worker.send_json({"type": "ping"})
                ws_worker.receive_json()  # pong — ensures handler is done

    complete_triggers = [(e, m) for e, m in triggered if e == "task-complete"]
    assert complete_triggers, f"Expected task-complete trigger, got: {triggered}"
    _event, msg = complete_triggers[0]
    assert "max-turns" in msg, f"Expected 'max-turns' in message, got: {msg}"
    assert "max_turns" not in msg.split("max-turns")[0].replace("max_turns", ""), True
    assert task_id in msg, f"Expected task_id in message, got: {msg}"
    assert "continuation" in msg.lower() or "resume" in msg.lower() or "send_followup" in msg, (
        f"Expected continuation/resume/send_followup hint, got: {msg}"
    )
    assert "I was working on the migration" in msg, (
        f"Expected lastText snippet in message, got: {msg}"
    )


def test_task_complete_max_turns_does_not_truncate_last_text(client):
    """task-complete's lastText must reach the foreman in full, not capped at 200 chars (#778)."""
    test_client, db_url = client
    guild_id = "nfy015"
    worker_id = "w-nfy015"
    task_id = "t-nfy015"
    agent_id = "a-nfy015"

    insert_guild(db_url, guild_id, owner_user_id=None)
    insert_worker(db_url, guild_id, worker_id, state="online")
    insert_task(db_url, guild_id, task_id, worker_id=worker_id, state="working")

    long_last_text = "This is a very long final message from Claude. " * 10
    assert len(long_last_text) > 200

    triggered, fake_trigger = _make_trigger_spy()

    with patch.object(triggers, "trigger_foreman", new=fake_trigger):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws_worker:
            ws_worker.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Test Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            # The task is pre-assigned in "working" state, so the join handler
            # replays a task-assigned message before the agent-joined broadcast.
            ws_worker.receive_json()  # task-assigned replay
            ws_worker.receive_json()  # agent-joined broadcast

            ws_worker.send_json(
                {
                    "type": "task-complete",
                    "workerId": worker_id,
                    "taskId": task_id,
                    "branch": "feature/partial-work",
                    "stopReason": "max_turns",
                    "lastText": long_last_text,
                    "prUrl": "",
                    "sessionId": "",
                }
            )
            ws_worker.send_json({"type": "ping"})
            ws_worker.receive_json()  # pong — ensures handler is done

    complete_triggers = [(e, m) for e, m in triggered if e == "task-complete"]
    assert complete_triggers, f"Expected task-complete trigger, got: {triggered}"
    _event, msg = complete_triggers[0]
    assert long_last_text in msg, f"Expected full lastText in message, got: {msg}"


def test_task_complete_max_turns_caps_last_text_at_4000_chars(client):
    """task-complete's lastText is capped at 4000 chars, not left unbounded."""
    test_client, db_url = client
    guild_id = "nfy017"
    worker_id = "w-nfy017"
    task_id = "t-nfy017"
    agent_id = "a-nfy017"

    insert_guild(db_url, guild_id, owner_user_id=None)
    insert_worker(db_url, guild_id, worker_id, state="online")
    insert_task(db_url, guild_id, task_id, worker_id=worker_id, state="working")

    huge_last_text = "This is a very long final message from Claude. " * 200
    assert len(huge_last_text) > 4000

    triggered, fake_trigger = _make_trigger_spy()

    with patch.object(triggers, "trigger_foreman", new=fake_trigger):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws_worker:
            ws_worker.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Test Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            # The task is pre-assigned in "working" state, so the join handler
            # replays a task-assigned message before the agent-joined broadcast.
            ws_worker.receive_json()  # task-assigned replay
            ws_worker.receive_json()  # agent-joined broadcast

            ws_worker.send_json(
                {
                    "type": "task-complete",
                    "workerId": worker_id,
                    "taskId": task_id,
                    "branch": "feature/partial-work",
                    "stopReason": "max_turns",
                    "lastText": huge_last_text,
                    "prUrl": "",
                    "sessionId": "",
                }
            )
            ws_worker.send_json({"type": "ping"})
            ws_worker.receive_json()  # pong — ensures handler is done

    complete_triggers = [(e, m) for e, m in triggered if e == "task-complete"]
    assert complete_triggers, f"Expected task-complete trigger, got: {triggered}"
    _event, msg = complete_triggers[0]
    assert huge_last_text not in msg, "lastText over 4000 chars should be truncated"
    assert huge_last_text[:4000] in msg, (
        "truncated lastText should still contain the first 4000 chars"
    )
    assert "truncated" in msg, f"Expected a truncation marker in message, got: {msg}"


def test_followup_done_max_turns_does_not_truncate_last_text(client):
    """followup-done's lastText must reach the foreman in full, not capped at 200 chars (#778)."""
    test_client, db_url = client
    guild_id = "nfy016"
    worker_id = "w-nfy016"
    task_id = "t-nfy016"
    agent_id = "a-nfy016"

    insert_guild(db_url, guild_id, owner_user_id=None)
    insert_worker(db_url, guild_id, worker_id, state="online")
    insert_task(db_url, guild_id, task_id, worker_id=worker_id, state="working")

    long_last_text = "Another very long final message from Claude. " * 10
    assert len(long_last_text) > 200

    triggered, fake_trigger = _make_trigger_spy()

    with patch.object(triggers, "trigger_foreman", new=fake_trigger):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws_worker:
            ws_worker.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Test Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            # The task is pre-assigned in "working" state, so the join handler
            # replays a task-assigned message before the agent-joined broadcast.
            ws_worker.receive_json()  # task-assigned replay
            ws_worker.receive_json()  # agent-joined broadcast

            ws_worker.send_json(
                {
                    "type": "task-followup-done",
                    "workerId": worker_id,
                    "taskId": task_id,
                    "stopReason": "max_turns",
                    "lastText": long_last_text,
                    "prUrl": "",
                }
            )
            ws_worker.send_json({"type": "ping"})
            ws_worker.receive_json()  # pong — ensures handler is done

    followup_triggers = [(e, m) for e, m in triggered if e == "followup-done"]
    assert followup_triggers, f"Expected followup-done trigger, got: {triggered}"
    _event, msg = followup_triggers[0]
    assert long_last_text in msg, f"Expected full lastText in message, got: {msg}"


def test_followup_done_max_turns_caps_last_text_at_4000_chars(client):
    """followup-done's lastText is capped at 4000 chars, not left unbounded."""
    test_client, db_url = client
    guild_id = "nfy018"
    worker_id = "w-nfy018"
    task_id = "t-nfy018"
    agent_id = "a-nfy018"

    insert_guild(db_url, guild_id, owner_user_id=None)
    insert_worker(db_url, guild_id, worker_id, state="online")
    insert_task(db_url, guild_id, task_id, worker_id=worker_id, state="working")

    huge_last_text = "Another very long final message from Claude. " * 200
    assert len(huge_last_text) > 4000

    triggered, fake_trigger = _make_trigger_spy()

    with patch.object(triggers, "trigger_foreman", new=fake_trigger):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws_worker:
            ws_worker.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Test Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            # The task is pre-assigned in "working" state, so the join handler
            # replays a task-assigned message before the agent-joined broadcast.
            ws_worker.receive_json()  # task-assigned replay
            ws_worker.receive_json()  # agent-joined broadcast

            ws_worker.send_json(
                {
                    "type": "task-followup-done",
                    "workerId": worker_id,
                    "taskId": task_id,
                    "stopReason": "max_turns",
                    "lastText": huge_last_text,
                    "prUrl": "",
                }
            )
            ws_worker.send_json({"type": "ping"})
            ws_worker.receive_json()  # pong — ensures handler is done

    followup_triggers = [(e, m) for e, m in triggered if e == "followup-done"]
    assert followup_triggers, f"Expected followup-done trigger, got: {triggered}"
    _event, msg = followup_triggers[0]
    assert huge_last_text not in msg, "lastText over 4000 chars should be truncated"
    assert huge_last_text[:4000] in msg, (
        "truncated lastText should still contain the first 4000 chars"
    )
    assert "truncated" in msg, f"Expected a truncation marker in message, got: {msg}"


# ---------------------------------------------------------------------------
# Guild-scoping tests (issue #621)
# ---------------------------------------------------------------------------


def test_task_update_failed_notifies_discord(client):
    """A worker-reported task-update with state=failed must post a Discord
    notification (#920) — this path (bad tool config, unresolvable PR branch,
    push errors) previously bypassed finalization and notified nobody."""
    test_client, db_url = client
    guild_id = "nfy020"
    worker_id = "w-nfy020"
    task_id = "t-nfy020"
    agent_id = "a-nfy020"

    insert_guild(db_url, guild_id, owner_user_id=None)
    insert_worker(db_url, guild_id, worker_id, state="online")
    insert_task(db_url, guild_id, task_id, worker_id=worker_id, state="working")

    _triggered, fake_trigger = _make_trigger_spy()

    with (
        patch.object(triggers, "trigger_foreman", new=fake_trigger),
        patch.object(discord_notifier, "notify_existing_thread", new=AsyncMock()) as mock_notify,
    ):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws:
            ws.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Test Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            ws.receive_json()  # task-assigned replay
            ws.receive_json()  # agent-joined broadcast

            ws.send_json(
                {
                    "type": "task-update",
                    "taskId": task_id,
                    "workerId": worker_id,
                    "state": "failed",
                }
            )
            ws.send_json({"type": "ping"})
            while ws.receive_json()["type"] != "pong":
                pass  # Drain finalization broadcasts before the handler-complete barrier.

    mock_notify.assert_called_once()
    args, kwargs = mock_notify.call_args
    assert args[0] == "task-failed"
    assert kwargs["task_id"] == task_id


def test_task_update_cancelled_notifies_discord(client):
    """A worker-reported task-update with state=cancelled must post a Discord notification."""
    test_client, db_url = client
    guild_id = "nfy021"
    worker_id = "w-nfy021"
    task_id = "t-nfy021"
    agent_id = "a-nfy021"

    insert_guild(db_url, guild_id, owner_user_id=None)
    insert_worker(db_url, guild_id, worker_id, state="online")
    insert_task(db_url, guild_id, task_id, worker_id=worker_id, state="working")

    _triggered, fake_trigger = _make_trigger_spy()

    with (
        patch.object(triggers, "trigger_foreman", new=fake_trigger),
        patch.object(discord_notifier, "notify_existing_thread", new=AsyncMock()) as mock_notify,
    ):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws:
            ws.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Test Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            ws.receive_json()  # task-assigned replay
            ws.receive_json()  # agent-joined broadcast

            ws.send_json(
                {
                    "type": "task-update",
                    "taskId": task_id,
                    "workerId": worker_id,
                    "state": "cancelled",
                }
            )
            ws.send_json({"type": "ping"})
            while ws.receive_json()["type"] != "pong":
                pass  # Drain finalization broadcasts before the handler-complete barrier.

    mock_notify.assert_called_once()
    args, kwargs = mock_notify.call_args
    assert args[0] == "task-cancelled"
    assert kwargs["task_id"] == task_id


def test_task_update_error_notifies_discord_and_foreman(client):
    """A worker-reported task-update with state=error (an agent run that
    finished without succeeding — max-turns, push failure, no commits, etc.)
    must post a Discord notification carrying the error summary/branch/issue
    link, and must trigger the foreman with a [task-error] message (#1171).

    Previously the worker sent this as a bare ``type: "error"`` message with
    no backend handler at all, so it was silently dropped — persisted no
    state, notified nobody."""
    test_client, db_url = client
    guild_id = "nfy023"
    worker_id = "w-nfy023"
    task_id = "t-nfy023"
    agent_id = "a-nfy023"

    insert_guild(db_url, guild_id, owner_user_id=None)
    insert_worker(db_url, guild_id, worker_id, state="online")
    insert_task(
        db_url,
        guild_id,
        task_id,
        worker_id=worker_id,
        state="working",
        branch="ps/some-branch",
        issue_repo="acme/widgets",
        issue_number=42,
    )

    triggered, fake_trigger = _make_trigger_spy()

    with (
        patch.object(triggers, "trigger_foreman", new=fake_trigger),
        patch.object(discord_notifier, "notify_existing_thread", new=AsyncMock()) as mock_notify,
    ):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws:
            ws.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Test Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            ws.receive_json()  # task-assigned replay
            ws.receive_json()  # agent-joined broadcast

            ws.send_json(
                {
                    "type": "task-update",
                    "taskId": task_id,
                    "workerId": worker_id,
                    "state": "error",
                    "branch": "ps/some-branch",
                    "stopReason": "max_turns",
                    "lastText": "Ran out of turns before finishing.",
                }
            )
            ws.send_json({"type": "ping"})
            while ws.receive_json()["type"] != "pong":
                pass  # Drain finalization broadcasts before the handler-complete barrier.

    mock_notify.assert_called_once()
    args, kwargs = mock_notify.call_args
    assert args[0] == "task-error"
    assert kwargs["task_id"] == task_id
    assert kwargs["issue_repo"] == "acme/widgets"
    assert kwargs["issue_number"] == 42
    description = kwargs["description"]
    assert "max_turns" in description
    assert "Ran out of turns" in description
    assert "ps/some-branch" in description
    assert "acme/widgets#42" in description

    error_triggers = [(e, m) for e, m in triggered if e == "task-error"]
    assert error_triggers, f"Expected a task-error trigger, got: {triggered}"
    _event, msg = error_triggers[0]
    assert "max_turns" in msg
    assert "Ran out of turns" in msg


def test_task_update_working_does_not_notify_discord(client):
    """A non-terminal task-update (e.g. state=working) must not post a Discord notification."""
    test_client, db_url = client
    guild_id = "nfy022"
    worker_id = "w-nfy022"
    task_id = "t-nfy022"
    agent_id = "a-nfy022"

    insert_guild(db_url, guild_id, owner_user_id=None)
    insert_worker(db_url, guild_id, worker_id, state="online")
    insert_task(db_url, guild_id, task_id, worker_id=worker_id, state="pending")

    _triggered, fake_trigger = _make_trigger_spy()

    with (
        patch.object(triggers, "trigger_foreman", new=fake_trigger),
        patch.object(discord_notifier, "notify_existing_thread", new=AsyncMock()) as mock_notify,
    ):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws:
            ws.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Test Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            ws.receive_json()  # task-assigned replay
            ws.receive_json()  # agent-joined broadcast

            ws.send_json(
                {
                    "type": "task-update",
                    "taskId": task_id,
                    "workerId": worker_id,
                    "state": "working",
                }
            )
            # No receive here: handle_task_update's broadcast excludes the
            # sender's own connection (it's the worker reporting its own
            # state), so this single-connection test never gets it back.
            # The ping/pong round-trip below is what proves the handler ran.
            ws.send_json({"type": "ping"})
            ws.receive_json()  # pong — ensures handler is done

    mock_notify.assert_not_called()


def test_worker_online_not_sent_to_foreign_guild(client):
    """worker-register from a worker that belongs to guild_A must NOT trigger
    a worker-online event in guild_B, even when the worker connects to guild_B's
    WebSocket."""
    test_client, db_url = client
    guild_a = "nfy010"
    guild_b = "nfy011"
    worker_id = "w-nfy010"
    agent_id = "a-nfy010"

    insert_guild(db_url, guild_a, owner_user_id=None)
    insert_guild(db_url, guild_b, owner_user_id=None)
    # Worker belongs to guild_a only
    insert_worker(db_url, guild_a, worker_id, state="online")

    triggered, fake_trigger = _make_trigger_spy()

    with patch.object(triggers, "trigger_foreman", new=fake_trigger):
        # Worker mistakenly (or maliciously) connects to guild_b's WebSocket
        with test_client.websocket_connect(f"/ws/{guild_b}") as ws:
            ws.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Foreign Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            # No agent-joined broadcast expected (join is rejected)
            ws.send_json({"type": "ping"})
            ws.receive_json()  # pong

            ws.send_json(
                {
                    "type": "worker-register",
                    "workerId": worker_id,
                    "repos": ["org/repo1"],
                    "tools": ["claude"],
                }
            )
            ws.send_json({"type": "ping"})
            ws.receive_json()  # pong

    online = [(e, m) for e, m in triggered if e == "worker-online"]
    assert not online, (
        f"worker-online must not fire for guild {guild_b!r} when worker belongs to {guild_a!r}; "
        f"got triggers: {triggered}"
    )


def test_worker_offline_not_sent_to_foreign_guild_on_disconnect(client):
    """Graceful worker-disconnect from a foreign-guild worker must NOT trigger
    a worker-offline event in the guild the worker connected to."""
    test_client, db_url = client
    guild_a = "nfy012"
    guild_b = "nfy013"
    worker_id = "w-nfy012"
    agent_id = "a-nfy012"

    insert_guild(db_url, guild_a, owner_user_id=None)
    insert_guild(db_url, guild_b, owner_user_id=None)
    # Worker belongs to guild_a only
    insert_worker(db_url, guild_a, worker_id, state="online")

    triggered, fake_trigger = _make_trigger_spy()

    with patch.object(triggers, "trigger_foreman", new=fake_trigger):
        # Worker connects to the wrong guild
        with test_client.websocket_connect(f"/ws/{guild_b}") as ws:
            ws.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Foreign Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            ws.send_json({"type": "ping"})
            ws.receive_json()  # pong

            ws.send_json({"type": "worker-disconnect", "workerId": worker_id})
            ws.send_json({"type": "ping"})
            ws.receive_json()  # pong

    offline = [(e, m) for e, m in triggered if e == "worker-offline"]
    assert not offline, (
        f"worker-offline must not fire for guild {guild_b!r} when worker belongs to {guild_a!r}; "
        f"got triggers: {triggered}"
    )


def test_worker_online_fires_for_correct_guild(client):
    """Regression: a worker connecting to its own guild still gets worker-online."""
    test_client, db_url = client
    guild_id = "nfy014"
    worker_id = "w-nfy014"
    agent_id = "a-nfy014"

    insert_guild(db_url, guild_id, owner_user_id=None)
    insert_worker(db_url, guild_id, worker_id, state="online")

    triggered, fake_trigger = _make_trigger_spy()

    with patch.object(triggers, "trigger_foreman", new=fake_trigger):
        with test_client.websocket_connect(f"/ws/{guild_id}") as ws:
            ws.send_json(
                {
                    "type": "join",
                    "agentId": agent_id,
                    "agentName": "Correct Worker",
                    "agentType": "worker",
                    "workerId": worker_id,
                }
            )
            ws.receive_json()  # agent-joined broadcast

            ws.send_json(
                {
                    "type": "worker-register",
                    "workerId": worker_id,
                    "repos": ["org/repo"],
                    "tools": ["claude"],
                }
            )
            assert ws.receive_json()["type"] == "worker-state"
            ws.send_json({"type": "ping"})
            while ws.receive_json()["type"] != "pong":
                pass

    online = [(e, m) for e, m in triggered if e == "worker-online"]
    assert online, f"Expected worker-online for own guild, got: {triggered}"
