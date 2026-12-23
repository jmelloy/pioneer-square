"""Tests for the interactive agent run route (backend/routes/agents.py)."""

from __future__ import annotations

import os
import sys
from unittest.mock import AsyncMock
from uuid import uuid4

sys.path.insert(0, os.path.dirname(__file__))

import pytest
from events import agent_owners
from helpers import (
    _sync_session,
    insert_agent,
    insert_conversation,
    insert_guild,
    insert_member,
    insert_worker,
    make_auth_token,
)
from models import Agent, Conversation, ConversationTask, Task, task_conversation_id
from sqlalchemy import select
from sqlmodel import col  # noqa: E402


def _auth(db_url: str) -> dict:
    return {"Authorization": f"Bearer {make_auth_token(db_url)}"}


def test_start_agent_run_stamps_conversation_id(client, monkeypatch):
    """Interactive tasks get a persisted conversation and broadcast its ID (#1300)."""
    test_client, db_url = client
    broadcast = AsyncMock()
    monkeypatch.setattr("routes.agents.broadcast_msg", broadcast)
    insert_guild(db_url, "guildagent1")
    insert_worker(db_url, "guildagent1", "w-agent1")
    insert_agent(db_url, "guildagent1", "a-agent1", worker_id="w-agent1", state="idle")

    resp = test_client.post(
        "/guilds/guildagent1/agents/a-agent1/run",
        json={"tool": "pi", "prompt": "inspect this repo"},
        headers=_auth(db_url),
    )
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["taskId"]

    with _sync_session(db_url) as session:
        conversation_id = session.scalar(
            select(task_conversation_id()).where(col(Task.id) == task_id)
        )
    assert conversation_id is not None
    assert broadcast.call_args.args[1].conversationId == conversation_id


def test_interactive_start_replay_returns_the_original_task_without_redispatch(client, monkeypatch):
    test_client, db_url = client
    broadcast = AsyncMock()
    monkeypatch.setattr("routes.agents.broadcast_msg", broadcast)
    insert_guild(db_url, "g-replay")
    insert_worker(db_url, "g-replay", "w-replay")
    insert_agent(db_url, "g-replay", "a-replay", worker_id="w-replay", state="idle")
    headers = _auth(db_url)
    url = "/guilds/g-replay/agents/a-replay/run"
    body = {"tool": "pi", "prompt": "Inspect tests", "request_id": str(uuid4())}
    first = test_client.post(url, json=body, headers=headers)
    assert first.status_code == 200, first.text
    replay = test_client.post(url, json=body, headers=headers)
    assert replay.json() == first.json()
    changed = test_client.post(url, json={**body, "prompt": "Different"}, headers=headers)
    assert changed.status_code == 409
    assert broadcast.await_count == 1


def test_viewer_can_inspect_but_not_control_interactive_sessions(client):
    test_client, db_url = client
    insert_guild(db_url, "g-view")
    insert_member(db_url, "g-view", "observer", role="viewer")
    headers = {"Authorization": f"Bearer {make_auth_token(db_url, 'observer', 'observer')}"}
    url = "/guilds/g-view"
    assert test_client.get(url, headers=headers).json()["can_start_interactive"] is False
    assert test_client.get(url, headers=_auth(db_url)).json()["can_start_interactive"] is True
    agent = f"{url}/agents/a-1/run"
    body = {"tool": "pi", "prompt": "Run tests"}
    assert test_client.post(agent, json=body, headers=headers).status_code == 403
    assert test_client.delete(agent, headers=headers).status_code == 403


def test_start_agent_run_isolates_standalone_runs_for_same_user(client):
    """Unrelated interactive runs must not share conversation history."""
    test_client, db_url = client
    insert_guild(db_url, "guildagent2")
    insert_worker(db_url, "guildagent2", "w-agent2a")
    insert_worker(db_url, "guildagent2", "w-agent2b")
    insert_agent(db_url, "guildagent2", "a-agent2a", worker_id="w-agent2a", state="idle")
    insert_agent(db_url, "guildagent2", "a-agent2b", worker_id="w-agent2b", state="idle")
    headers = _auth(db_url)

    first = test_client.post(
        "/guilds/guildagent2/agents/a-agent2a/run",
        json={"tool": "pi", "prompt": "first run"},
        headers=headers,
    )
    second = test_client.post(
        "/guilds/guildagent2/agents/a-agent2b/run",
        json={"tool": "pi", "prompt": "second run"},
        headers=headers,
    )
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text

    with _sync_session(db_url) as session:
        conv1 = session.scalar(
            select(task_conversation_id()).where(col(Task.id) == first.json()["taskId"])
        )
        conv2 = session.scalar(
            select(task_conversation_id()).where(col(Task.id) == second.json()["taskId"])
        )
    assert conv1 is not None
    assert conv2 is not None
    assert conv1 != conv2


