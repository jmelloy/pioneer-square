"""Unit tests for inbound Discord message routing (#885).

Exercises ``discord.router.resolve_session`` against a real DB — the single
``discord_thread_bindings`` table plus ``discord_channel_guilds`` — for every
subject type it dispatches on, including the regression case: a message
posted in a task's live-stream thread (``"task_stream"`` binding) used to have
nowhere to route to and was silently dropped.
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from discord import router  # noqa: E402
from discord.bindings import subject_values  # noqa: E402
from helpers import _sync_session, insert_guild, insert_task  # noqa: E402
from models import (  # noqa: E402
    ConversationBinding,
    DiscordChannelGuild,
    DiscordThreadBinding,
    User,
)
from sqlmodel import col, select  # noqa: E402


def _insert_binding(db_url: str, subject_type: str, subject_key: str, thread_id: str) -> None:
    with _sync_session(db_url) as session:
        if subject_type in {"task_stream", "issue", "pr"}:
            session.add(
                ConversationBinding(
                    **subject_values(subject_type, subject_key),
                    discord_thread_id=thread_id,
                    created_at=datetime.now(UTC),
                    last_message_at=datetime.now(UTC),
                )
            )
        else:
            session.add(
                DiscordThreadBinding(
                    subject_type=subject_type,
                    subject_key=subject_key,
                    thread_id=thread_id,
                    created_at=datetime.now(UTC),
                )
            )
        session.commit()


def _insert_channel_guild(
    db_url: str, channel_id: str, guild_id: str, discord_guild_id: str = "discord-guild-1"
) -> None:
    with _sync_session(db_url) as session:
        session.add(
            DiscordChannelGuild(
                discord_guild_id=discord_guild_id,
                discord_channel_id=channel_id,
                ps_guild_id=guild_id,
                created_at=datetime.now(UTC),
            )
        )
        session.commit()


@pytest.mark.asyncio
async def test_resolve_session_routes_task_stream_thread(client):
    """Regression for #885: a task_stream binding resolves to that task — no longer dropped."""
    _test_client, db_url = client
    insert_guild(db_url, "g-router1")
    insert_task(db_url, "g-router1", "t-router1", state="working")
    _insert_binding(db_url, "task_stream", "t-router1", "thread-stream-1")

    session = await router.resolve_session("thread-stream-1")

    assert session == ("g-router1", "t-router1")


@pytest.mark.asyncio
async def test_resolve_session_routes_issue_thread_to_most_recent_task(client):
    """An issue binding routes to the most recently created task linked to that issue/PR."""
    _test_client, db_url = client
    insert_guild(db_url, "g-router2")
    insert_task(
        db_url,
        "g-router2",
        "t-router2-old",
        state="merged",
        issue_repo="org/repo",
        issue_number=99,
    )
    insert_task(
        db_url,
        "g-router2",
        "t-router2-new",
        state="working",
        issue_repo="org/repo",
        issue_number=99,
    )
    _insert_binding(db_url, "issue", "org/repo#99", "thread-issue-1")

    session = await router.resolve_session("thread-issue-1")

    assert session == ("g-router2", "t-router2-new")


@pytest.mark.asyncio
async def test_resolve_session_foreman_daily_thread_has_no_task(client):
    """A legacy foreman_daily binding routes to the guild with no task scoping."""
    _test_client, db_url = client
    _insert_binding(db_url, "foreman_daily", "g-router3:2026-07-04", "thread-daily-1")

    session = await router.resolve_session("thread-daily-1")

    assert session == ("g-router3", None)


@pytest.mark.asyncio
async def test_resolve_session_falls_back_to_wired_channel(client):
    """A plain wired channel (no thread binding at all) routes as general chat."""
    _test_client, db_url = client
    _insert_channel_guild(db_url, "channel-plain-1", "g-router4")

    session = await router.resolve_session("channel-plain-1")

    assert session == ("g-router4", None)


@pytest.mark.asyncio
async def test_resolve_session_unresolvable_channel_returns_none(client):
    """A channel with no binding and no /join-channel wiring has nowhere to route."""
    _test_client, _db_url = client

    session = await router.resolve_session("channel-unknown-1")

    assert session is None


@pytest.mark.asyncio
async def test_resolve_session_conversation_resolves_via_discord_thread_id_directly(client):
    """Issue #1288: a conversation thread routes via Conversation.discord_thread_id
    directly, with no discord_thread_bindings row at all — the Conversation-first
    primary path, distinct from the legacy/fallback binding-table lookups exercised
    by the other subject types above."""
    import database as database_module
    from auth_deps import get_guild_pk
    from foreman.conversation_service import get_or_create_active_conversation

    _test_client, db_url = client
    insert_guild(db_url, "g-router-conv1")

    async with database_module.AsyncSessionLocal() as db:
        guild_pk = await get_guild_pk(db, "g-router-conv1")
        conv, _ = await get_or_create_active_conversation(db, guild_pk, "user-conv1")
        conv.discord_thread_id = "discord-thread-conv1"
        db.add(conv)
        await db.commit()

    session = await router.resolve_session("discord-thread-conv1")

    assert session == ("g-router-conv1", None)


