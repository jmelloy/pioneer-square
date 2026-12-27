"""Guild-wide Foreman activity goes to one shared Guild conversation."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import database as database_module
import foreman.conversation_maintenance as conversation_maintenance
import pytest
from auth_deps import get_guild_pk
from fastapi import HTTPException
from foreman import runner, triggers
from foreman.constants import FOREMAN_CONTEXT_TOKEN_BUDGET
from foreman.conversation_service import get_or_create_guild_conversation
from foreman.journal import ForemanReply, TurnJournal
from foreman.ports import SystemClock
from helpers import insert_conversation, insert_guild
from models import Conversation, ForemanTurn
from routes.conversations import (
    clear_conversation_foreman_history,
    get_conversation_context,
    get_conversation_foreman_history,
)
from test_turn_journal import _fetch_messages, _InlineScheduler, _RecordingEvents
from test_turn_journal import db_session as db_session  # noqa: F401 — fixture re-export


async def _guild_pk(slug: str) -> int:
    async with database_module.AsyncSessionLocal() as db:
        pk = await get_guild_pk(db, slug)
    assert pk is not None
    return pk


async def _guild_conversation(slug: str) -> Conversation:
    async with database_module.AsyncSessionLocal() as db:
        conversation = await get_or_create_guild_conversation(db, await _guild_pk(slug))
        await db.commit()
    return conversation


async def test_guild_conversation_is_created_once_and_shared(db_session):
    insert_guild(db_session, "g-shared")
    first, second = await asyncio.gather(
        _guild_conversation("g-shared"), _guild_conversation("g-shared")
    )
    assert first.id == second.id
    assert first.kind == "guild"
    assert first.user_id is None
    assert first.status == "active"


@pytest.mark.parametrize("event", ["worker-online", "worker-offline"])
async def test_worker_event_runs_foreman_once(db_session, monkeypatch, event):
    insert_guild(db_session, "g-once")
    for user in ["a", "b", None]:
        insert_conversation(db_session, "g-once", user)
    run = AsyncMock()
    monkeypatch.setattr(triggers, "run_foreman_ai", run)
    pending = []
    monkeypatch.setattr(triggers, "spawn", lambda coro, **kwargs: pending.append(coro))

    await triggers.trigger_foreman("g-once", event, "worker availability changed")
    await asyncio.gather(*pending)

    run.assert_awaited_once()
    assert run.call_args.kwargs["conversation_id"] is None


async def _run_unscoped(slug: str, trigger: str, *, task_id: str | None = None):
    with (
        patch.object(runner, "HAS_ANTHROPIC", True),
        patch.object(runner, "_load_foreman_config", AsyncMock(return_value={})),
        patch.object(
            runner, "resolve_foreman_client", AsyncMock(return_value=(None, "anthropic", "fake"))
        ),
        patch.object(
            runner, "ForemanRun", return_value=SimpleNamespace(execute=AsyncMock())
        ) as factory,
    ):
        await runner._run_foreman_ai(slug, "notice", trigger=trigger, task_id=task_id)
    return factory


@pytest.mark.parametrize("trigger", ["worker-offline", "periodic-check"])
async def test_guild_wide_run_posts_to_guild_conversation(db_session, trigger):
    insert_guild(db_session, "g-route")
    owner_conversation = insert_conversation(db_session, "g-route", "gh-user-test")

    factory = await _run_unscoped("g-route", trigger)

    guild = await _guild_conversation("g-route")
    assert guild.id != owner_conversation
    cfg = factory.call_args.args[0]
    reply = factory.call_args.kwargs["journal"]._reply
    # The board stays guild-wide; only the narration moves.
    assert cfg.conversation_id is None
    assert cfg.stateless_history is True
    assert reply.conversation_id == guild.id
    assert reply.user_id is None


async def test_stale_guild_conversation_is_not_archived(db_session):
    insert_guild(db_session, "g-keep")
    guild = await _guild_conversation("g-keep")
    async with database_module.AsyncSessionLocal() as db:
        row = await db.get(Conversation, guild.id)
        row.updated_at = datetime.now(UTC) - timedelta(days=30)
        db.add(row)
        await db.commit()

    summary = await conversation_maintenance._sweep_conversations_once("g-keep")

    assert summary["archived"] == 0
    async with database_module.AsyncSessionLocal() as db:
        assert (await db.get(Conversation, guild.id)).status == "active"


async def test_context_endpoint_reports_tokens_and_budget(db_session):
    insert_guild(db_session, "g-ctx")
    guild = await _guild_conversation("g-ctx")
    async with database_module.AsyncSessionLocal() as db:
        out = await get_conversation_context("g-ctx", guild.id, "anyone", db)
    assert out.tokens == 0
    assert out.budget == FOREMAN_CONTEXT_TOKEN_BUDGET


async def test_context_endpoint_rejects_other_users_conversation(db_session):
    insert_guild(db_session, "g-ctx-private")
    cid = insert_conversation(db_session, "g-ctx-private", "owner")
    async with database_module.AsyncSessionLocal() as db:
        with pytest.raises(HTTPException) as exc:
            await get_conversation_context("g-ctx-private", cid, "intruder", db)
    assert exc.value.status_code == 403


async def test_live_automated_text_carries_source(db_session):
    insert_guild(db_session, "g-source")
    guild_pk = await _guild_pk("g-source")
    events = _RecordingEvents()
    journal = TurnJournal(
        guild_id="g-source",
        guild_pk=guild_pk,
        user_id=None,
        reply=ForemanReply(
            guild_id="g-source",
            user_id=None,
            task_id=None,
            discord_task_id=None,
            discord_channel_id=None,
            automated=True,
        ),
        events=events,
        scheduler=_InlineScheduler(),
        clock=SystemClock(),
    )

    await journal.text("Worker w-1 disconnected.")

    ((_, live),) = events.broadcast_msg_calls
    (saved,) = await _fetch_messages(guild_pk)
    assert live.source == "foreman-automated"
    assert saved.source == "foreman-automated"


async def _add_turns(guild_pk: int, conversation_id: int, user_id: str, count: int) -> None:
    async with database_module.AsyncSessionLocal() as db:
        db.add_all(
            ForemanTurn(
                guild_id=guild_pk,
                conversation_id=conversation_id,
                user_id=user_id,
                role="user",
                content_json=json.dumps(f"message {i}"),
                created_at=datetime.now(UTC),
            )
            for i in range(count)
        )
        await db.commit()


async def test_debug_and_clear_apply_to_one_conversation(db_session):
    insert_guild(db_session, "g-dbg")
    guild_pk = await _guild_pk("g-dbg")
    kept = insert_conversation(db_session, "g-dbg", "owner")
    cleared = insert_conversation(db_session, "g-dbg", "owner")
    await _add_turns(guild_pk, kept, "owner", 2)
    await _add_turns(guild_pk, cleared, "owner", 3)

    async with database_module.AsyncSessionLocal() as db:
        history = await get_conversation_foreman_history("g-dbg", cleared, "owner", db)
        assert history["total"] == 3
        assert await clear_conversation_foreman_history("g-dbg", cleared, "owner", db) == {
            "removed": 3
        }
        assert (await get_conversation_foreman_history("g-dbg", cleared, "owner", db))["total"] == 0
        assert (await get_conversation_foreman_history("g-dbg", kept, "owner", db))["total"] == 2


async def test_clear_history_rejects_other_users_conversation(db_session):
    insert_guild(db_session, "g-dbg-private")
    cid = insert_conversation(db_session, "g-dbg-private", "owner")
    async with database_module.AsyncSessionLocal() as db:
        with pytest.raises(HTTPException) as exc:
            await clear_conversation_foreman_history("g-dbg-private", cid, "intruder", db)
    assert exc.value.status_code == 403
