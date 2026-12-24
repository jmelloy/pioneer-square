"""Opt-in scope routing must not change actor authority or legacy defaults."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import database
import pytest
from foreman import runner, triggers
from foreman.execution_scope import ExecutionScope, resolve_execution_scope
from foreman.run import ForemanRun, RunConfig
from helpers import insert_guild, insert_member
from models import Conversation, ConversationTask
from sqlmodel import select
from test_conversation_execution_scope import _work
from test_foreman_run import (
    FakeLLM,
    RecordingJournal,
    ScriptedToolExecutor,
    _text_block,
    _tool_use_block,
)


async def test_pins_task_scope_without_latest_user_fallback(client):
    _, db_url = client
    slug, (first, second) = await _work(db_url)
    scope = await resolve_execution_scope(
        slug,
        conversation_id=None,
        task_id="t-scope-first",
        user_id="different-actor",
        is_human=False,
        trigger="task-complete",
    )
    assert scope == ExecutionScope(slug, first)
    with pytest.raises(ValueError, match="not attached"):
        await resolve_execution_scope(
            slug,
            conversation_id=second,
            task_id="t-scope-first",
            user_id=None,
            is_human=False,
            trigger="task-complete",
        )
    async with database.AsyncSessionLocal() as db:
        binding = (
            await db.exec(
                select(ConversationTask).where(
                    ConversationTask.conversation_id == first,
                    ConversationTask.task_id == "t-scope-first",
                )
            )
        ).one()
        await db.delete(binding)
        await db.commit()
    with pytest.raises(ValueError, match="binding repair"):
        await resolve_execution_scope(
            slug,
            conversation_id=None,
            task_id="t-scope-first",
            user_id="scope-owner",
            is_human=False,
            trigger="task-complete",
        )


async def test_rejects_foreign_guild_and_private_conversation(client):
    _, db_url = client
    slug, (first, _) = await _work(db_url)
    insert_member(db_url, slug, "member")
    with pytest.raises(ValueError, match="owned by another"):
        await resolve_execution_scope(
            slug,
            conversation_id=first,
            task_id=None,
            user_id="member",
            is_human=True,
            trigger="conversation-message",
        )
    insert_guild(db_url, "foreign-scope-guild")
    for task_id, conversation_id in [("t-scope-first", None), (None, first)]:
        with pytest.raises(ValueError, match="does not belong to guild"):
            await resolve_execution_scope(
                "foreign-scope-guild",
                conversation_id=conversation_id,
                task_id=task_id,
                user_id=None,
                is_human=False,
                trigger="task-complete",
            )
    with pytest.raises(ValueError, match="Unknown Foreman guild"):
        await resolve_execution_scope(
            "missing-guild",
            conversation_id=first,
            task_id=None,
            user_id=None,
            is_human=False,
            trigger="conversation-message",
        )


@pytest.mark.parametrize("shared", [False, True])
async def test_scope_locks_not_actor_locks(monkeypatch, shared):
    monkeypatch.setenv("FOREMAN_SCOPE_ROUTING_ENABLED", "true")
    runner._guild_locks.clear()
    runner._human_queues.clear()
    entered = asyncio.Event()
    release = asyncio.Event()
    actors = []

    async def resolve(guild_id, **kwargs):
        return ExecutionScope(guild_id, kwargs["conversation_id"])

    async def execute(*args, **kwargs):
        actors.append(args[3])
        entered.set()
        await release.wait()

    with (
        patch.object(runner, "resolve_execution_scope", side_effect=resolve),
        patch.object(runner, "_run_foreman_ai", side_effect=execute),
    ):
        first = asyncio.create_task(
            runner.run_foreman_ai(
                "guild",
                "first",
                user_id="actor-one",
                conversation_id=1,
                is_human=True,
            )
        )
        await entered.wait()
        second = asyncio.create_task(
            runner.run_foreman_ai(
                "guild",
                "second",
                user_id="actor-two" if shared else "actor-one",
                conversation_id=1 if shared else 2,
                is_human=True,
            )
        )
        await asyncio.sleep(0)
        assert len(actors) == (1 if shared else 2)
        release.set()
        await asyncio.gather(first, second)
    assert actors == ["actor-one", "actor-two" if shared else "actor-one"]
    assert not runner._guild_locks
    assert not runner._human_queues


async def test_guild_scope_fresh_and_tool_free():
    history = SimpleNamespace(load_for_llm=AsyncMock(side_effect=AssertionError("history replay")))
    llm = FakeLLM([[_text_block("Capacity checked")]])
    run = ForemanRun(
        RunConfig("guild", None, None, "worker-online", 2, guild_scope=True),
        llm=llm,
        tools=ScriptedToolExecutor({}),
        journal=RecordingJournal(),
        history=history,
    )
    await run.execute("Worker online", system_blocks=[], state_preamble="", audit_system="")
    assert llm.calls[0]["tools"] == []
    history.load_for_llm.assert_not_called()
    malicious = FakeLLM([[_tool_use_block("send_followup", "tool", {})]])
    run._llm = malicious
    with pytest.raises(ValueError, match="cannot execute tools"):
        await run.execute("Worker online", system_blocks=[], state_preamble="", audit_system="")


async def test_worker_routes_once_to_guild_and_new_chat_pins_created_scope(monkeypatch):
    monkeypatch.setenv("FOREMAN_SCOPE_ROUTING_ENABLED", "true")
    calls = []

    def spawn(coro, **kwargs):
        coro.close()

    async def execute(*args, **kwargs):
        calls.append(kwargs)

    with (
        patch.object(triggers, "spawn", side_effect=spawn),
        patch.object(triggers, "ensure_membership", AsyncMock()),
        patch.object(
            triggers,
            "resolve_execution_scope",
            AsyncMock(
                side_effect=lambda guild_id, **kwargs: ExecutionScope(
                    guild_id, kwargs["conversation_id"]
                )
            ),
        ),
        patch.object(triggers, "run_foreman_ai", side_effect=execute) as run,
        patch.object(
            triggers, "ensure_conversation", AsyncMock(return_value=SimpleNamespace(id=7))
        ) as ensure,
    ):
        await triggers.trigger_foreman("guild", "worker-online", "Worker online")
        assert run.call_count == 1
        assert run.call_args.kwargs["conversation_id"] is None
        ensure.assert_not_called()
        await triggers.trigger_foreman("guild", "chat", "New question", user_id="actor")
        assert run.call_args.kwargs["conversation_id"] == 7
        ensure.assert_awaited_once_with("guild", "actor", "New question", force_new=True)


async def test_shared_conversation_accepts_member_without_replacing_actor(client):
    _, db_url = client
    slug, (first, _) = await _work(db_url)
    insert_member(db_url, slug, "member")
    async with database.AsyncSessionLocal() as db:
        conversation = await db.get(Conversation, first)
        conversation.user_id = None
        db.add(conversation)
        await db.commit()
    scope = await resolve_execution_scope(
        slug,
        conversation_id=first,
        task_id=None,
        user_id="member",
        is_human=True,
        trigger="conversation-message",
    )
    execute = AsyncMock()
    with (
        patch.object(runner, "HAS_ANTHROPIC", True),
        patch.object(
            runner, "_get_guild_user_id", AsyncMock(side_effect=AssertionError("owner inferred"))
        ),
        patch.object(runner, "_load_foreman_config", AsyncMock(return_value={})),
        patch.object(
            runner, "resolve_foreman_client", AsyncMock(return_value=(None, "anthropic", "fake"))
        ),
        patch.object(
            runner, "ForemanRun", return_value=SimpleNamespace(execute=execute)
        ) as factory,
    ):
        await runner._run_foreman_ai(
            slug,
            "Question",
            user_id="member",
            trigger="conversation-message",
            execution_scope=scope,
            is_human=True,
        )
    cfg = factory.call_args.args[0]
    assert cfg.user_id == "member"
    assert cfg.conversation_id == first
    assert factory.call_args.kwargs["journal"]._reply.user_id == "member"
    assert factory.call_args.kwargs["llm"].user_id == "member"


@pytest.mark.parametrize("actor", [None, "member"])
async def test_conversation_tool_authority_uses_actor_not_scope_owner(actor):
    history = SimpleNamespace(
        load_for_llm=AsyncMock(return_value=[{"role": "user", "content": "Work"}])
    )
    tools = SimpleNamespace(
        exec=AsyncMock(
            return_value=[{"type": "tool_result", "tool_use_id": "call", "content": "ok"}]
        )
    )
    run = ForemanRun(
        RunConfig("guild", actor, None, "conversation-message", 2, conversation_id=7),
        llm=FakeLLM([[_tool_use_block("read_task", "call", {})], [_text_block("Done")]]),
        tools=tools,
        journal=RecordingJournal(),
        history=history,
    )
    await run.execute("Work", system_blocks=[], state_preamble="", audit_system="")
    assert tools.exec.await_args.kwargs == {"user_id": actor, "conversation_id": 7}
    history.load_for_llm.assert_awaited_once_with(
        "guild", actor, 7, token_budget=run._message_budget([], run._request_tools())
    )


async def test_queued_failure_does_not_resolve_latest_conversation():
    scope = ExecutionScope("guild", None)
    turn = runner._QueuedHumanTurn(
        "guild", "Check capacity", "", "actor", None, "now", execution_scope=scope
    )
    db = SimpleNamespace(close=AsyncMock())
    text = AsyncMock()
    with (
        patch.object(runner, "get_db", AsyncMock(return_value=db)),
        patch.object(runner, "get_guild_pk", AsyncMock(return_value=1)),
        patch.object(
            runner, "resolve_conversation_id", AsyncMock(side_effect=AssertionError("latest"))
        ),
        patch.object(runner, "TurnJournal", return_value=SimpleNamespace(text=text)) as factory,
    ):
        await runner._notify_queued_turn_failure(scope.lock_key, turn, ValueError("failed"))
    assert factory.call_args.kwargs["user_id"] == "actor"
    reply = factory.call_args.kwargs["reply"]
    assert reply.conversation_id is None
    assert reply.user_id is None
    text.assert_awaited_once()


async def test_member_task_followup_preserves_existing_access(client):
    _, db_url = client
    slug, (first, _) = await _work(db_url)
    insert_member(db_url, slug, "member")
    scope = await resolve_execution_scope(
        slug,
        conversation_id=None,
        task_id="t-scope-first",
        user_id="member",
        is_human=True,
        trigger="user-followup",
    )
    assert scope.conversation_id == first


async def test_dispatch_rejects_unknown_external_actor_before_creating_conversation(
    client, monkeypatch
):
    from fastapi import HTTPException

    _, db_url = client
    slug, _ = await _work(db_url)
    monkeypatch.setenv("FOREMAN_SCOPE_ROUTING_ENABLED", "true")
    with patch.object(triggers, "ensure_conversation", AsyncMock()) as ensure:
        with pytest.raises(HTTPException) as failure:
            await triggers.trigger_foreman(
                slug, "chat", "External request", user_id="remote.example"
            )
    assert failure.value.status_code == 403
    ensure.assert_not_called()


@pytest.mark.parametrize(
    "queued_trigger,admitted",
    [
        ("worker-online", True),
        ("github-event-observer", True),
        ("task-complete", False),
        ("github-event", False),
    ],
)
def test_human_priority_only_coalesces_reconstructible_events(
    monkeypatch, queued_trigger, admitted
):
    monkeypatch.setattr(runner, "_HUMAN_QUEUE_MAX", 1)
    scope = ExecutionScope("guild", 1)
    runner._human_queues.clear()
    try:
        runner._enqueue_human_turn(
            scope.lock_key,
            "guild",
            "event",
            "",
            None,
            None,
            trigger=queued_trigger,
            execution_scope=scope,
        )
        if admitted:
            runner._enqueue_human_turn(
                scope.lock_key,
                "guild",
                "human",
                "",
                "actor",
                None,
                execution_scope=scope,
                is_human=True,
            )
            assert runner._human_queues[scope.lock_key][0].human_message == "human"
        else:
            with pytest.raises(ValueError, match="queue is full"):
                runner._enqueue_human_turn(
                    scope.lock_key,
                    "guild",
                    "human",
                    "",
                    "actor",
                    None,
                    execution_scope=scope,
                    is_human=True,
                )
            assert runner._human_queues[scope.lock_key][0].human_message == "event"
    finally:
        runner._human_queues.clear()


def test_scoped_queue_overflow_never_evicts_human(monkeypatch):
    monkeypatch.setattr(runner, "_HUMAN_QUEUE_MAX", 1)
    scope = ExecutionScope("guild", 1)
    runner._human_queues.clear()
    try:
        runner._enqueue_human_turn(
            scope.lock_key,
            "guild",
            "first",
            "",
            "actor",
            None,
            execution_scope=scope,
            is_human=True,
        )
        with pytest.raises(ValueError, match="queue is full"):
            runner._enqueue_human_turn(
                scope.lock_key,
                "guild",
                "second",
                "",
                "actor",
                None,
                execution_scope=scope,
                is_human=True,
            )
        assert runner._human_queues[scope.lock_key][0].human_message == "first"
    finally:
        runner._human_queues.clear()
