"""Conversation routes, including authorization and Discord mirroring."""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import database as database_module
from _test_config import TEST_DATABASE_URL
from auth_deps import get_guild_pk
from foreman import triggers
from foreman.conversation_service import close_conversation, get_or_create_active_conversation
from helpers import (
    _sync_session,
    create_db,
    insert_conversation,
    insert_guild,
    insert_task,
    make_auth_token,
    truncate_all,
)
from models import Conversation, Message, Task, link_conversation_entity
from routes.conversations import (
    ConversationMessageCreate,
    ConversationRename,
    close_conversation_route,
    get_conversation,
    list_conversation_messages,
    list_conversations,
    post_conversation_message,
    rename_conversation_route,
)


@pytest.fixture()
def db_session(monkeypatch):
    """Provide the PostgreSQL test database, isolated per test."""
    create_db(TEST_DATABASE_URL)
    truncate_all(TEST_DATABASE_URL)

    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)

    engine = create_async_engine(TEST_DATABASE_URL, echo=False, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(database_module, "AsyncSessionLocal", session_factory)

    yield TEST_DATABASE_URL


async def _guild_pk(guild_id: str) -> int:
    async with database_module.AsyncSessionLocal() as db:
        pk = await get_guild_pk(db, guild_id)
    assert pk is not None
    return pk


class TestConversationRenameValidation:
    @pytest.mark.parametrize("name", ["", "   \n\t", "x" * 49, "😀" * 49])
    def test_rejects_invalid_names(self, name):
        with pytest.raises(ValidationError, match="1–48 characters"):
            ConversationRename(name=name)

    @pytest.mark.parametrize("name", ["x", "x" * 48, "😀" * 48])
    def test_accepts_valid_names(self, name):
        assert ConversationRename(name=name).name == name

    def test_normalizes_whitespace_before_validation(self):
        assert ConversationRename(name="  Deploy\n pipeline \t").name == "Deploy pipeline"
        assert ConversationRename(name="  " + "x" * 48 + "  ").name == "x" * 48


class TestRenameConversationRoute:
    async def test_renames_conversation_and_discord_thread(self, db_session):
        insert_guild(db_session, "g-conv-rename")
        guild_pk = await _guild_pk("g-conv-rename")

        async with database_module.AsyncSessionLocal() as db:
            conv, _ = await get_or_create_active_conversation(db, guild_pk, "user-1")

        from discord.thread_mirror import _stamp_discord_thread_id

        await _stamp_discord_thread_id(conv.id, "discord-thread-route-rn")

        with patch(
            "discord.thread_mirror.rename_conversation_thread", new_callable=AsyncMock
        ) as mock_rename:
            async with database_module.AsyncSessionLocal() as db:
                out = await rename_conversation_route(
                    "g-conv-rename",
                    conv.id,
                    ConversationRename(name="Renamed"),
                    "user-1",
                    db,
                )

        assert out.name == "Renamed"
        mock_rename.assert_called_once_with("discord-thread-route-rn", "Renamed")

    async def test_404_for_unknown_conversation(self, db_session):
        insert_guild(db_session, "g-conv-missing")

        async with database_module.AsyncSessionLocal() as db:
            with pytest.raises(HTTPException) as exc_info:
                await rename_conversation_route(
                    "g-conv-missing", 999999, ConversationRename(name="x"), "user-1", db
                )
        assert exc_info.value.status_code == 404


class TestConversationStatusRoute:
    @pytest.mark.parametrize(
        "initial,target,owner",
        [
            ("active", "archived", "gh-user-test"),
            ("archived", "active", "gh-user-test"),
            ("closed", "active", None),
        ],
    )
    def test_changes_status_without_posting(self, client, initial, target, owner):
        api, db_url = client
        guild = f"g-status-{initial}"
        insert_guild(db_url, guild)
        cid = insert_conversation(db_url, guild, user_id=owner)
        headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
        url = f"/api/guilds/{guild}/conversations/{cid}/status"
        with _sync_session(db_url) as db:
            conversation = db.get(Conversation, cid)
            before = conversation.updated_at
            conversation.status = initial
            conversation.discord_thread_id = f"mirror-{cid}"
            if initial == "active":
                conversation.next_check_at = before + timedelta(hours=1)
            db.execute(link_conversation_entity(cid, issue_number=42, repo="acme/widgets"))
            db.commit()

        with (
            patch("foreman.conversation_service.broadcast", new_callable=AsyncMock) as broadcast,
            patch("discord.thread_mirror.on_thread_updated", new_callable=AsyncMock) as mirror,
            patch.object(triggers, "trigger_foreman", new_callable=AsyncMock) as trigger,
        ):
            response = api.patch(url, headers=headers, json={"status": target})
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["id"] == cid and body["status"] == target
            assert body["linked_issues"] == [{"repo": "acme/widgets", "issue_number": 42}]
            assert api.patch(url, headers=headers, json={"status": target}).json() == body

        with _sync_session(db_url) as db:
            conversation = db.get(Conversation, cid)
            assert conversation.status == target
            assert before < conversation.updated_at == datetime.fromisoformat(body["updated_at"])
            assert conversation.next_check_at is None
            assert db.scalar(select(Message.id).where(Message.conversation_id == cid)) is None
        trigger.assert_not_awaited()
        mirror.assert_awaited_once_with(f"mirror-{cid}", status=target)
        broadcast.assert_awaited_once_with(
            guild,
            {
                "type": "conversation-updated",
                "conversationId": cid,
                "status": target,
                "discordThreadId": f"mirror-{cid}",
                "nextCheckAt": None,
            },
        )

    def test_rejects_close_as_status(self, client):
        api, db_url = client
        guild = "g-status-invalid"
        insert_guild(db_url, guild)
        cid = insert_conversation(db_url, guild)
        response = api.patch(
            f"/api/guilds/{guild}/conversations/{cid}/status",
            headers={"Authorization": f"Bearer {make_auth_token(db_url)}"},
            json={"status": "closed"},
        )
        assert response.status_code == 422


@pytest.mark.parametrize(
    "path,field,value", [("", "name", "Shared"), ("/status", "status", "archived")]
)
def test_conversation_edit_requires_membership_and_owner_or_shared(client, path, field, value):
    api, db_url = client
    guild = f"g-edit-{field}"
    payload = {field: value}
    insert_guild(db_url, guild)
    insert_guild(db_url, guild + "-other")
    private = insert_conversation(db_url, guild, user_id="other-user")
    foreign = insert_conversation(db_url, guild + "-other")
    shared = insert_conversation(db_url, guild)
    url = f"/api/guilds/{guild}/conversations"
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    outsider = {"Authorization": f"Bearer {make_auth_token(db_url, user_id='outsider')}"}
    assert api.patch(f"{url}/{shared}{path}", json=payload).status_code == 401
    for cid, auth, expected in [
        (shared, outsider, 403),
        (foreign, headers, 404),
        (private, headers, 403),
    ]:
        response = api.patch(f"{url}/{cid}{path}", headers=auth, json=payload)
        assert response.status_code == expected, response.text
    response = api.patch(f"{url}/{shared}{path}", headers=headers, json=payload)
    assert response.status_code == 200
    assert response.json()[field] == value


class TestCloseConversationRoute:
    async def test_closes_conversation(self, db_session):
        insert_guild(db_session, "g-conv-close")
        guild_pk = await _guild_pk("g-conv-close")

        async with database_module.AsyncSessionLocal() as db:
            conv, _ = await get_or_create_active_conversation(db, guild_pk, "user-1")

        from discord.thread_mirror import _stamp_discord_thread_id

        await _stamp_discord_thread_id(conv.id, "discord-thread-route-cc")

        with patch(
            "discord.thread_mirror.archive_conversation_thread_by_id", new_callable=AsyncMock
        ) as mock_archive:
            async with database_module.AsyncSessionLocal() as db:
                out = await close_conversation_route("g-conv-close", conv.id, "user-1", db)

        assert out.status == "closed"
        mock_archive.assert_called_once_with("discord-thread-route-cc")


class TestGetConversationRoute:
    async def test_returns_conversation_out(self, db_session):
        insert_guild(db_session, "g-conv-get")
        guild_pk = await _guild_pk("g-conv-get")

        async with database_module.AsyncSessionLocal() as db:
            conv, _ = await get_or_create_active_conversation(db, guild_pk, "user-1")

        async with database_module.AsyncSessionLocal() as db:
            out = await get_conversation("g-conv-get", conv.id, "user-1", db)

        assert out.id == conv.id
        assert out.status == "active"


class TestListConversationsRoute:
    """GET /api/guilds/{guild_id}/conversations (#1298)."""

    async def test_lists_conversations_most_recently_updated_first(self, db_session):
        insert_guild(db_session, "g-conv-list")
        older_id = insert_conversation(db_session, "g-conv-list", user_id="user-1")
        newer_id = insert_conversation(db_session, "g-conv-list", user_id="user-2")

        async with database_module.AsyncSessionLocal() as db:
            older = await db.get(Conversation, older_id)
            older.updated_at = datetime.now(UTC) + timedelta(minutes=1)
            db.add(older)
            await db.commit()
            out = await list_conversations("g-conv-list", None, "user-1", db)

        assert [c.id for c in out] == [older_id, newer_id]

    async def test_lists_preview_and_participants(self, db_session):
        insert_guild(db_session, "g-conv-preview")
        conv_id = insert_conversation(db_session, "g-conv-preview", user_id="user-1")
        now = datetime.now(UTC)
        async with database_module.AsyncSessionLocal() as db:
            conversation = await db.get(Conversation, conv_id)
            for i, (sender, user, role, content) in enumerate(
                [
                    (None, "user-1", None, "hello"),
                    ("foreman", None, None, "latest reply"),
                    ("foreman", None, "tool_use", "tool noise"),
                    ("user", "user-2", None, "newer human message"),
                ]
            ):
                db.add(
                    Message(
                        guild_id=conversation.guild_id,
                        conversation_id=conv_id,
                        from_agent=sender,
                        user_id=user,
                        role=role,
                        content=content,
                        message_type="chat",
                        created_at=now + timedelta(seconds=i),
                    )
                )
            await db.commit()
            [out] = await list_conversations("g-conv-preview", None, "user-1", db)

        assert out.preview == "latest reply"
        assert out.participants == ["user-1", "foreman", "user"]

    async def test_preview_is_null_without_plain_foreman_reply(self, db_session):
        insert_guild(db_session, "g-no-foreman")
        conv_id = insert_conversation(db_session, "g-no-foreman", user_id="user-1")
        guild_pk = await _guild_pk("g-no-foreman")
        async with database_module.AsyncSessionLocal() as db:
            for sender, role in [(None, None), ("foreman", "tool_result")]:
                db.add(
                    Message(
                        guild_id=guild_pk,
                        conversation_id=conv_id,
                        from_agent=sender,
                        user_id="user-1",
                        role=role,
                        content="not a preview",
                        message_type="chat",
                        created_at=datetime.now(UTC),
                    )
                )
            await db.commit()
            [out] = await list_conversations("g-no-foreman", None, "user-1", db)
        assert out.preview is None

    async def test_preview_breaks_timestamp_ties_and_truncates(self, db_session):
        insert_guild(db_session, "g-preview-tie")
        conv_id = insert_conversation(db_session, "g-preview-tie", user_id="user-1")
        guild_pk = await _guild_pk("g-preview-tie")
        now = datetime.now(UTC)
        async with database_module.AsyncSessionLocal() as db:
            for content in ["old reply", "latest " * 100]:
                db.add(
                    Message(
                        guild_id=guild_pk,
                        conversation_id=conv_id,
                        from_agent="foreman",
                        content=content,
                        message_type="chat",
                        created_at=now,
                    )
                )
                await db.flush()
            await db.commit()
            [out] = await list_conversations("g-preview-tie", None, "user-1", db)
        assert out.preview == ("latest " * 100)[:200]

    async def test_summary_does_not_return_message_history_from_database(self, db_session):
        insert_guild(db_session, "g-summary-bounded")
        conv_id = insert_conversation(db_session, "g-summary-bounded", user_id="user-1")
        guild_pk = await _guild_pk("g-summary-bounded")
        now = datetime.now(UTC)
        async with database_module.AsyncSessionLocal() as db:
            for i in range(300):
                db.add(
                    Message(
                        guild_id=guild_pk,
                        conversation_id=conv_id,
                        from_agent="foreman" if i % 2 else None,
                        user_id="user-1",
                        content=f"message {i}",
                        message_type="chat",
                        created_at=now + timedelta(seconds=i),
                    )
                )
            await db.commit()
            returned_rows = []

            def record_rows(conn, cursor, statement, parameters, context, executemany):
                if "messages" in statement:
                    returned_rows.append(cursor.rowcount)

            connection = await db.connection()
            event.listen(connection.sync_connection, "after_cursor_execute", record_rows)
            try:
                [out] = await list_conversations("g-summary-bounded", None, "user-1", db)
            finally:
                event.remove(connection.sync_connection, "after_cursor_execute", record_rows)
        assert out.preview == "message 299"
        assert out.participants == ["user-1", "foreman"]
        assert returned_rows and all(0 <= count <= 3 for count in returned_rows)
        # Preview, message senders, and task-log senders each return bounded summaries.
        assert len(returned_rows) <= 3

    async def test_loads_linked_issues_in_one_batch(self, db_session):
        insert_guild(db_session, "g-links-batch")
        conversation_ids = [insert_conversation(db_session, "g-links-batch") for _ in range(4)]
        async with database_module.AsyncSessionLocal() as db:
            for conversation_id in conversation_ids:
                await db.execute(
                    link_conversation_entity(conversation_id, issue_number=15, repo="acme/widgets")
                )
            await db.commit()
            binding_queries = []

            def record_queries(conn, cursor, statement, parameters, context, executemany):
                if "conversation_tasks.issue_number IS NOT NULL" in statement:
                    binding_queries.append(statement)

            connection = await db.connection()
            event.listen(connection.sync_connection, "after_cursor_execute", record_queries)
            try:
                out = await list_conversations("g-links-batch", None, "user-1", db)
            finally:
                event.remove(connection.sync_connection, "after_cursor_execute", record_queries)
        assert {conversation.id for conversation in out} == set(conversation_ids)
        assert all(
            [issue.model_dump() for issue in conversation.linked_issues]
            == [{"repo": "acme/widgets", "issue_number": 15}]
            for conversation in out
        )
        assert len(binding_queries) == 1

    async def test_includes_unfinished_task_trees(self, db_session):
        insert_guild(db_session, "g-trees")
        conv = insert_conversation(db_session, "g-trees")
        empty = insert_conversation(db_session, "g-trees")
        # Unlinked root and leaf join the conversation through parent links.
        insert_task(db_session, "g-trees", "t-root", phase="issue")
        insert_task(db_session, "g-trees", "t-mid", parent_task_id="t-root", conversation_id=conv)
        insert_task(db_session, "g-trees", "t-leaf", parent_task_id="t-mid")
        insert_task(db_session, "g-trees", "t-finished", conversation_id=conv)
        insert_task(db_session, "g-trees", "t-loose")
        with _sync_session(db_session) as session:
            session.execute(
                Task.__table__.update()
                .where(Task.__table__.c.id == "t-finished")
                .values(state="done", finished_at=datetime.now(UTC))
            )
            session.commit()
        async with database_module.AsyncSessionLocal() as db:
            out = await list_conversations("g-trees", None, "user-1", db)
        by_id = {c.id: c for c in out}
        assert by_id[empty].tasks == []
        [root] = by_id[conv].tasks
        assert root["id"] == "t-root"
        [mid] = root["children"]
        assert [t["id"] for t in mid["children"]] == ["t-leaf"]

    async def test_filters_by_status(self, db_session):
        insert_guild(db_session, "g-conv-list-status")
        conv_id = insert_conversation(db_session, "g-conv-list-status", user_id="user-1")

        async with database_module.AsyncSessionLocal() as db:
            conversation = await db.get(Conversation, conv_id)
            await close_conversation(db, conversation)

        async with database_module.AsyncSessionLocal() as db:
            active_only = await list_conversations("g-conv-list-status", "active", "user-1", db)
            closed_only = await list_conversations("g-conv-list-status", "closed", "user-1", db)

        assert active_only == []
        assert [c.id for c in closed_only] == [conv_id]

    @pytest.mark.parametrize("status", [None, "active"])
    async def test_active_conversations_are_not_truncated_by_history(self, db_session, status):
        insert_guild(db_session, "g-active-history")
        insert_guild(db_session, "g-other-history")
        guild_pk = await _guild_pk("g-active-history")
        other_pk = await _guild_pk("g-other-history")
        now = datetime.now(UTC)
        async with database_module.AsyncSessionLocal() as db:
            active = [
                Conversation(
                    guild_id=guild_pk,
                    name="deployment",
                    status="active",
                    created_at=now - timedelta(days=30),
                    updated_at=now - timedelta(days=30),
                )
                for _ in range(201)
            ]
            db.add_all(active)
            db.add_all(
                Conversation(
                    guild_id=guild_pk,
                    name="deployment",
                    status="closed" if i % 2 else "archived",
                    created_at=now,
                    updated_at=now + timedelta(seconds=i),
                )
                for i in range(201)
            )
            db.add(Conversation(guild_id=other_pk, status="active", created_at=now, updated_at=now))
            await db.commit()

            out = await list_conversations("g-active-history", status, "user-1", db)
            assert {c.id for c in out if c.status == "active"} == {c.id for c in active}
            assert all(c.guild_id == guild_pk for c in out)
            assert len(out) == (401 if status is None else 201)
            assert [(c.updated_at, c.id) for c in out] == sorted(
                [(c.updated_at, c.id) for c in out], reverse=True
            )

            search = await list_conversations(
                "g-active-history", status, "user-1", db, q="deployment"
            )
            assert len(search) == 200

    @pytest.mark.parametrize("status", [None, "active", "archived", "closed"])
    async def test_filters_before_pagination_and_includes_time_boundary(self, db_session, status):
        insert_guild(db_session, "g-filter-pages")
        insert_guild(db_session, "g-filter-other")
        guild_pk = await _guild_pk("g-filter-pages")
        other_pk = await _guild_pk("g-filter-other")
        since = datetime(2026, 1, 1, tzinfo=UTC)
        async with database_module.AsyncSessionLocal() as db:
            matches = [
                Conversation(
                    guild_id=guild_pk,
                    name="Deployment",
                    status=status or state,
                    created_at=since,
                    updated_at=since + timedelta(days=i),
                )
                for i, state in enumerate(["closed", "archived", "active"])
            ]
            db.add_all(matches)
            # Newer nonmatches must not consume a page slot; old matches fail the cutoff.
            nonmatches = [
                (other_pk, status or "active", "Deployment", 10),
                (guild_pk, status or "active", "Unrelated", 10),
                (guild_pk, status or "active", "Deployment", -1),
            ]
            if status is not None:
                other_status = "archived" if status == "active" else "active"
                nonmatches.append((guild_pk, other_status, "Deployment", 10))
            for owner, state, name, days in nonmatches:
                db.add(
                    Conversation(
                        guild_id=owner,
                        name=name,
                        status=state,
                        created_at=since,
                        updated_at=since + timedelta(days=days),
                    )
                )
            await db.commit()

            first = await list_conversations(
                "g-filter-pages",
                status,
                "user-1",
                db,
                q="deployment",
                updated_since=since,
                limit=2,
            )
            second = await list_conversations(
                "g-filter-pages",
                status,
                "user-1",
                db,
                q="deployment",
                updated_since=since,
                limit=2,
                offset=2,
            )

        assert [c.id for c in first] == [c.id for c in reversed(matches[1:])]
        assert [c.id for c in second] == [matches[0].id]
        assert all(c.guild_id == guild_pk for c in first + second)

    @pytest.mark.parametrize(
        ("status", "query"),
        [
            (None, None),
            (None, "needle"),
            ("active", None),
            ("archived", None),
            ("closed", "needle"),
        ],
    )
    async def test_explicit_pages_bypass_legacy_caps_with_stable_timestamp_ties(
        self, db_session, status, query
    ):
        insert_guild(db_session, "g-page-ties")
        guild_pk = await _guild_pk("g-page-ties")
        now = datetime.now(UTC)
        async with database_module.AsyncSessionLocal() as db:
            conversations = [
                Conversation(
                    guild_id=guild_pk,
                    name="Needle",
                    status=status or "archived",
                    created_at=now,
                    updated_at=now,
                )
                for _ in range(205)
            ]
            db.add_all(conversations)
            await db.commit()
            first = await list_conversations(
                "g-page-ties", status, "user-1", db, q=query, limit=200
            )
            second = await list_conversations(
                "g-page-ties", status, "user-1", db, q=query, limit=200, offset=200
            )
            end = await list_conversations(
                "g-page-ties", status, "user-1", db, q=query, limit=200, offset=205
            )

        expected_ids = sorted((c.id for c in conversations), reverse=True)
        assert [c.id for c in first] == expected_ids[:200]
        assert [c.id for c in second] == expected_ids[200:]
        assert len({c.id for c in first + second}) == 205
        assert end == []

    async def test_time_filter_without_limit_preserves_legacy_defaults(self, db_session):
        insert_guild(db_session, "g-time-legacy")
        guild_pk = await _guild_pk("g-time-legacy")
        since = datetime(2026, 1, 1, tzinfo=UTC)
        async with database_module.AsyncSessionLocal() as db:
            for status in ["active", "archived", "closed"]:
                for days in [-1, 0, 1]:
                    db.add(
                        Conversation(
                            guild_id=guild_pk,
                            status=status,
                            created_at=since,
                            updated_at=since + timedelta(days=days),
                        )
                    )
            await db.commit()
            out = await list_conversations("g-time-legacy", None, "user-1", db, updated_since=since)

        assert len(out) == 6
        assert all(c.updated_at >= since for c in out)
        assert {c.status for c in out} == {"active", "archived", "closed"}

    def test_pagination_and_time_query_validation_over_http(self, client):
        test_client, db_url = client
        insert_guild(db_url, "g-filter-http")
        conv_id = insert_conversation(db_url, "g-filter-http")
        token = make_auth_token(db_url)
        headers = {"Authorization": f"Bearer {token}"}
        url = "/api/guilds/g-filter-http/conversations"
        for params in [
            {"updated_since": "2026-01-01T00:00:00"},
            {"updated_since": "not-a-date"},
            {"limit": 0},
            {"limit": 201},
            {"offset": -1},
        ]:
            response = test_client.get(url, params=params, headers=headers)
            assert response.status_code == 422, (params, response.text)
        for limit in [1, 200]:
            response = test_client.get(
                url,
                params={"updated_since": "2000-01-01T01:00:00+01:00", "limit": limit, "offset": 0},
                headers=headers,
            )
            assert response.status_code == 200
            assert [c["id"] for c in response.json()] == [conv_id]

    async def test_rejects_invalid_status(self, db_session):
        insert_guild(db_session, "g-conv-list-bad-status")

        async with database_module.AsyncSessionLocal() as db:
            with pytest.raises(HTTPException) as exc_info:
                await list_conversations("g-conv-list-bad-status", "bogus", "user-1", db)
        assert exc_info.value.status_code == 400

    async def test_404_for_unknown_guild(self, db_session):
        async with database_module.AsyncSessionLocal() as db:
            with pytest.raises(HTTPException) as exc_info:
                await list_conversations("g-does-not-exist", None, "user-1", db)
        assert exc_info.value.status_code == 404

    async def test_scoped_to_guild(self, db_session):
        insert_guild(db_session, "g-conv-list-a")
        insert_guild(db_session, "g-conv-list-b")
        insert_conversation(db_session, "g-conv-list-a", user_id="user-1")

        async with database_module.AsyncSessionLocal() as db:
            out = await list_conversations("g-conv-list-b", None, "user-1", db)

        assert out == []


class TestSearchConversationsRoute:
    def test_search_http_requires_membership_and_returns_conversations(self, client):
        test_client, db_url = client
        insert_guild(db_url, "g-search-http")
        conv_id = insert_conversation(db_url, "g-search-http")
        with _sync_session(db_url) as db:
            conversation = db.get(Conversation, conv_id)
            conversation.name = "Deployment incidents"
            db.commit()
        url = "/api/guilds/g-search-http/conversations?q=deployments"
        assert test_client.get(url).status_code == 401
        outsider = make_auth_token(db_url, user_id="outsider")
        assert (
            test_client.get(url, headers={"Authorization": f"Bearer {outsider}"}).status_code == 403
        )
        member = make_auth_token(db_url)
        response = test_client.get(url, headers={"Authorization": f"Bearer {member}"})
        assert response.status_code == 200
        assert [c["id"] for c in response.json()] == [conv_id]
        assert response.json()[0]["name"] == "Deployment incidents"

    @pytest.mark.parametrize(
        ("query", "status", "matches"),
        [
            (" PIPELINE ", None, True),
            ("needle", None, True),
            ("100%_", None, True),
            ("pipelines", None, True),
            ("needles completion", None, True),
            ("needle missing", None, False),
            ("need", None, False),
            ("the and", None, False),
            ("%_", None, False),
            ("' OR 1=1 --", None, False),
            ("needle", "archived", True),
            ("needle", "active", False),
            ("missing", None, False),
        ],
    )
    async def test_searches_names_and_messages_within_guild(
        self, db_session, query, status, matches
    ):
        insert_guild(db_session, "g-search")
        insert_guild(db_session, "g-other")
        guild_pk = await _guild_pk("g-search")
        now = datetime.now(UTC)
        async with database_module.AsyncSessionLocal() as db:
            conversation = Conversation(
                guild_id=guild_pk,
                name="Deploy pipeline",
                status="archived",
                created_at=now,
                updated_at=now,
            )
            other = Conversation(
                guild_id=await _guild_pk("g-other"),
                name="Deploy pipeline",
                created_at=now,
                updated_at=now,
            )
            nonmatch = Conversation(
                guild_id=guild_pk,
                name="100xx",
                created_at=now,
                updated_at=now,
            )
            db.add_all([conversation, other, nonmatch])
            await db.flush()
            for owner in (conversation, other):
                for _ in range(2):
                    db.add(
                        Message(
                            guild_id=owner.guild_id,
                            conversation_id=owner.id,
                            content="A needle at 100%_ completion",
                            message_type="chat",
                            created_at=now,
                        )
                    )
            await db.commit()
            out = await list_conversations("g-search", status, "user-1", db, q=query)

        assert [c.id for c in out] == ([conversation.id] if matches else [])

    async def test_search_tracks_message_edits_and_conversation_renames(self, db_session):
        insert_guild(db_session, "g-search-edit")
        guild_pk = await _guild_pk("g-search-edit")
        conv_id = insert_conversation(db_session, "g-search-edit", user_id="user-1")
        async with database_module.AsyncSessionLocal() as db:
            conversation = await db.get(Conversation, conv_id)
            conversation.name = None
            message = Message(
                guild_id=guild_pk,
                conversation_id=conv_id,
                content="Running deployments",
                message_type="chat",
                created_at=datetime.now(UTC),
            )
            db.add(message)
            await db.commit()
            out = await list_conversations("g-search-edit", None, "user-1", db, q="deployment")
            assert [c.id for c in out] == [conv_id]

            message.content = "Resolved incident"
            await db.commit()
            assert (
                await list_conversations("g-search-edit", None, "user-1", db, q="deployment") == []
            )
            conversation.name = "Deployment guide"
            await db.commit()
            out = await list_conversations("g-search-edit", None, "user-1", db, q="deployment")
            assert [c.id for c in out] == [conv_id]

    async def test_excludes_unlinked_and_wrong_guild_messages(self, db_session):
        insert_guild(db_session, "g-search-scope")
        insert_guild(db_session, "g-search-other")
        guild_pk = await _guild_pk("g-search-scope")
        other_pk = await _guild_pk("g-search-other")
        conv_id = insert_conversation(db_session, "g-search-scope", user_id="user-1")
        async with database_module.AsyncSessionLocal() as db:
            for owner, conversation_id in [(guild_pk, None), (other_pk, conv_id)]:
                db.add(
                    Message(
                        guild_id=owner,
                        conversation_id=conversation_id,
                        content="secret needle",
                        message_type="chat",
                        created_at=datetime.now(UTC),
                    )
                )
            await db.commit()
            assert await list_conversations("g-search-scope", None, "user-1", db, q="needle") == []
            # Whitespace retains the existing unfiltered list behavior.
            out = await list_conversations("g-search-scope", None, "user-1", db, q="  ")
            assert [c.id for c in out] == [conv_id]

    async def test_searches_before_applying_result_limit(self, db_session):
        insert_guild(db_session, "g-search-old")
        guild_pk = await _guild_pk("g-search-old")
        now = datetime.now(UTC)
        async with database_module.AsyncSessionLocal() as db:
            older = Conversation(
                guild_id=guild_pk,
                name="Old needle",
                status="closed",
                created_at=now - timedelta(days=1),
                updated_at=now - timedelta(days=1),
            )
            db.add(older)
            db.add_all(
                [
                    Conversation(
                        guild_id=guild_pk,
                        name="Recent",
                        status="closed",
                        created_at=now,
                        updated_at=now,
                    )
                    for _ in range(200)
                ]
            )
            await db.commit()
            out = await list_conversations("g-search-old", None, "user-1", db)
            assert older.id not in [c.id for c in out]
            out = await list_conversations("g-search-old", None, "user-1", db, q="needle")
            assert [c.id for c in out] == [older.id]


class TestListConversationMessagesRoute:
    """GET /api/guilds/{guild_id}/conversations/{conversation_id}/messages (#1298)."""

    async def test_returns_messages_oldest_first(self, db_session):
        insert_guild(db_session, "g-conv-msgs")
        conv_id = insert_conversation(db_session, "g-conv-msgs", user_id="user-1")

        with patch.object(triggers, "trigger_foreman", new=AsyncMock()):
            async with database_module.AsyncSessionLocal() as db:
                await post_conversation_message(
                    "g-conv-msgs", conv_id, ConversationMessageCreate(content="first"), "user-1", db
                )
            async with database_module.AsyncSessionLocal() as db:
                await post_conversation_message(
                    "g-conv-msgs",
                    conv_id,
                    ConversationMessageCreate(content="second"),
                    "user-1",
                    db,
                )

        async with database_module.AsyncSessionLocal() as db:
            out = await list_conversation_messages("g-conv-msgs", conv_id, "user-1", db)

        assert [m["content"] for m in out["messages"]] == ["first", "second"]
        assert out["has_previous"] is False

    async def test_404_for_unknown_conversation(self, db_session):
        insert_guild(db_session, "g-conv-msgs-missing")

        async with database_module.AsyncSessionLocal() as db:
            with pytest.raises(HTTPException) as exc_info:
                await list_conversation_messages("g-conv-msgs-missing", 999999, "user-1", db)
        assert exc_info.value.status_code == 404