@pytest.mark.parametrize("status", ["active", "archived", "closed"])
@pytest.mark.parametrize("explicit", [False, True])
def test_start_agent_run_uses_only_explicit_conversation_context(
    client, monkeypatch, status, explicit
):
    test_client, db_url = client
    guild_id = f"g-context-{status}-{explicit}"
    insert_guild(db_url, guild_id)
    insert_worker(db_url, guild_id, "w-" + guild_id)
    insert_agent(db_url, guild_id, "a-" + guild_id, worker_id="w-" + guild_id, state="idle")
    conversation_id = insert_conversation(db_url, guild_id, user_id="gh-user-test")
    with _sync_session(db_url) as session:
        conversation = session.get(Conversation, conversation_id)
        conversation.status = status
        session.commit()
    if explicit:
        insert_conversation(db_url, guild_id, user_id="gh-user-test")
    broadcast = AsyncMock()
    monkeypatch.setattr("routes.agents.broadcast_msg", broadcast)
    payload = {"tool": "pi", "prompt": "inspect this repo"}
    if explicit:
        payload["conversation_id"] = conversation_id

    response = test_client.post(
        f"/guilds/{guild_id}/agents/a-{guild_id}/run", json=payload, headers=_auth(db_url)
    )
    assert response.status_code == 200, response.text
    with _sync_session(db_url) as session:
        links = session.scalars(
            select(ConversationTask.conversation_id).where(
                ConversationTask.task_id == response.json()["taskId"]
            )
        ).all()
        assert len(links) == 1
        linked = session.get(Conversation, links[0])
        assert linked.guild_id == session.get(Conversation, conversation_id).guild_id
        assert linked.user_id == "gh-user-test"
        assert session.get(Conversation, conversation_id).status == status
    assert (links[0] == conversation_id) is explicit
    assert broadcast.call_args.args[1].conversationId == links[0]


@pytest.mark.parametrize("foreign", [False, True])
def test_start_agent_run_rejects_invalid_conversation_context(client, foreign):
    test_client, db_url = client
    guild_id = f"g-invalid-context-{foreign}"
    insert_guild(db_url, guild_id)
    insert_worker(db_url, guild_id, "w-" + guild_id)
    insert_agent(db_url, guild_id, "a-" + guild_id, worker_id="w-" + guild_id, state="idle")
    conversation_id = -1
    if foreign:
        insert_guild(db_url, guild_id + "-other")
        conversation_id = insert_conversation(db_url, guild_id + "-other", user_id="gh-user-test")

    response = test_client.post(
        f"/guilds/{guild_id}/agents/a-{guild_id}/run",
        json={"tool": "pi", "prompt": "inspect this repo", "conversation_id": conversation_id},
        headers=_auth(db_url),
    )
    assert response.status_code == 404, response.text
    with _sync_session(db_url) as session:
        assert session.scalar(select(Task).where(Task.worker_id == "w-" + guild_id)) is None


def test_resume_and_message_preserve_interactive_task_conversation(client, monkeypatch):
    test_client, db_url = client
    guild_id = "g-context-resume"
    insert_guild(db_url, guild_id)
    insert_worker(db_url, guild_id, "w-context-resume")
    insert_agent(db_url, guild_id, "a-context-resume", worker_id="w-context-resume", state="idle")
    headers = _auth(db_url)
    response = test_client.post(
        f"/guilds/{guild_id}/agents/a-context-resume/run",
        json={"tool": "pi", "prompt": "inspect this repo"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    task_id = response.json()["taskId"]
    with _sync_session(db_url) as session:
        conversation_id = session.scalar(select(task_conversation_id()).where(Task.id == task_id))
        task = session.get(Task, task_id)
        task.state = "awaiting-review"
        task.branch = "interactive-session"
        session.commit()
    assert conversation_id is not None
    insert_conversation(db_url, guild_id, user_id="gh-user-test")
    monkeypatch.setattr("routes.tasks.broadcast_msg", AsyncMock())
    monkeypatch.setitem(agent_owners, "a-context-resume", AsyncMock())
    monkeypatch.setattr("task_actions.send_ws_message", AsyncMock())

    for action, payload in [
        ("redirect", {"instructions": "continue the task"}),
        ("message", {"message": "check the tests too"}),
    ]:
        response = test_client.post(
            f"/guilds/{guild_id}/tasks/{task_id}/{action}", json=payload, headers=headers
        )
        assert response.status_code == 200, response.text
        with _sync_session(db_url) as session:
            if action == "redirect":
                agent = session.get(Agent, "a-context-resume")
                agent.current_task_id = task_id
                agent.state = "working"
                session.commit()
            assert session.scalars(
                select(ConversationTask.conversation_id).where(ConversationTask.task_id == task_id)
            ).all() == [conversation_id]