@pytest.mark.asyncio
async def test_resolve_session_conversation_fallback_when_superseded(client):
    """A Discord thread bound in discord_thread_bindings under an older Foreman
    Thread that a newer one has since superseded (so Conversation.discord_thread_id
    no longer points at it) still routes, via the Thread-id-keyed fallback."""
    import database as database_module
    from auth_deps import get_guild_pk
    from models import Conversation, Thread

    _test_client, db_url = client
    insert_guild(db_url, "g-router-conv2")

    async with database_module.AsyncSessionLocal() as db:
        guild_pk = await get_guild_pk(db, "g-router-conv2")
        now = datetime.now(UTC)
        conversation = Conversation(
            guild_id=guild_pk,
            user_id="user-conv2",
            created_at=now,
            updated_at=now,
            status="active",
            # A newer thread has already superseded the one bound below, so
            # the Conversation's own discord_thread_id points elsewhere.
            discord_thread_id="discord-thread-new1",
        )
        db.add(conversation)
        await db.flush()
        old_thread = Thread(
            id="th-superseded1",
            conversation_id=conversation.id,
            status="archived",
            discord_thread_id="discord-thread-old1",
            created_at=now,
            updated_at=now,
        )
        db.add(old_thread)
        await db.commit()

    _insert_binding(db_url, "conversation", "th-superseded1", "discord-thread-old1")

    session = await router.resolve_session("discord-thread-old1")

    assert session == ("g-router-conv2", None)


@pytest.mark.asyncio
async def test_persist_inbound_message_finds_conversation_by_discord_thread_id(client):
    """Issue #1278: a reply posted into an existing (even archived) Discord
    thread is attributed to the Conversation bound to it via
    ``Conversation.discord_thread_id``, reactivating the thread rather than
    forking a new one via the (guild, user) active-thread heuristic."""
    import database as database_module
    from discord.thread_mirror import _stamp_discord_thread_id
    from foreman.conversation_service import get_or_create_active_conversation
    from models import Conversation, Message
    from sqlmodel import col, select

    _test_client, db_url = client
    insert_guild(db_url, "g-persist1")
    from auth_deps import get_guild_pk

    async with database_module.AsyncSessionLocal() as db:
        guild_pk = await get_guild_pk(db, "g-persist1")
        created, _ = await get_or_create_active_conversation(db, guild_pk, "user-persist-1")

    await _stamp_discord_thread_id(created.id, "discord-thread-persist-1")

    # Foreman's idle sweep already archived this conversation.
    async with database_module.AsyncSessionLocal() as db:
        conversation = await db.get(Conversation, created.id)
        conversation.status = "archived"
        db.add(conversation)
        await db.commit()

    with patch("discord.thread_mirror.on_thread_updated", new=AsyncMock()):
        await router._persist_inbound_message(
            "g-persist1",
            "still there?",
            user_id="user-persist-1",
            task_id=None,
            discord_thread_id="discord-thread-persist-1",
        )

    async with database_module.AsyncSessionLocal() as db:
        result = await db.exec(select(Message).where(col(Message.content) == "still there?"))
        message = result.first()
        reactivated_conversation = await db.get(Conversation, conversation.id)

    assert message is not None
    assert message.conversation_id == conversation.id
    assert reactivated_conversation.status == "active"


@pytest.mark.asyncio
async def test_persist_inbound_message_reply_in_bound_thread_without_author(client):
    """A reply in a Conversation-bound Discord thread is attributed to that
    Conversation even when the author didn't resolve to a Pioneer Square user
    (``user_id=None``) — previously such replies were persisted with no
    ``conversation_id`` and never showed up in the thread."""
    import database as database_module
    from auth_deps import get_guild_pk
    from discord.thread_mirror import _stamp_discord_thread_id
    from foreman.conversation_service import get_or_create_active_conversation
    from models import Message
    from sqlmodel import col, select

    _test_client, db_url = client
    insert_guild(db_url, "g-persist-bot")
    async with database_module.AsyncSessionLocal() as db:
        guild_pk = await get_guild_pk(db, "g-persist-bot")
        conversation, _ = await get_or_create_active_conversation(db, guild_pk, "user-persist-bot")
        conversation_id = conversation.id
    await _stamp_discord_thread_id(conversation_id, "discord-thread-persist-bot")

    with patch("discord.thread_mirror.on_thread_updated", new=AsyncMock()):
        returned = await router._persist_inbound_message(
            "g-persist-bot",
            "bot reply",
            user_id=None,
            task_id=None,
            discord_thread_id="discord-thread-persist-bot",
        )

    async with database_module.AsyncSessionLocal() as db:
        result = await db.exec(select(Message).where(col(Message.content) == "bot reply"))
        message = result.first()

    assert message is not None
    assert message.conversation_id == conversation_id == returned


@pytest.mark.asyncio
async def test_persist_inbound_message_top_level_starts_new_conversation(client):
    """Issue #1296: a top-level message — one that doesn't land in a Discord
    thread already bound to a Conversation — always starts a brand-new
    Conversation, even though this user already has an active one. Without
    this, ``ensure_conversation``'s (guild, user) get-or-create would
    silently fold the new message into whatever conversation happened to
    already be open."""
    import database as database_module
    from auth_deps import get_guild_pk
    from foreman.conversation_service import get_or_create_active_conversation
    from models import Message
    from sqlmodel import col, select

    _test_client, db_url = client
    insert_guild(db_url, "g-toplevel1")

    async with database_module.AsyncSessionLocal() as db:
        guild_pk = await get_guild_pk(db, "g-toplevel1")
        existing_conversation, _ = await get_or_create_active_conversation(
            db, guild_pk, "user-tl-1"
        )
        existing_conversation_id = existing_conversation.id

    with patch("discord.thread_mirror.on_conversation_created", new=AsyncMock()):
        await router._persist_inbound_message(
            "g-toplevel1",
            "hey, unrelated new topic",
            user_id="user-tl-1",
            task_id=None,
            # A plain wired channel, not any existing Conversation's bound thread.
            discord_thread_id="channel-main-1",
        )

    async with database_module.AsyncSessionLocal() as db:
        result = await db.exec(
            select(Message).where(col(Message.content) == "hey, unrelated new topic")
        )
        message = result.first()

    assert message is not None
    assert message.conversation_id is not None
    assert message.conversation_id != existing_conversation_id


