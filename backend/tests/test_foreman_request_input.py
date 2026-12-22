"""Private Foreman requests use the same pending question as worker escalations."""

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from foreman import runner, tools
from foreman.ports import LLMResult
from helpers import (
    _sync_session,
    insert_conversation,
    insert_guild,
    insert_member,
    insert_task,
    make_auth_token,
)
from models import Guild, GuildMember, Message, Task, TaskEvent, link_conversation_task
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession
from test_foreman_run import _tool_use_block


@pytest.fixture
def request_task(client, monkeypatch, request):
    _, db_url = client
    guild = request.node.name
    insert_guild(db_url, guild)
    conversation = insert_conversation(db_url, guild, "gh-user-test")
    task = f"t-{guild}"
    insert_task(db_url, guild, task, user_id="gh-user-test", conversation_id=conversation)
    monkeypatch.setattr(tools, "broadcast_msg", AsyncMock())
    monkeypatch.setattr(tools, "send_task_alert", AsyncMock())

    def scheduled(coro, *, name):
        coro.close()
        # A separate connection must see the commit before the push is scheduled.
        with _sync_session(db_url) as db:
            assert db.scalar(select(TaskEvent.id).where(TaskEvent.task_id == task)) is not None

    monkeypatch.setattr(tools, "spawn", Mock(side_effect=scheduled))
    return guild, conversation, task


def _request(task, question="Which branch?", call_id="ask"):
    return _tool_use_block("request_input", call_id, {"task_id": task, "question": question})


@pytest.mark.parametrize("actor", ["gh-user-test", None])
async def test_request_input_private_and_once_per_task(client, request_task, monkeypatch, actor):
    api, db_url = client
    guild, conversation, task = request_task
    llm = AsyncMock(
        side_effect=[
            LLMResult([_request(task), _request(task, call_id="retry")], "tool_use", None),
            LLMResult([], "end_turn", None),
        ]
    )
    monkeypatch.setattr(runner, "HAS_ANTHROPIC", True)
    monkeypatch.setattr(runner, "_load_foreman_config", AsyncMock(return_value={}))
    monkeypatch.setattr(
        runner, "resolve_foreman_client", AsyncMock(return_value=(None, "anthropic", "fake"))
    )
    monkeypatch.setattr(runner.RealLLM, "call", llm)
    monkeypatch.setattr(runner, "broadcast_msg", AsyncMock())

    await runner._run_foreman_ai(guild, "Check task", user_id=actor, conversation_id=conversation)
    offered = {t["name"] for t in llm.await_args_list[0].kwargs["tools"]}
    assert "send_followup" in offered
    with _sync_session(db_url) as db:
        events = db.scalars(select(TaskEvent).where(TaskEvent.task_id == task)).all()
        messages = db.scalars(select(Message).where(Message.conversation_id == conversation)).all()
        assert all("Which branch?" not in f"{m.content} {m.meta}" for m in messages)
    if actor is None:
        # A legacy fallback to the guild owner must not authorize a private request.
        assert "request_input" not in offered
        assert not events and not messages
        tools.send_task_alert.assert_not_called()
        tools.broadcast_msg.assert_not_awaited()
        assert "initiating user" in runner.broadcast_msg.await_args.args[1].content
        return

    runner.broadcast_msg.assert_not_awaited()
    assert "request_input" in offered
    assert len(events) == 1 and events[0].event_type == "needs-input"
    assert json.loads(events[0].payload_json) == {"question": "Which branch?"}
    tools.send_task_alert.assert_called_once_with(guild, task, actor, "needs-input")
    tools.spawn.assert_called_once()
    notices = [call.args[1] for call in tools.broadcast_msg.await_args_list]
    assert [n.taskId for n in notices if n.type == "needs-input"] == [task]
    assert "Which branch?" not in str(notices)
    assert not any(getattr(n, "isError", False) for n in notices)
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    assert (
        api.get(f"/guilds/{guild}/tasks/inbox", headers=headers).json()[0]["question"]
        == "Which branch?"
    )
    monkeypatch.setattr("discord_notifier.notify_foreman_chat", AsyncMock())
    monkeypatch.setattr("routes.conversations.triggers.trigger_foreman", AsyncMock())
    monkeypatch.setattr("routes.conversations.reset_foreman_poll", Mock())
    reply = api.post(
        f"/api/guilds/{guild}/conversations/{conversation}/messages",
        headers=headers,
        json={"task_id": task, "content": "Use main"},
    )
    assert reply.status_code == 200
    assert api.get(f"/guilds/{guild}/tasks/inbox", headers=headers).json()[0]["question"] is None


