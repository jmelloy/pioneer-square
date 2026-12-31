"""Tests for the periodic conversation-health sweep (issues #1167, #1299).

``sweep_conversations`` ages conversations along their lifecycle
(active -> archived -> closed). A fixed five-minute timer drives maintenance
independently of Foreman LLM polling and Discord events.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, call, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel.ext.asyncio.session import AsyncSession

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import database as database_module
import foreman.conversation_maintenance as conversation_maintenance
from _test_config import TEST_DATABASE_URL
from auth_deps import get_guild_pk
from conversation_activity import publish_activity
from foreman.conversation_service import get_or_create_active_conversation
from helpers import create_db, insert_guild, insert_task, truncate_all
from models import Conversation, ConversationTask, GithubIssue, GithubPullRequest, Guild
from sqlmodel import col, select, update


@pytest.fixture()
def db_session(monkeypatch):
    """Provide the PostgreSQL test database, isolated per test."""
    create_db(TEST_DATABASE_URL)
    truncate_all(TEST_DATABASE_URL)

    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    monkeypatch.setattr(
        conversation_maintenance, "CONVERSATION_AUTO_CLOSE_AFTER_SECONDS", 14 * 24 * 3600.0
    )

    engine = create_async_engine(TEST_DATABASE_URL, echo=False, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(database_module, "AsyncSessionLocal", session_factory)

    yield TEST_DATABASE_URL


@pytest.fixture()
def tracked_sessions(db_session, monkeypatch):
    sessions = []
    factory = database_module.AsyncSessionLocal

    def tracked_factory():
        session = factory()
        sessions.append(session)
        return session

    monkeypatch.setattr(database_module, "AsyncSessionLocal", tracked_factory)
    return sessions


async def _guild_pk(guild_id: str) -> int:
    async with database_module.AsyncSessionLocal() as db:
        pk = await get_guild_pk(db, guild_id)
    assert pk is not None
    return pk


async def _backdate(conversation_id: int, updated_at: datetime, status: str | None = None) -> None:
    async with database_module.AsyncSessionLocal() as db:
        conversation = await db.get(Conversation, conversation_id)
        conversation.updated_at = updated_at
        if status:
            conversation.status = status
        db.add(conversation)
        await db.commit()


async def _new_conversation(guild_id: str) -> int:
    guild_pk = await _guild_pk(guild_id)
    async with database_module.AsyncSessionLocal() as db:
        conversation, _ = await get_or_create_active_conversation(db, guild_pk, "user-1")
    return conversation.id


async def _status(conversation_id: int) -> str:
    async with database_module.AsyncSessionLocal() as db:
        return (await db.get(Conversation, conversation_id)).status


ZERO = {"archived": 0, "closed": 0}


class TestSweepConversations:
    async def test_fixed_timer_sweeps_live_guilds_and_retries_after_db_error(self, db_session):
        insert_guild(db_session, "g-maintenance")
        insert_guild(db_session, "g-maintenance-idle")
        insert_guild(db_session, "g-maintenance-deleted")
        async with database_module.AsyncSessionLocal() as db:
            await db.exec(
                update(Guild)
                .where(Guild.slug == "g-maintenance-deleted")
                .values(deleted_at=datetime.now(UTC))
            )
            await db.commit()

        get_db = conversation_maintenance.get_db
        attempts = 0

        async def flaky_get_db():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("temporary DB failure")
            return await get_db()

        with (
            patch("foreman.conversation_maintenance.asyncio") as clock,
            patch("foreman.conversation_maintenance.get_db", side_effect=flaky_get_db),
            patch("foreman.conversation_maintenance.sweep_conversations", AsyncMock()) as sweep,
        ):
            clock.sleep = AsyncMock(side_effect=[None, None, asyncio.CancelledError])
            with pytest.raises(asyncio.CancelledError):
                await conversation_maintenance.conversation_maintenance_sweeper()

        assert clock.sleep.await_args_list == [call(300), call(300), call(300)]
        assert sorted(args.args[0] for args in sweep.await_args_list) == [
            "g-maintenance",
            "g-maintenance-idle",
        ]

    async def test_leaves_fresh_active_conversation_untouched(self, db_session):
        insert_guild(db_session, "g-sweep-fresh")
        conv_id = await _new_conversation("g-sweep-fresh")

        summary = await conversation_maintenance.sweep_conversations("g-sweep-fresh")

        assert summary == ZERO
        assert await _status(conv_id) == "active"

    async def test_archives_stale_active_conversation(self, db_session):
        insert_guild(db_session, "g-sweep-archive")
        conv_id = await _new_conversation("g-sweep-archive")
        await _backdate(conv_id, datetime.now(UTC) - timedelta(minutes=61))

        with patch("discord_notifier.is_configured", return_value=False):
            summary = await conversation_maintenance.sweep_conversations("g-sweep-archive")

        assert summary == {"archived": 1, "closed": 0}
        assert await _status(conv_id) == "archived"

    @pytest.mark.parametrize("state", ["pending", "working", "awaiting-review", "done", "failed"])
    async def test_unfinished_tasks_prevent_archiving(self, db_session, state):
        insert_guild(db_session, "g-sweep-tasks")
        conv_id = await _new_conversation("g-sweep-tasks")
        await _backdate(conv_id, datetime.now(UTC) - timedelta(hours=5))
        insert_task(db_session, "g-sweep-tasks", "t-sweep", state=state, conversation_id=conv_id)

        async with database_module.AsyncSessionLocal() as db:
            await db.execute(
                update(ConversationTask).values(
                    last_message_at=datetime.now(UTC) - timedelta(hours=5)
                )
            )
            await db.commit()

        with patch("discord_notifier.is_configured", return_value=False):
            summary = await conversation_maintenance.sweep_conversations("g-sweep-tasks")

        should_archive = state in {"done", "failed"}
        assert summary == {"archived": int(should_archive), "closed": 0}
        assert await _status(conv_id) == ("archived" if should_archive else "active")

    async def test_worker_update_does_not_delay_archiving(self, db_session):
        insert_guild(db_session, "g-sweep-worker")
        conv_id = await _new_conversation("g-sweep-worker")
        old = datetime.now(UTC) - timedelta(hours=5)
        await _backdate(conv_id, old)
        insert_task(db_session, "g-sweep-worker", "t-sweep", state="done", conversation_id=conv_id)
        guild_pk = await _guild_pk("g-sweep-worker")
        async with database_module.AsyncSessionLocal() as db:
            await db.execute(update(ConversationTask).values(last_message_at=old))
            await db.commit()
            with patch("conversation_activity.broadcast_msg", AsyncMock()):
                await publish_activity(
                    db,
                    guild_id="g-sweep-worker",
                    guild_pk=guild_pk,
                    conversation_id=conv_id,
                    task_id="t-sweep",
                    sender="worker",
                    content="Task complete",
                    source="worker",
                    mirror=False,
                )

        with patch("discord_notifier.is_configured", return_value=False):
            summary = await conversation_maintenance.sweep_conversations("g-sweep-worker")

        assert summary == {"archived": 1, "closed": 0}
        assert await _status(conv_id) == "archived"

    async def test_keeps_conversation_idle_less_than_one_hour(self, db_session):
        insert_guild(db_session, "g-sweep-recent")
        conv_id = await _new_conversation("g-sweep-recent")
        await _backdate(conv_id, datetime.now(UTC) - timedelta(minutes=59))

        assert await conversation_maintenance.sweep_conversations("g-sweep-recent") == ZERO
        assert await _status(conv_id) == "active"

    async def test_closes_stale_archived_conversation(self, db_session):
        insert_guild(db_session, "g-sweep-close")
        conv_id = await _new_conversation("g-sweep-close")
        await _backdate(conv_id, datetime.now(UTC) - timedelta(days=15), status="archived")

        with patch("discord_notifier.is_configured", return_value=False):
            summary = await conversation_maintenance.sweep_conversations("g-sweep-close")

        assert summary == {"archived": 0, "closed": 1}
        assert await _status(conv_id) == "closed"

    async def test_archive_mirrors_to_discord_and_broadcasts(self, db_session, tracked_sessions):
        insert_guild(db_session, "g-sweep-mirror")
        conv_id = await _new_conversation("g-sweep-mirror")
        async with database_module.AsyncSessionLocal() as db:
            conversation = await db.get(Conversation, conv_id)
            conversation.discord_thread_id = "discord-sweep-1"
            db.add(conversation)
            await db.commit()
        await _backdate(conv_id, datetime.now(UTC) - timedelta(days=4))

        network_transactions = []

        async def assert_no_transaction(*args, **kwargs):
            network_transactions.append(
                any(session.in_transaction() for session in tracked_sessions)
            )

        with (
            patch("discord_notifier.is_configured", return_value=False),
            patch(
                "discord.thread_mirror.on_thread_updated",
                AsyncMock(side_effect=assert_no_transaction),
            ) as mock_mirror,
            patch(
                "foreman.conversation_service.broadcast",
                AsyncMock(side_effect=assert_no_transaction),
            ) as mock_broadcast,
        ):
            await conversation_maintenance.sweep_conversations("g-sweep-mirror")

        assert network_transactions == [False, False]
        assert not any(session.in_transaction() for session in tracked_sessions)

        mock_mirror.assert_awaited_once_with("discord-sweep-1", status="archived")
        assert mock_broadcast.await_args.args[1]["type"] == "conversation-updated"

    async def test_unknown_guild_returns_zeroed_summary(self, db_session):
        summary = await conversation_maintenance.sweep_conversations("g-does-not-exist")
        assert summary == ZERO

    async def test_notifies_discord_only_when_something_changed(self, db_session):
        insert_guild(db_session, "g-sweep-notify")
        conv_id = await _new_conversation("g-sweep-notify")
        await _backdate(conv_id, datetime.now(UTC) - timedelta(days=4))

        with (
            patch("discord_notifier.is_configured", return_value=True),
            patch("discord_notifier.notify", new_callable=AsyncMock) as mock_notify,
            patch("discord_notifier._bot_request", new_callable=AsyncMock),
        ):
            await conversation_maintenance.sweep_conversations("g-sweep-notify")

        mock_notify.assert_awaited_once()
        assert mock_notify.call_args.kwargs["ps_guild_slug"] == "g-sweep-notify"

    async def test_quiet_sweep_does_not_notify_discord(self, db_session):
        insert_guild(db_session, "g-sweep-quiet")
        await _new_conversation("g-sweep-quiet")

        with (
            patch("discord_notifier.is_configured", return_value=True),
            patch("discord_notifier.notify", new_callable=AsyncMock) as mock_notify,
        ):
            await conversation_maintenance.sweep_conversations("g-sweep-quiet")

        mock_notify.assert_not_awaited()

    async def test_sweep_never_raises_on_db_error(self, db_session, monkeypatch):
        async def _boom(*args, **kwargs):
            raise RuntimeError("db exploded")

        monkeypatch.setattr(conversation_maintenance, "_sweep_conversations_once", _boom)

        summary = await conversation_maintenance.sweep_conversations("g-anything")

        assert summary == ZERO

    @pytest.mark.parametrize("kind", ["pr", "issue"])
    @pytest.mark.parametrize(
        "age_hours,archive_hours,entity,expected",
        [
            (3, 4, {"state": "closed"}, False),
            (5, 4, {"state": "open"}, False),
            (5, 4, {"state": "closed"}, True),
            (5, 4, RuntimeError("GitHub unavailable"), False),
            (5, 8, {"state": "closed"}, False),
            (9, 8, {"state": "closed"}, True),
        ],
    )
    async def test_entity_binding_archive_rules(
        self,
        db_session,
        tracked_sessions,
        monkeypatch,
        kind,
        age_hours,
        archive_hours,
        entity,
        expected,
    ):
        monkeypatch.setattr(
            conversation_maintenance,
            "CONVERSATION_AUTO_ARCHIVE_AFTER_SECONDS",
            archive_hours * 3600,
        )
        insert_guild(db_session, "g-bind")
        conv_id = await _new_conversation("g-bind")
        await _backdate(conv_id, datetime.now(UTC) - timedelta(days=40))
        async with database_module.AsyncSessionLocal() as db:
            binding = ConversationTask(
                conversation_id=conv_id,
                repo="acme/widgets",
                pr_number=42 if kind == "pr" else None,
                issue_number=42 if kind == "issue" else None,
                last_message_at=datetime.now(UTC) - timedelta(hours=age_hours),
            )
            db.add(binding)
            await db.commit()

        async def token_lookup(*args, **kwargs):
            assert not any(session.in_transaction() for session in tracked_sessions)
            return ("token", "user")

        def github_lookup(*args):
            assert not any(session.in_transaction() for session in tracked_sessions)
            if isinstance(entity, Exception):
                raise entity
            return {"number": 42, **entity}

        with (
            patch("foreman.tools._guild_github_token", AsyncMock(side_effect=token_lookup)),
            patch("foreman.tools._gh_api", side_effect=github_lookup) as api,
            patch("discord_notifier.is_configured", return_value=False),
        ):
            result = await conversation_maintenance.sweep_conversations("g-bind")
        assert result == {"archived": int(expected), "closed": 0}
        assert await _status(conv_id) == ("archived" if expected else "active")
        if age_hours < archive_hours:
            api.assert_not_called()
        else:
            endpoint = "pulls" if kind == "pr" else "issues"
            api.assert_called_once_with(f"/repos/acme/widgets/{endpoint}/42", "token")
        async with database_module.AsyncSessionLocal() as db:
            row = (
                await db.exec(
                    select(ConversationTask).where(col(ConversationTask.conversation_id) == conv_id)
                )
            ).one()
            assert (row.archived_at is not None) == expected

    @pytest.mark.parametrize("kind", ["pr", "issue"])
    @pytest.mark.parametrize(
        "state,cache_age_minutes,github_error,expected,fetch",
        [
            ("closed", 1, False, True, False),
            ("open", 1, False, False, False),
            ("closed", 10, False, True, False),
            ("open", 10, False, False, True),
            ("open", 10, True, False, True),
        ],
    )
    async def test_uses_fresh_database_cache_before_github(
        self, db_session, kind, state, cache_age_minutes, github_error, expected, fetch
    ):
        insert_guild(db_session, "g-cache")
        conv_id = await _new_conversation("g-cache")
        now = datetime.now(UTC)
        await _backdate(conv_id, now - timedelta(hours=5))
        model = GithubPullRequest if kind == "pr" else GithubIssue
        async with database_module.AsyncSessionLocal() as db:
            db.add(
                ConversationTask(
                    conversation_id=conv_id,
                    repo="acme/widgets",
                    pr_number=42 if kind == "pr" else None,
                    issue_number=42 if kind == "issue" else None,
                    last_message_at=now - timedelta(hours=5),
                )
            )
            db.add(
                model(
                    repo="acme/widgets",
                    number=42,
                    title="Cached entity",
                    state=state,
                    created_at=now,
                    updated_at=now,
                    last_refreshed_at=now - timedelta(minutes=cache_age_minutes),
                )
            )
            await db.commit()
        with (
            patch(
                "foreman.tools._guild_github_token", AsyncMock(return_value=("token", "user"))
            ) as token,
            patch(
                "foreman.tools._gh_api",
                return_value={"number": 42, "state": "open"},
                side_effect=RuntimeError("GitHub unavailable") if github_error else None,
            ) as api,
            patch("discord_notifier.is_configured", return_value=False),
        ):
            result = await conversation_maintenance.sweep_conversations("g-cache")
        assert result == {"archived": int(expected), "closed": 0}
        assert api.call_count == int(fetch)
        assert token.await_count == int(fetch)
        assert await _status(conv_id) == ("archived" if expected else "active")
        if fetch and not github_error:
            async with database_module.AsyncSessionLocal() as db:
                row = (await db.exec(select(model).where(model.number == 42))).one()
                assert row.state == "open"
                assert row.last_refreshed_at > now

    async def test_old_merged_pr_cache_does_not_require_github(self, db_session):
        insert_guild(db_session, "g-merged-cache")
        conv_id = await _new_conversation("g-merged-cache")
        now = datetime.now(UTC)
        await _backdate(conv_id, now - timedelta(hours=5))
        async with database_module.AsyncSessionLocal() as db:
            db.add(
                ConversationTask(
                    conversation_id=conv_id,
                    repo="acme/widgets",
                    pr_number=42,
                    last_message_at=now - timedelta(hours=5),
                )
            )
            db.add(
                GithubPullRequest(
                    repo="acme/widgets",
                    number=42,
                    title="Merged PR",
                    state="merged",
                    merged=True,
                    created_at=now,
                    updated_at=now,
                    last_refreshed_at=now - timedelta(days=30),
                )
            )
            await db.commit()
        with (
            patch("foreman.tools._guild_github_token", AsyncMock()) as token,
            patch("foreman.tools._gh_api") as api,
            patch("discord_notifier.is_configured", return_value=False),
        ):
            result = await conversation_maintenance.sweep_conversations("g-merged-cache")
        assert result == {"archived": 1, "closed": 0}
        assert await _status(conv_id) == "archived"
        token.assert_not_awaited()
        api.assert_not_called()

    async def test_message_during_github_lookup_prevents_archiving(self, db_session):
        insert_guild(db_session, "g-race")
        conv_id = await _new_conversation("g-race")
        await _backdate(conv_id, datetime.now(UTC) - timedelta(hours=5))
        async with database_module.AsyncSessionLocal() as db:
            db.add(
                ConversationTask(
                    conversation_id=conv_id,
                    repo="acme/widgets",
                    pr_number=42,
                    last_message_at=datetime.now(UTC) - timedelta(hours=5),
                )
            )
            await db.commit()

        async def reply_during_lookup(*args, **kwargs):
            async with database_module.AsyncSessionLocal() as db:
                await db.exec(update(ConversationTask).values(last_message_at=datetime.now(UTC)))
                await db.commit()
            return {"number": 42, "state": "closed"}

        with (
            patch("foreman.tools._guild_github_token", AsyncMock(return_value=("token", "user"))),
            patch(
                "foreman.conversation_maintenance.asyncio.to_thread",
                side_effect=reply_during_lookup,
            ),
        ):
            assert await conversation_maintenance.sweep_conversations("g-race") == ZERO
        assert await _status(conv_id) == "active"

    async def test_recent_terminal_task_binding_stays_active(self, db_session):
        insert_guild(db_session, "g-recent-bind")
        conv_id = await _new_conversation("g-recent-bind")
        insert_task(
            db_session, "g-recent-bind", "t-recent-bind", state="done", conversation_id=conv_id
        )
        await _backdate(conv_id, datetime.now(UTC) - timedelta(days=40))
        assert await conversation_maintenance.sweep_conversations("g-recent-bind") == ZERO

    @pytest.mark.parametrize("failure", [None, "missing", "credentials", "read"])
    async def test_mixed_installations_archive_only_successful_reads(self, db_session, failure):
        from github_credentials import GithubOperation

        guild_id = "g-mixed-installations"
        insert_guild(db_session, guild_id)
        now = datetime.now(UTC)
        conversations = {}
        guild_pk = await _guild_pk(guild_id)
        for repo in ("first/repo", "second/repo"):
            async with database_module.AsyncSessionLocal() as db:
                conversation, _ = await get_or_create_active_conversation(db, guild_pk, repo)
                conv_id = conversation.id
            conversations[repo] = conv_id
            await _backdate(conv_id, now - timedelta(hours=5))
            async with database_module.AsyncSessionLocal() as db:
                for number in (1, 2):
                    db.add(
                        ConversationTask(
                            conversation_id=conv_id,
                            repo=repo,
                            issue_number=number,
                            last_message_at=now - timedelta(hours=5),
                        )
                    )
                await db.commit()

        async def credentials(slug, *, repo, operation):
            assert slug == guild_id
            assert operation == GithubOperation.READ
            if repo == "first/repo":
                if failure == "credentials":
                    raise RuntimeError("Installation unavailable")
                if failure == "missing":
                    return None
            return (f"token:{repo}", "app")

        def read(path, token):
            repo = "/".join(path.split("/")[2:4])
            assert token == f"token:{repo}"
            if repo == "first/repo" and failure == "read":
                raise RuntimeError("Repository unavailable")
            return {"number": int(path.rsplit("/", 1)[1]), "state": "closed"}

        with (
            patch("foreman.tools._guild_github_token", side_effect=credentials) as resolve,
            patch("foreman.tools._gh_api", side_effect=read) as api,
            patch("discord_notifier.is_configured", return_value=False),
        ):
            result = await conversation_maintenance.sweep_conversations(guild_id)

        assert result == {"archived": 1 if failure else 2, "closed": 0}
        assert await _status(conversations["second/repo"]) == "archived"
        assert await _status(conversations["first/repo"]) == ("active" if failure else "archived")
        second_calls = [c for c in resolve.await_args_list if c.kwargs["repo"] == "second/repo"]
        assert len(second_calls) == 1
        assert api.call_count == (2 if failure in {"missing", "credentials"} else 4)
        async with database_module.AsyncSessionLocal() as db:
            bindings = (await db.exec(select(ConversationTask))).all()
        assert all(
            (binding.archived_at is not None) == (binding.repo == "second/repo" or not failure)
            for binding in bindings
        )

    async def test_missing_credentials_keep_binding_active(self, db_session):
        insert_guild(db_session, "g-no-token")
        conv_id = await _new_conversation("g-no-token")
        await _backdate(conv_id, datetime.now(UTC) - timedelta(days=40))
        async with database_module.AsyncSessionLocal() as db:
            db.add(
                ConversationTask(
                    conversation_id=conv_id,
                    pr_number=1,
                    repo="acme/widgets",
                    last_message_at=datetime.now(UTC) - timedelta(days=31),
                )
            )
            await db.commit()
        with patch("foreman.tools._guild_github_token", AsyncMock(return_value=None)):
            assert await conversation_maintenance.sweep_conversations("g-no-token") == ZERO