@pytest.mark.asyncio
async def test_persist_inbound_message_broadcast_carries_conversation_id(client):
    """The live ``ChatMsg`` broadcast for a conversation's very first message
    must carry the same ``conversationId`` stamped on the persisted row —
    the frontend attaches messages to a Conversation by that field, so
    omitting it left the first message orphaned until a reload."""
    import database as database_module
    from models import Message
    from sqlmodel import col, select

    _test_client, db_url = client
    insert_guild(db_url, "g-bcast-conv")

    broadcast = AsyncMock()
    with (
        patch("discord.thread_mirror.on_conversation_created", new=AsyncMock()),
        patch("events.broadcast_msg", new=broadcast),
    ):
        returned = await router._persist_inbound_message(
            "g-bcast-conv", "first message", user_id="user-bc-1", task_id=None
        )

    async with database_module.AsyncSessionLocal() as db:
        result = await db.exec(select(Message).where(col(Message.content) == "first message"))
        message = result.first()

    assert message is not None and message.conversation_id is not None
    assert returned == message.conversation_id
    sent = broadcast.await_args.args[1]
    assert sent.conversationId == message.conversation_id


@pytest.mark.asyncio
async def test_persist_inbound_message_stores_discord_author(client):
    """#1492: the Discord author's name and CDN avatar ride along in meta (so
    history shows them) and on the live broadcast."""
    import json

    import database as database_module
    from models import Message
    from sqlmodel import col, select

    _test_client, db_url = client
    insert_guild(db_url, "g-author")
    broadcast = AsyncMock()
    with (
        patch("discord.thread_mirror.on_conversation_created", new=AsyncMock()),
        patch("events.broadcast_msg", new=broadcast),
    ):
        await router._persist_inbound_message(
            "g-author",
            "authored message",
            user_id=None,
            task_id=None,
            author={"id": "42", "username": "wump", "global_name": "Wumpus", "avatar": "abc"},
        )

    async with database_module.AsyncSessionLocal() as db:
        result = await db.exec(select(Message).where(col(Message.content) == "authored message"))
        message = result.first()

    expected = {
        "authorName": "Wumpus",
        "authorAvatar": "https://cdn.discordapp.com/avatars/42/abc.png?size=64",
    }
    assert message is not None and json.loads(message.meta) == expected
    sent = broadcast.await_args.args[1]
    assert (sent.authorName, sent.authorAvatar) == tuple(expected.values())


@pytest.mark.asyncio
async def test_persist_inbound_message_two_top_level_messages_get_separate_conversations(client):
    """Two distinct top-level messages from the same user each spawn their own
    Conversation (#1296) — "conversations are the durable unit of work,"
    not merged just because they share a (guild, user) pair."""
    import database as database_module
    from models import Message
    from sqlmodel import col, select

    _test_client, db_url = client
    insert_guild(db_url, "g-toplevel2")

    with patch("discord.thread_mirror.on_conversation_created", new=AsyncMock()):
        await router._persist_inbound_message(
            "g-toplevel2",
            "first ask",
            user_id="user-tl-2",
            task_id=None,
            discord_thread_id="channel-main-2",
        )
        await router._persist_inbound_message(
            "g-toplevel2",
            "second, unrelated ask",
            user_id="user-tl-2",
            task_id=None,
            discord_thread_id="channel-main-2",
        )

    async with database_module.AsyncSessionLocal() as db:
        first = (await db.exec(select(Message).where(col(Message.content) == "first ask"))).first()
        second = (
            await db.exec(select(Message).where(col(Message.content) == "second, unrelated ask"))
        ).first()

    assert first is not None
    assert second is not None
    assert first.conversation_id is not None
    assert second.conversation_id is not None
    assert first.conversation_id != second.conversation_id


@pytest.mark.asyncio
async def test_forward_to_foreman_pins_the_conversation_it_just_persisted_to(client):
    """Regression: the Foreman's reply must land in the same Conversation the
    human's message was just persisted under.

    ``_persist_inbound_message`` can resolve a *specific* Conversation via
    ``Conversation.discord_thread_id`` (issue #1278) — a more precise lookup
    than the generic "most recently updated Conversation for (guild_id,
    user_id)" fallback ``foreman.conversation_service.resolve_conversation_id``
    uses when it's given no other hint. Before this fix, ``_forward_to_foreman``
    discarded ``_persist_inbound_message``'s resolved id and called
    ``trigger_foreman`` with ``conversation_id=None``, forcing
    ``run_foreman_ai`` to re-derive one from scratch. The two disagree exactly
    when a reply reactivates an older Discord-thread-bound Conversation while
    a newer, unrelated Conversation exists for the same user
    (issue #1296 made multiple Conversations per user the norm) — so the
    Foreman's reply would silently end up in a Conversation the human never
    posted in, and never appear when fetching the one they actually replied
    to.
    """
    import database as database_module
    from auth_deps import get_guild_pk
    from foreman.conversation_service import get_or_create_active_conversation
    from models import Conversation, Message

    _test_client, db_url = client
    guild_id = "g-router-pin1"
    user_id = "user-router-pin1"
    insert_guild(db_url, guild_id)

    async with database_module.AsyncSessionLocal() as db:
        guild_pk = await get_guild_pk(db, guild_id)

        # Conversation A: an older Discord-thread-bound conversation.
        conversation_a, _ = await get_or_create_active_conversation(db, guild_pk, user_id)
        conversation_a_id = conversation_a.id
        conversation_a.discord_thread_id = "discord-thread-pin-a"
        db.add(conversation_a)
        await db.commit()

        # Conversation B: a second, newer top-level conversation for the same user.
        conversation_b = Conversation(
            guild_id=guild_pk,
            user_id=user_id,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
            status="active",
        )
        db.add(conversation_b)
        await db.commit()

    triggered = {}

    async def fake_trigger_foreman(guild_id_arg, event, message, **kwargs):
        triggered["kwargs"] = kwargs

    with (
        patch("discord.thread_mirror.on_thread_updated", new=AsyncMock()),
        patch.object(router.triggers, "trigger_foreman", new=fake_trigger_foreman),
    ):
        await router._forward_to_foreman(
            guild_id,
            "still there? (pin1)",
            "[Discord] someone: still there? (pin1)",
            ps_user_id=user_id,
            task_id=None,
            reply_channel_id="discord-thread-pin-a",
            task_name="foreman.discord-chat:test",
        )

    async with database_module.AsyncSessionLocal() as db:
        message = (
            await db.exec(select(Message).where(col(Message.content) == "still there? (pin1)"))
        ).first()

    assert message is not None
    assert message.conversation_id == conversation_a_id
    # The fix: trigger_foreman is pinned to the same Conversation the human's
    # message was just persisted under, not left to re-derive "the most
    # recently updated one" (which would have picked Conversation B).
    assert triggered["kwargs"].get("conversation_id") == conversation_a_id