async def test_request_input_commit_failure_is_private(request_task, monkeypatch):
    guild, conversation, task = request_task
    monkeypatch.setattr(
        AsyncSession, "commit", AsyncMock(side_effect=RuntimeError("Which branch?"))
    )
    result = await tools._exec_one_tool(
        guild, _request(task), "gh-user-test", conversation_id=conversation
    )
    assert result["is_error"] and "Which branch?" not in result["content"]
    tools.broadcast_msg.assert_not_awaited()
    tools.send_task_alert.assert_not_called()


async def test_request_input_does_not_replace_worker_question(client, request_task):
    _, db_url = client
    guild, conversation, task = request_task
    with _sync_session(db_url) as db:
        db.add(
            TaskEvent(
                task_id=task,
                event_type="needs-input",
                payload_json='{"question":"Worker?"}',
                created_at=datetime.now(UTC),
            )
        )
        db.commit()
    result = await tools._exec_one_tool(
        guild, _request(task), "gh-user-test", conversation_id=conversation
    )
    assert "already pending" in result["content"]
    with _sync_session(db_url) as db:
        event = db.scalars(select(TaskEvent).where(TaskEvent.task_id == task)).one()
        assert json.loads(event.payload_json) == {"question": "Worker?"}
    tools.broadcast_msg.assert_not_awaited()
    tools.send_task_alert.assert_not_called()


async def test_request_input_rejects_second_linked_conversation(client, request_task):
    _, db_url = client
    guild, primary, task = request_task
    second = insert_conversation(db_url, guild, "gh-user-test")
    with _sync_session(db_url) as db:
        db.execute(link_conversation_task(second, task))
        db.commit()
    result = await tools._exec_one_tool(
        guild, _request(task), "gh-user-test", conversation_id=second
    )
    assert result["is_error"]
    tools.broadcast_msg.assert_not_awaited()
    tools.send_task_alert.assert_not_called()
    result = await tools._exec_one_tool(
        guild, _request(task), "gh-user-test", conversation_id=primary
    )
    assert not result.get("is_error")
    tools.send_task_alert.assert_called_once_with(guild, task, "gh-user-test", "needs-input")


async def test_request_input_rejects_invalid_scope_and_inactive_tasks(client, request_task):
    _, db_url = client
    guild, conversation, task = request_task
    owner = "gh-user-test"
    other = insert_conversation(db_url, guild, owner)
    insert_member(db_url, guild, "peer")
    peer = insert_conversation(db_url, guild, "peer")
    insert_task(db_url, guild, "t-peer-thread", user_id=owner, conversation_id=peer)
    insert_task(db_url, guild, "t-peer-task", user_id="peer", conversation_id=conversation)
    insert_task(db_url, guild, "t-unowned-input", conversation_id=conversation)
    insert_guild(db_url, "other-input-guild")
    insert_task(
        db_url, "other-input-guild", "t-foreign-input", user_id=owner, conversation_id=conversation
    )
    for target, actor, cid, question in [
        (task, owner, conversation, "  "),
        (task, owner, conversation, 42),
        (task, None, conversation, "Ask?"),
        ("t-peer-task", owner, conversation, "Ask?"),
        ("t-unowned-input", owner, conversation, "Ask?"),
        ("t-peer-thread", owner, peer, "Ask?"),
        (task, owner, None, "Ask?"),
        (task, owner, other, "Ask?"),
        ("t-foreign-input", owner, conversation, "Ask?"),
    ]:
        result = await tools._exec_one_tool(
            guild, _request(target, question), actor, conversation_id=cid
        )
        assert result["is_error"]
    for state, finished in [("done", None), ("working", datetime.now(UTC))]:
        with _sync_session(db_url) as db:
            row = db.get(Task, task)
            row.state, row.finished_at = state, finished
            db.commit()
        result = await tools._exec_one_tool(
            guild, _request(task), owner, conversation_id=conversation
        )
        assert result["is_error"]
    tools.broadcast_msg.assert_not_awaited()
    tools.send_task_alert.assert_not_called()
    with _sync_session(db_url) as db:
        assert db.scalar(select(TaskEvent.id).where(TaskEvent.task_id == task)) is None


@pytest.mark.parametrize("removed", [Guild, GuildMember])
async def test_request_input_requires_live_guild_and_membership(client, request_task, removed):
    _, db_url = client
    guild, conversation, task = request_task
    with _sync_session(db_url) as db:
        row = db.scalar(select(Guild).where(Guild.slug == guild))
        if removed is GuildMember:
            row = db.scalar(select(GuildMember).where(GuildMember.guild_id == row.id))
        row.deleted_at = datetime.now(UTC)
        db.commit()
    result = await tools._exec_one_tool(
        guild, _request(task), "gh-user-test", conversation_id=conversation
    )
    assert result["is_error"]
    tools.broadcast_msg.assert_not_awaited()
    tools.send_task_alert.assert_not_called()
