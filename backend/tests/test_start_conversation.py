"""POST /api/guilds/{guild_id}/conversations (#1704)."""

import json
from collections import defaultdict
from unittest.mock import AsyncMock, Mock

import database
import pytest
from foreman import conversation_service, runner, triggers
from helpers import (
    _sync_session,
    insert_conversation,
    insert_guild,
    insert_member,
    insert_task,
    make_auth_token,
)
from models import Conversation, ConversationTask, Guild, Message
from routes import conversations
from sqlmodel import select


@pytest.fixture(autouse=True)
def _stub_dispatch(monkeypatch):
    monkeypatch.setattr(conversations, "_recent_message_times", defaultdict(list))
    monkeypatch.setattr(conversation_service, "broadcast", AsyncMock())
    monkeypatch.setattr(conversations, "broadcast_msg", AsyncMock())
    monkeypatch.setattr(conversations.discord_notifier, "notify_foreman_chat", AsyncMock())
    monkeypatch.setattr(triggers, "trigger_foreman", AsyncMock())
    monkeypatch.setattr(conversations, "reset_foreman_poll", Mock())


@pytest.mark.parametrize(
    "case,fields,expected_name",
    [
        ("derived", {}, "New request"),
        ("blank", {"name": "  \n\t "}, "New request"),
        ("named", {"name": "  Deploy\n pipeline \t"}, "Deploy pipeline"),
    ],
)
def test_start_conversation_is_fresh_and_dispatches_once(client, case, fields, expected_name):
    api, db_url = client
    guild = f"g-start-fresh-{case}"
    insert_guild(db_url, guild)
    insert_member(db_url, guild, "starter")
    old_id = insert_conversation(db_url, guild, user_id="starter")
    token = make_auth_token(db_url, user_id="starter")
    response = api.post(
        f"/api/guilds/{guild}/conversations",
        headers={"Authorization": f"Bearer {token}"},
        json={"content": "  New\nrequest  ", **fields},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    cid = body["conversationId"]
    assert cid != old_id
    with _sync_session(db_url) as db:
        conversation = db.get(Conversation, cid)
        assert conversation.guild_id == db.get(Conversation, old_id).guild_id
        assert conversation.user_id == "starter"
        assert conversation.name == expected_name
        message = db.scalars(select(Message).where(Message.guild_id == conversation.guild_id)).one()
        assert message.conversation_id == cid
        assert message.user_id == "starter"
        assert (message.from_agent, message.to_agent, message.source) == ("user", "foreman", "api")
        assert message.content == body["content"] == "New\nrequest"
        assert message.id == body["id"]
        assert message.created_at.isoformat() == body["createdAt"]

    conversation_service.broadcast.assert_awaited_once()
    created = conversation_service.broadcast.await_args.args[1]
    assert created["conversationId"] == cid
    assert created["name"] == expected_name
    conversations.broadcast_msg.assert_awaited_once()
    slug, chat = conversations.broadcast_msg.await_args.args
    assert slug == guild
    assert (chat.conversationId, chat.userId, chat.content) == (cid, "starter", body["content"])
    assert chat.authorName == body["authorName"]
    assert chat.authorAvatar == body["authorAvatar"]
    conversations.discord_notifier.notify_foreman_chat.assert_awaited_once_with(
        guild, "**User:** New\nrequest", conversation_id=cid
    )
    triggers.trigger_foreman.assert_awaited_once_with(
        guild,
        "conversation-message",
        triggers.format_conversation_message(cid, body["content"]),
        user_id="starter",
        conversation_id=cid,
        task_name=f"foreman.conversation-message:{cid}",
    )
    conversations.reset_foreman_poll.assert_called_once_with(guild)


@pytest.mark.parametrize("owner", [None, "gh-user-test"])
def test_start_conversation_links_before_trigger_and_rejects_stale_start(client, owner):
    api, db_url = client
    guild = f"g-start-task-{owner}"
    task_id = f"t-start-{owner}"
    insert_guild(db_url, guild)
    insert_task(db_url, guild, task_id, user_id=owner)
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    url = f"/api/guilds/{guild}/conversations"
    payload = {"content": "Check progress", "task_id": task_id}

    async def check_context(*args, conversation_id, **kwargs):
        async with database.AsyncSessionLocal() as db:
            context = json.loads(await runner._load_conversation_context(db, conversation_id))
            assert [task["id"] for task in context["tasks"]] == [task_id]

    triggers.trigger_foreman.side_effect = check_context
    response = api.post(url, headers=headers, json=payload)
    assert response.status_code == 200, response.text
    cid = response.json()["conversationId"]
    assert api.post(url, headers=headers, json=payload).status_code == 409
    with _sync_session(db_url) as db:
        links = select(ConversationTask.conversation_id).where(ConversationTask.task_id == task_id)
        assert db.scalars(links).all() == [cid]
        assert (
            db.scalars(select(Message).where(Message.conversation_id == cid)).one().content
            == payload["content"]
        )
    conversation_service.broadcast.assert_awaited_once()
    conversations.broadcast_msg.assert_awaited_once()
    triggers.trigger_foreman.assert_awaited_once()
    assert triggers.trigger_foreman.await_args.kwargs["conversation_id"] == cid


def test_start_conversation_rejects_invalid_requests_before_creation(client):
    api, db_url = client
    guild = "g-start-invalid"
    insert_guild(db_url, guild)
    insert_guild(db_url, "g-start-foreign")
    insert_task(db_url, "g-start-foreign", "t-start-foreign")
    insert_task(db_url, guild, "t-start-other", user_id="other")
    url = f"/api/guilds/{guild}/conversations"
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    outsider = {"Authorization": f"Bearer {make_auth_token(db_url, user_id='outsider')}"}
    assert api.post(url, json={"content": "hi"}).status_code == 401
    assert api.post(url, headers=outsider, json={"content": "hi"}).status_code == 403
    for payload, status in [
        ({}, 422),
        ({"content": " \n\t"}, 400),
        ({"content": "hi", "name": "x" * 49}, 422),
        ({"content": "hi", "name": 42}, 422),
        ({"content": "hi", "task_id": " "}, 422),
        ({"content": "hi", "task_id": "t-start-missing"}, 404),
        ({"content": "hi", "task_id": "t-start-foreign"}, 404),
        ({"content": "hi", "task_id": "t-start-other"}, 403),
    ]:
        response = api.post(url, headers=headers, json=payload)
        assert response.status_code == status, response.text
    with _sync_session(db_url) as db:
        assert db.scalar(select(Conversation.id).join(Guild).where(Guild.slug == guild)) is None
    conversation_service.broadcast.assert_not_awaited()
    conversations.broadcast_msg.assert_not_awaited()
    triggers.trigger_foreman.assert_not_awaited()


def test_start_conversation_and_existing_reply_share_rate_limit(client, monkeypatch):
    api, db_url = client
    guild = "g-start-reply"
    insert_guild(db_url, guild)
    old_id = insert_conversation(db_url, guild, "gh-user-test")
    url = f"/api/guilds/{guild}/conversations"
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    monkeypatch.setattr(conversations, "_RATE_LIMIT_MAX_MESSAGES", 2)
    start = api.post(url, headers=headers, json={"content": "new"})
    reply = api.post(f"{url}/{old_id}/messages", headers=headers, json={"content": "reply"})
    assert start.status_code == reply.status_code == 200
    assert start.json().keys() == reply.json().keys()
    assert start.json()["conversationId"] != old_id
    assert reply.json()["conversationId"] == old_id
    assert api.post(url, headers=headers, json={"content": "again"}).status_code == 429
    conversation_service.broadcast.assert_awaited_once()
    assert triggers.trigger_foreman.await_count == 2
    assert triggers.trigger_foreman.await_args.kwargs["conversation_id"] == old_id