@pytest.mark.asyncio
async def test_route_inbound_message_guild_channel_top_level_starts_new_conversation(client):
    """End-to-end (#1296): a message typed directly into a wired guild channel
    (never a reply inside any Discord thread) always starts a new
    Conversation, exercising the full ``_dispatch_channel_scoped`` path
    rather than calling ``_persist_inbound_message`` directly."""
    import database as database_module
    from auth_deps import get_guild_pk
    from foreman.conversation_service import get_or_create_active_conversation
    from models import Message
    from sqlmodel import col, select

    _test_client, db_url = client
    insert_guild(db_url, "g-e2e1")
    _insert_channel_guild(db_url, "channel-e2e-1", "g-e2e1")

    async with database_module.AsyncSessionLocal() as db:
        guild_pk = await get_guild_pk(db, "g-e2e1")
        old_conversation, _ = await get_or_create_active_conversation(db, guild_pk, "ps-user-e2e1")
        old_conversation_id = old_conversation.id

    with (
        patch.object(
            router, "_resolve_identity", new=AsyncMock(return_value=("ps-user-e2e1", "@erin"))
        ),
        patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
        patch("foreman.runner.reset_foreman_poll"),
        patch("discord.thread_mirror.on_conversation_created", new=AsyncMock()),
    ):
        await router._route_inbound_message(
            {
                "content": "starting something completely new",
                "channel_id": "channel-e2e-1",
                "author": {"id": "d-user-e2e1", "username": "erin"},
            }
        )

    assert mock_trigger.await_count == 1

    async with database_module.AsyncSessionLocal() as db:
        result = await db.exec(
            select(Message).where(col(Message.content) == "starting something completely new")
        )
        message = result.first()

    assert message is not None
    assert message.conversation_id != old_conversation_id


@pytest.mark.asyncio
async def test_route_inbound_message_dm_mention_top_level_starts_new_conversation(client):
    """End-to-end (#1296): a DM @-mention (author-scoped dispatch, no channel
    binding at all) is just as much a top-level message as one in a wired
    guild channel — it must also start its own new Conversation."""
    import database as database_module
    from auth_deps import get_guild_pk
    from foreman.conversation_service import get_or_create_active_conversation
    from models import Message
    from sqlmodel import col, select

    _test_client, db_url = client
    insert_guild(db_url, "g-dm1")

    async with database_module.AsyncSessionLocal() as db:
        guild_pk = await get_guild_pk(db, "g-dm1")
        old_conversation, _ = await get_or_create_active_conversation(db, guild_pk, "ps-user-dm1")
        old_conversation_id = old_conversation.id

    with (
        patch.dict(os.environ, {"DISCORD_APPLICATION_ID": "bot-id-dm"}),
        patch.object(
            router, "_resolve_identity", new=AsyncMock(return_value=("ps-user-dm1", "@dana"))
        ),
        patch.object(router, "_resolve_user_guild_slugs", new=AsyncMock(return_value=["g-dm1"])),
        patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
        patch("foreman.runner.reset_foreman_poll"),
        patch("discord.thread_mirror.on_conversation_created", new=AsyncMock()),
    ):
        await router._route_inbound_message(
            {
                "content": "<@bot-id-dm> got a sec?",
                "channel_id": "dm-channel-new-topic",
                "author": {"id": "d-user-dm1", "username": "dana"},
                "mentions": [{"id": "bot-id-dm"}],
            }
        )

    assert mock_trigger.await_count == 1

    async with database_module.AsyncSessionLocal() as db:
        result = await db.exec(select(Message).where(col(Message.content) == "got a sec?"))
        message = result.first()

    assert message is not None
    assert message.conversation_id != old_conversation_id


@pytest.mark.asyncio
async def test_route_inbound_message_tags_task_thread_reply(client):
    """A reply in a thread bound to a task is tagged [discord-thread-reply] task_id=... (#906).

    Uses state="pending" so the message falls through to Foreman chat instead of
    being auto-routed (#959) — that behavior is covered separately below.
    """
    _test_client, db_url = client
    insert_guild(db_url, "g-router5")
    insert_task(db_url, "g-router5", "t-router5", state="pending")
    _insert_binding(db_url, "task_stream", "t-router5", "thread-stream-5")

    with (
        patch.object(router, "_persist_inbound_message", new=AsyncMock()),
        patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
        patch("foreman.runner.reset_foreman_poll"),
    ):
        await router._route_inbound_message(
            {
                "content": "please rename the variable",
                "channel_id": "thread-stream-5",
                "author": {"id": "d-user-1", "username": "alice"},
            }
        )

    assert mock_trigger.await_count == 1
    _args, kwargs = mock_trigger.await_args
    assert kwargs["task_id"] == "t-router5"
    human_message = _args[2]
    assert human_message.startswith("[discord-thread-reply] task_id=t-router5\n")
    assert "please rename the variable" in human_message


@pytest.mark.asyncio
async def test_route_inbound_message_no_tag_for_general_chat(client):
    """General chat with no task binding keeps the plain [Discord] prefix, untagged."""
    _test_client, db_url = client
    _insert_channel_guild(db_url, "channel-plain-2", "g-router6")

    with (
        patch.object(router, "_persist_inbound_message", new=AsyncMock()),
        patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
        patch("foreman.runner.reset_foreman_poll"),
    ):
        await router._route_inbound_message(
            {
                "content": "what's the status?",
                "channel_id": "channel-plain-2",
                "author": {"id": "d-user-2", "username": "bob"},
            }
        )

    assert mock_trigger.await_count == 1
    _args, kwargs = mock_trigger.await_args
    assert kwargs["task_id"] is None
    human_message = _args[2]
    assert not human_message.startswith("[discord-thread-reply]")
    assert human_message.startswith("[Discord]")


@pytest.mark.asyncio
async def test_route_inbound_message_auto_redirects_working_task(client):
    """A reply in a thread bound to a 'working' task calls redirect_task directly (#959),
    bypassing Foreman chat entirely."""
    _test_client, db_url = client
    insert_guild(db_url, "g-router7")
    insert_task(db_url, "g-router7", "t-router7", state="working")
    _insert_binding(db_url, "task_stream", "t-router7", "thread-stream-7")

    with (
        patch.object(router, "_persist_inbound_message", new=AsyncMock()),
        patch(
            "foreman.tools.exec_tools", new=AsyncMock(return_value=[{"content": "ok"}])
        ) as mock_exec,
        patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
        patch("foreman.runner.reset_foreman_poll"),
    ):
        await router._route_inbound_message(
            {
                "content": "actually use a different approach",
                "channel_id": "thread-stream-7",
                "author": {"id": "d-user-7", "username": "carol"},
            }
        )

    assert mock_exec.await_count == 1
    _args, _kwargs = mock_exec.await_args
    guild_slug, tool_uses = _args[0], _args[1]
    assert guild_slug == "g-router7"
    assert len(tool_uses) == 1
    assert tool_uses[0].name == "redirect_task"
    assert tool_uses[0].input == {
        "task_id": "t-router7",
        "instructions": "actually use a different approach",
    }
    assert mock_trigger.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["awaiting-review", "done", "parked"])
async def test_route_inbound_message_auto_followups_paused_task(client, state):
    """A reply in a thread bound to an awaiting-review/done/parked task calls
    send_followup directly (#959), bypassing Foreman chat entirely."""
    _test_client, db_url = client
    guild_id = f"g-router8-{state}"
    task_id = f"t-router8-{state}"
    thread_id = f"thread-stream-8-{state}"
    insert_guild(db_url, guild_id)
    insert_task(db_url, guild_id, task_id, state=state)
    _insert_binding(db_url, "task_stream", task_id, thread_id)

    with (
        patch.object(router, "_persist_inbound_message", new=AsyncMock()),
        patch(
            "foreman.tools.exec_tools", new=AsyncMock(return_value=[{"content": "ok"}])
        ) as mock_exec,
        patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
        patch("foreman.runner.reset_foreman_poll"),
    ):
        await router._route_inbound_message(
            {
                "content": "keep going with one more pass",
                "channel_id": thread_id,
                "author": {"id": "d-user-8", "username": "dave"},
            }
        )

    assert mock_exec.await_count == 1
    _args, _kwargs = mock_exec.await_args
    tool_uses = _args[1]
    assert tool_uses[0].name == "send_followup"
    assert tool_uses[0].input == {
        "task_id": task_id,
        "instructions": "keep going with one more pass",
    }
    assert mock_trigger.await_count == 0


@pytest.mark.asyncio
async def test_route_inbound_message_falls_back_for_non_routable_state(client):
    """A reply in a thread bound to a task in a state that isn't auto-routed (e.g.
    'pending') falls back to normal Foreman chat, still tagged [discord-thread-reply]."""
    _test_client, db_url = client
    insert_guild(db_url, "g-router9")
    insert_task(db_url, "g-router9", "t-router9", state="pending")
    _insert_binding(db_url, "task_stream", "t-router9", "thread-stream-9")

    with (
        patch.object(router, "_persist_inbound_message", new=AsyncMock()),
        patch("foreman.tools.exec_tools", new=AsyncMock()) as mock_exec,
        patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
        patch("foreman.runner.reset_foreman_poll"),
    ):
        await router._route_inbound_message(
            {
                "content": "any update?",
                "channel_id": "thread-stream-9",
                "author": {"id": "d-user-9", "username": "erin"},
            }
        )

    assert mock_exec.await_count == 0
    assert mock_trigger.await_count == 1


# ---------------------------------------------------------------------------
# Bot-user @mentions — respond anywhere, channel-scoped when the channel binds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bot_mention_in_bound_channel_scopes_to_that_guild(client):
    """A bot @mention in a bound channel routes to that channel's guild, with
    the mention token stripped and the reply pinned back to the channel."""
    _test_client, db_url = client
    _insert_channel_guild(
        db_url, "channel-mention-1", "g-router8", discord_guild_id="discord-guild-mention-2"
    )

    with (
        patch.dict(os.environ, {"DISCORD_APPLICATION_ID": "bot-id-1"}),
        patch.object(router, "_persist_inbound_message", new=AsyncMock()),
        patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
        patch("foreman.runner.reset_foreman_poll"),
    ):
        await router._route_inbound_message(
            {
                "content": "<@bot-id-1> what's the status of the release?",
                "channel_id": "channel-mention-1",
                "author": {"id": "d-user-4", "username": "dave"},
                "mentions": [{"id": "bot-id-1", "username": "pioneer-bot"}],
            }
        )

    assert mock_trigger.await_count == 1
    args, kwargs = mock_trigger.await_args
    assert args[0] == "g-router8"
    assert kwargs["task_id"] is None
    assert kwargs["reply_channel_id"] == "channel-mention-1"
    human_message = args[2]
    assert "<@bot-id-1>" not in human_message
    assert "what's the status of the release?" in human_message


@pytest.mark.asyncio
async def test_bot_mention_in_unbound_channel_falls_back_to_author_projects(client):
    """A bot @mention in a channel bound to nothing (or a DM) routes by author:
    their most recently created project, with the rest listed as context."""
    _test_client, _db_url = client

    with (
        patch.dict(os.environ, {"DISCORD_APPLICATION_ID": "bot-id-1"}),
        patch.object(
            router, "_resolve_identity", new=AsyncMock(return_value=("ps-user-1", "@frankie"))
        ),
        patch.object(
            router,
            "_resolve_user_guild_slugs",
            new=AsyncMock(return_value=["g-newest", "g-older"]),
        ),
        patch.object(router, "_persist_inbound_message", new=AsyncMock()),
        patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
        patch("foreman.runner.reset_foreman_poll"),
    ):
        await router._route_inbound_message(
            {
                "content": "<@bot-id-1> how's it going?",
                "channel_id": "dm-channel-1",
                "author": {"id": "d-user-6", "username": "frankie"},
                "mentions": [{"id": "bot-id-1"}],
            }
        )

    assert mock_trigger.await_count == 1
    args, kwargs = mock_trigger.await_args
    assert args[0] == "g-newest"
    assert kwargs["user_id"] == "ps-user-1"
    assert kwargs["task_id"] is None
    assert kwargs["reply_channel_id"] == "dm-channel-1"
    human_message = args[2]
    assert human_message.startswith("[discord-mention] project=g-newest")
    assert "also has access to: g-older" in human_message
    assert "how's it going?" in human_message


@pytest.mark.asyncio
async def test_bot_mention_prefers_projects_bound_to_the_same_discord_server(client):
    """A mention in an unbound channel of a server whose *other* channels are
    wired prefers those projects over the author's newest unrelated one."""
    _test_client, db_url = client
    insert_guild(db_url, "g-server-1")
    _insert_channel_guild(
        db_url, "channel-bound-elsewhere", "g-server-1", discord_guild_id="discord-server-1"
    )

    with (
        patch.dict(os.environ, {"DISCORD_APPLICATION_ID": "bot-id-1"}),
        patch.object(
            router, "_resolve_identity", new=AsyncMock(return_value=("ps-user-1", "@frankie"))
        ),
        # Author's newest project (g-unrelated) is *not* bound to this server.
        patch.object(
            router,
            "_resolve_user_guild_slugs",
            new=AsyncMock(return_value=["g-unrelated", "g-server-1"]),
        ),
        patch.object(router, "_persist_inbound_message", new=AsyncMock()),
        patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
        patch("foreman.runner.reset_foreman_poll"),
    ):
        await router._route_inbound_message(
            {
                "content": "<@bot-id-1> what's up?",
                "channel_id": "channel-unbound-same-server",
                "guild_id": "discord-server-1",
                "author": {"id": "d-user-9", "username": "frankie"},
                "mentions": [{"id": "bot-id-1"}],
            }
        )

    assert mock_trigger.await_count == 1
    args, _kwargs = mock_trigger.await_args
    assert args[0] == "g-server-1"


@pytest.mark.asyncio
async def test_bot_mention_ignores_server_binding_author_cannot_access(client):
    """Server bindings only narrow the author's own list — a project the author
    isn't a member of is never routed to, even when bound to this server."""
    _test_client, db_url = client
    insert_guild(db_url, "g-private")
    _insert_channel_guild(
        db_url, "channel-bound-private", "g-private", discord_guild_id="discord-server-2"
    )

    with (
        patch.dict(os.environ, {"DISCORD_APPLICATION_ID": "bot-id-1"}),
        patch.object(
            router, "_resolve_identity", new=AsyncMock(return_value=("ps-user-2", "@gale"))
        ),
        patch.object(router, "_resolve_user_guild_slugs", new=AsyncMock(return_value=["g-mine"])),
        patch.object(router, "_persist_inbound_message", new=AsyncMock()),
        patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
        patch("foreman.runner.reset_foreman_poll"),
    ):
        await router._route_inbound_message(
            {
                "content": "<@bot-id-1> hello",
                "channel_id": "channel-unbound-server-2",
                "guild_id": "discord-server-2",
                "author": {"id": "d-user-10", "username": "gale"},
                "mentions": [{"id": "bot-id-1"}],
            }
        )

    assert mock_trigger.await_count == 1
    args, _kwargs = mock_trigger.await_args
    assert args[0] == "g-mine"


@pytest.mark.asyncio
async def test_bot_mention_from_unlinked_author_in_unbound_channel_ignored(client):
    """The author-scoped fallback needs a linked Pioneer Square user — without
    one there is no project to route to, so the mention is dropped."""
    _test_client, _db_url = client

    with (
        patch.dict(os.environ, {"DISCORD_APPLICATION_ID": "bot-id-1"}),
        patch.object(
            router, "_resolve_identity", new=AsyncMock(return_value=(None, "a Discord user"))
        ),
        patch.object(router, "_persist_inbound_message", new=AsyncMock()),
        patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
        patch("foreman.runner.reset_foreman_poll"),
    ):
        await router._route_inbound_message(
            {
                "content": "<@bot-id-1> hello?",
                "channel_id": "dm-channel-2",
                "author": {"id": "d-user-7", "username": "gale"},
                "mentions": [{"id": "bot-id-1"}],
            }
        )

    assert mock_trigger.await_count == 0


@pytest.mark.asyncio
async def test_unbound_channel_without_mention_still_ignored(client):
    """The author-scoped fallback is a mention-only path — a plain message in
    an unbound channel still has nowhere to route to."""
    _test_client, _db_url = client

    with (
        patch.dict(os.environ, {"DISCORD_APPLICATION_ID": "bot-id-1"}),
        patch.object(router, "_resolve_user_guild_slugs", new=AsyncMock(return_value=["g-newest"])),
        patch.object(router, "_persist_inbound_message", new=AsyncMock()),
        patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
        patch("foreman.runner.reset_foreman_poll"),
    ):
        await router._route_inbound_message(
            {
                "content": "just chatting, not pinging anyone",
                "channel_id": "unbound-channel-1",
                "author": {"id": "d-user-8", "username": "harper"},
                "mentions": [],
            }
        )

    assert mock_trigger.await_count == 0


# ---------------------------------------------------------------------------
# Bot auto-provisioning (parent_user_id)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_route_inbound_message_auto_provisions_bot_author(client):
    """An unmapped bot author gets its own users row, parented to the guild owner,
    instead of resolving to no ps_user_id at all."""
    _test_client, db_url = client
    insert_guild(db_url, "g-router-bot1", owner_user_id="gh-owner-bot1")
    _insert_channel_guild(db_url, "channel-bot-1", "g-router-bot1")

    with (
        patch.object(router, "_persist_inbound_message", new=AsyncMock()),
        patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
        patch("foreman.runner.reset_foreman_poll"),
    ):
        await router._route_inbound_message(
            {
                "content": "build finished",
                "channel_id": "channel-bot-1",
                "author": {"id": "d-bot-1", "username": "ci-bot", "bot": True},
            }
        )

    assert mock_trigger.await_count == 1
    _args, kwargs = mock_trigger.await_args
    ps_user_id = kwargs["user_id"]
    assert ps_user_id == "discordbot:d-bot-1"

    with _sync_session(db_url) as session:
        bot_user = session.execute(select(User).where(col(User.id) == ps_user_id)).scalars().one()
        assert bot_user.is_bot is True
        assert bot_user.parent_user_id == "gh-owner-bot1"


@pytest.mark.asyncio
async def test_route_inbound_message_reuses_existing_bot_user(client):
    """A second message from the same bot reuses its already-provisioned row."""
    _test_client, db_url = client
    insert_guild(db_url, "g-router-bot2", owner_user_id="gh-owner-bot2")
    _insert_channel_guild(db_url, "channel-bot-2", "g-router-bot2")

    async def _send():
        with (
            patch.object(router, "_persist_inbound_message", new=AsyncMock()),
            patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
            patch("foreman.runner.reset_foreman_poll"),
        ):
            await router._route_inbound_message(
                {
                    "content": "status update",
                    "channel_id": "channel-bot-2",
                    "author": {"id": "d-bot-2", "username": "ci-bot", "bot": True},
                }
            )
            return mock_trigger.await_args[1]["user_id"]

    first_id = await _send()
    second_id = await _send()
    assert first_id == second_id == "discordbot:d-bot-2"

    with _sync_session(db_url) as session:
        count = len(session.execute(select(User).where(col(User.id) == first_id)).scalars().all())
        assert count == 1


@pytest.mark.asyncio
async def test_bot_mention_in_unwired_channel_provisions_via_server_binding(client):
    """Regression: a *bot* @-mention reaching the author-scoped path was resolved
    without ``is_bot``, so it never auto-provisioned and was dropped as "unlinked".

    The mention bypass (#969) is what lets a bot reach this path at all, from a
    channel that is wired to nothing. The parent comes from the Discord
    *server's* other bindings, since there is no channel binding to read.

    Deliberately does not patch ``_resolve_identity`` — every other mention test
    stubs it out, which is exactly how the missing flag went unnoticed.
    """
    _test_client, db_url = client
    insert_guild(db_url, "g-router-bot3", owner_user_id="gh-owner-bot3")
    _insert_channel_guild(
        db_url, "channel-wired-bot3", "g-router-bot3", discord_guild_id="discord-server-bot3"
    )

    with (
        patch.dict(os.environ, {"DISCORD_APPLICATION_ID": "bot-id-1"}),
        patch.object(router, "_persist_inbound_message", new=AsyncMock()),
        patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
        patch("foreman.runner.reset_foreman_poll"),
    ):
        await router._route_inbound_message(
            {
                "content": "<@bot-id-1> deploy finished",
                # Wired to nothing — only the *server* has a binding, elsewhere.
                "channel_id": "channel-unwired-bot3",
                "guild_id": "discord-server-bot3",
                "author": {"id": "d-bot-3", "username": "mecha", "bot": True},
                "mentions": [{"id": "bot-id-1"}],
            }
        )

    assert mock_trigger.await_count == 1
    args, kwargs = mock_trigger.await_args
    assert args[0] == "g-router-bot3"
    assert kwargs["user_id"] == "discordbot:d-bot-3"

    with _sync_session(db_url) as session:
        bot_user = (
            session.execute(select(User).where(col(User.id) == "discordbot:d-bot-3"))
            .scalars()
            .one()
        )
        assert bot_user.is_bot is True
        assert bot_user.parent_user_id == "gh-owner-bot3"


@pytest.mark.asyncio
async def test_bot_mention_with_no_server_binding_falls_back_to_default_guild(client):
    """With nothing bound to the mention's server (or in a DM), the bot parents
    into the instance default (``GUILD_ID``) rather than being dropped."""
    _test_client, db_url = client
    insert_guild(db_url, "g-defalt", owner_user_id="gh-owner-bot4")

    with (
        patch.dict(os.environ, {"DISCORD_APPLICATION_ID": "bot-id-1", "GUILD_ID": "g-defalt"}),
        patch.object(router, "_persist_inbound_message", new=AsyncMock()),
        patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
        patch("foreman.runner.reset_foreman_poll"),
    ):
        await router._route_inbound_message(
            {
                "content": "<@bot-id-1> anyone home?",
                "channel_id": "dm-channel-bot4",
                "author": {"id": "d-bot-4", "username": "mecha", "bot": True},
                "mentions": [{"id": "bot-id-1"}],
            }
        )

    assert mock_trigger.await_count == 1
    args, _kwargs = mock_trigger.await_args
    assert args[0] == "g-defalt"

    with _sync_session(db_url) as session:
        bot_user = (
            session.execute(select(User).where(col(User.id) == "discordbot:d-bot-4"))
            .scalars()
            .one()
        )
        assert bot_user.parent_user_id == "gh-owner-bot4"


@pytest.mark.asyncio
async def test_server_binding_beats_default_guild_for_bot_mention(client):
    """``GUILD_ID`` is a last resort, not a preference — a server wired to a
    project parents the bot there even when the default points elsewhere."""
    _test_client, db_url = client
    insert_guild(db_url, "g-defalt", owner_user_id="gh-owner-default")
    insert_guild(db_url, "g-wired5", owner_user_id="gh-owner-bot5")
    _insert_channel_guild(
        db_url, "channel-wired-bot5", "g-wired5", discord_guild_id="discord-server-bot5"
    )

    with (
        patch.dict(os.environ, {"DISCORD_APPLICATION_ID": "bot-id-1", "GUILD_ID": "g-defalt"}),
        patch.object(router, "_persist_inbound_message", new=AsyncMock()),
        patch("foreman.triggers.trigger_foreman", new=AsyncMock()) as mock_trigger,
        patch("foreman.runner.reset_foreman_poll"),
    ):
        await router._route_inbound_message(
            {
                "content": "<@bot-id-1> status?",
                "channel_id": "channel-unwired-bot5",
                "guild_id": "discord-server-bot5",
                "author": {"id": "d-bot-5", "username": "mecha", "bot": True},
                "mentions": [{"id": "bot-id-1"}],
            }
        )

    assert mock_trigger.await_count == 1
    args, _kwargs = mock_trigger.await_args
    assert args[0] == "g-wired5"

    with _sync_session(db_url) as session:
        bot_user = (
            session.execute(select(User).where(col(User.id) == "discordbot:d-bot-5"))
            .scalars()
            .one()
        )
        assert bot_user.parent_user_id == "gh-owner-bot5"


# ---------------------------------------------------------------------------
# resolve_guild_slug — shared by slash commands (routes/discord.py)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_guild_slug_prefers_the_channel_binding(client):
    """The channel a command was typed in wins over the server and the default."""
    _test_client, db_url = client
    insert_guild(db_url, "g-channel")
    insert_guild(db_url, "g-server")
    _insert_channel_guild(db_url, "channel-cmd-1", "g-channel", discord_guild_id="discord-cmd-1")
    _insert_channel_guild(db_url, "channel-cmd-other", "g-server", discord_guild_id="discord-cmd-1")

    with patch.dict(os.environ, {"GUILD_ID": "g-defalt"}):
        slug = await router.resolve_guild_slug("channel-cmd-1", "discord-cmd-1")

    assert slug == "g-channel"


@pytest.mark.asyncio
async def test_resolve_guild_slug_falls_back_to_server_binding(client):
    """An unbound channel falls back to a project the Discord server is wired to."""
    _test_client, db_url = client
    # The server-binding lookup joins Guild, so the project row must exist —
    # unlike the channel-binding lookup, which reads ps_guild_id directly.
    insert_guild(db_url, "g-server2")
    _insert_channel_guild(db_url, "channel-cmd-2", "g-server2", discord_guild_id="discord-cmd-2")

    with patch.dict(os.environ, {"GUILD_ID": "g-defalt"}):
        slug = await router.resolve_guild_slug("channel-cmd-unbound", "discord-cmd-2")

    assert slug == "g-server2"


@pytest.mark.asyncio
async def test_resolve_guild_slug_falls_back_to_instance_default(client):
    """Nothing bound anywhere — the instance default is the last resort."""
    _test_client, _db_url = client

    with patch.dict(os.environ, {"GUILD_ID": "g-defalt"}):
        slug = await router.resolve_guild_slug("channel-cmd-nowhere", "discord-cmd-nowhere")

    assert slug == "g-defalt"


@pytest.mark.asyncio
async def test_resolve_guild_slug_returns_none_when_nothing_resolves(client):
    """No binding and no GUILD_ID — the caller decides what to do with None."""
    _test_client, _db_url = client

    with patch.dict(os.environ, {"GUILD_ID": ""}):
        slug = await router.resolve_guild_slug("channel-cmd-nowhere", "discord-cmd-nowhere")

    assert slug is None


@pytest.mark.asyncio
async def test_resolve_guild_slug_routes_a_thread_to_its_task_guild(client):
    """A command typed in a task's thread resolves to that task's guild — the
    thread bindings the chat path uses, not just /join-channel wiring."""
    _test_client, db_url = client
    insert_guild(db_url, "g-thread")
    insert_task(db_url, "g-thread", "t-thread-cmd", state="working")
    _insert_binding(db_url, "task_stream", "t-thread-cmd", "thread-cmd-1")

    with patch.dict(os.environ, {"GUILD_ID": "g-defalt"}):
        slug = await router.resolve_guild_slug("thread-cmd-1", "discord-cmd-3")

    assert slug == "g-thread"
