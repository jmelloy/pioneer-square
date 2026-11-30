"""Real PostgreSQL coverage for typed bindings, migration round trips and archival."""

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import database
import discord_notifier
import httpx
import pytest
from _test_config import TEST_DATABASE_URL
from alembic.migration import MigrationContext
from alembic.operations import Operations
from discord import bindings, gateway, router
from helpers import _sync_session, insert_guild, insert_task
from models import ConversationBinding
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession


@pytest.fixture
async def db_url(monkeypatch, _setup_schema):
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    monkeypatch.setattr(
        database,
        "AsyncSessionLocal",
        async_sessionmaker(
            engine,
            class_=AsyncSession,
            expire_on_commit=False,
        ),
    )
    yield TEST_DATABASE_URL
    await engine.dispose()


def _binding(db_url, thread_id, *, days=31, archived=False, **subject):
    now = datetime.now(UTC)
    with _sync_session(db_url) as db:
        row = ConversationBinding(
            discord_thread_id=thread_id,
            created_at=now - timedelta(days=60),
            last_message_at=now - timedelta(days=days),
            archived_at=now if archived else None,
            **subject,
        )
        db.add(row)
        db.commit()
        return row.id


@pytest.mark.parametrize(
    "subject",
    [
        {},
        {"pr_number": 1},
        {"issue_number": 1, "repo": " "},
        {"pr_number": 1, "issue_number": 2, "repo": "org/repo"},
    ],
)
async def test_subject_constraints(db_url, subject):
    with pytest.raises(IntegrityError):
        _binding(db_url, "invalid-subject", **subject)


async def test_lookup_save_routing_and_activity(db_url):
    insert_guild(db_url, "g-binding-route")
    insert_task(db_url, "g-binding-route", "t-binding-route", state="working")
    for kind, key, thread in [
        ("task_stream", "t-binding-route", "typed-task"),
        ("pr", "org/bindings#42", "typed-pr"),
        ("issue", "org/bindings#43", "typed-issue"),
    ]:
        await discord_notifier._save_thread(kind, key, thread)
        await discord_notifier._save_thread(kind, key, "losing-concurrent-thread")
        assert await discord_notifier._lookup_thread(kind, key) == thread
        assert await router._lookup_binding(thread) == (
            "issue" if kind == "pr" else kind,
            key,
        )
        assert await gateway._query_channel_wired(thread)
    assert await discord_notifier._lookup_thread("issue", "org/bindings#42") == "typed-pr"
    row_id = _binding(
        db_url, "reactivated-binding", issue_number=77, repo="org/bindings", archived=True
    )
    await bindings.touch_thread("reactivated-binding")
    async with database.AsyncSessionLocal() as db:
        row = await db.get(ConversationBinding, row_id)
        assert row.archived_at is None
        assert row.last_message_at > datetime.now(UTC) - timedelta(seconds=10)


async def test_archive_only_terminal_and_inactive(db_url, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    post = AsyncMock(side_effect=lambda method, *args: [] if method == "get" else {})
    monkeypatch.setattr(discord_notifier, "_bot_request", post)
    insert_guild(db_url, "g-binding-archive")
    for state in ("done", "failed", "cancelled", "working", "pending"):
        task_id = f"t-binding-{state}"
        insert_task(db_url, "g-binding-archive", task_id, state=state)
        _binding(db_url, f"archive-{state}", task_id=task_id)
    _binding(db_url, "archive-pr", repo="org/archive", pr_number=42)
    _binding(db_url, "archive-issue", repo="org/archive", issue_number=43)
    _binding(db_url, "open-issue", repo="org/archive", issue_number=44)
    _binding(db_url, "recent-issue", repo="org/archive", issue_number=45, days=29)
    _binding(db_url, "already-archived", repo="org/archive", issue_number=46, archived=True)

    async def closed(row):
        return row.issue_number != 44

    monkeypatch.setattr(bindings, "github_closed", AsyncMock(side_effect=closed))
    assert await bindings.archive_inactive_bindings() == 5
    paths = {call.args[1] for call in post.await_args_list if call.args[0] == "patch"}
    assert paths == {
        f"/channels/archive-{suffix}"
        for suffix in (
            "done",
            "failed",
            "cancelled",
            "pr",
            "issue",
        )
    }
    assert await bindings.archive_inactive_bindings() == 0


async def test_archive_api_errors_retry_and_activity_race(db_url, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    post = AsyncMock(side_effect=lambda method, *args: [] if method == "get" else None)
    monkeypatch.setattr(discord_notifier, "_bot_request", post)
    failed_id = _binding(db_url, "discord-failed", repo="org/retry", pr_number=51)
    _binding(db_url, "github-failed", repo="org/retry", issue_number=52)
    _binding(db_url, "new-message", repo="org/retry", issue_number=53)

    async def closed(row):
        if row.repo != "org/retry":
            return False
        if row.issue_number == 52:
            raise httpx.ConnectError("GitHub unavailable")
        if row.issue_number == 53:
            await bindings.touch_thread(row.discord_thread_id)
        return True

    monkeypatch.setattr(bindings, "github_closed", closed)
    assert await bindings.archive_inactive_bindings() == 0
    patches = [call.args for call in post.await_args_list if call.args[0] == "patch"]
    assert patches == [("patch", "/channels/discord-failed", {"archived": True})]
    async with database.AsyncSessionLocal() as db:
        assert (await db.get(ConversationBinding, failed_id)).archived_at is None


@pytest.mark.parametrize("history_available", [True, False])
async def test_archive_checks_activity_missed_by_gateway(db_url, monkeypatch, history_available):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    row_id = _binding(
        db_url,
        f"missed-activity-{history_available}",
        repo="org/missed",
        issue_number=61 if history_available else 62,
    )
    now = datetime.now(UTC)
    request = AsyncMock(
        return_value=[{"timestamp": now.isoformat()}] if history_available else None
    )
    monkeypatch.setattr(discord_notifier, "_bot_request", request)
    monkeypatch.setattr(bindings, "github_closed", AsyncMock(return_value=True))
    assert await bindings.archive_inactive_bindings() == 0
    assert all(call.args[0] == "get" for call in request.await_args_list)
    async with database.AsyncSessionLocal() as db:
        row = await db.get(ConversationBinding, row_id)
        assert row.archived_at is None
        if history_available:
            assert row.last_message_at == now


@pytest.mark.parametrize(
    "subject, payload, expected_path, closed",
    [
        ({"pr_number": 1}, {"merged": True, "state": "closed"}, "pulls/1", True),
        ({"pr_number": 2}, {"state": "open"}, "pulls/2", False),
        ({"issue_number": 3}, {"state": "closed"}, "issues/3", True),
        ({"issue_number": 4}, {"state": "open"}, "issues/4", False),
    ],
)
async def test_github_status_checked_via_api(monkeypatch, subject, payload, expected_path, closed):
    import github_app_auth

    monkeypatch.setattr(github_app_auth, "get_github_token", lambda: "github-test-token")

    def respond(request):
        assert str(request.url) == f"https://api.github.com/repos/org/repo/{expected_path}"
        assert request.headers["Authorization"] == "Bearer github-test-token"
        return httpx.Response(200, json=payload)

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(bindings.httpx, "AsyncClient", lambda **kwargs: client)
    now = datetime.now(UTC)
    row = ConversationBinding(
        repo="org/repo",
        discord_thread_id="status-thread",
        created_at=now,
        last_message_at=now,
        **subject,
    )
    assert await bindings.github_closed(row) is closed


async def test_migration_roundtrip_and_indexes(db_url):
    insert_guild(db_url, "g-binding-migration")
    insert_task(db_url, "g-binding-migration", "t-binding-migration", state="done")
    path = Path(__file__).parents[1] / "alembic/versions/20261126_000000_conversation_bindings.py"
    spec = importlib.util.spec_from_file_location("binding_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine(make_url(db_url).set(drivername="postgresql+psycopg2"))
    with engine.connect() as conn:
        transaction = conn.begin()
        try:
            with Operations.context(MigrationContext.configure(conn)):
                migration.downgrade()
                # A cached PR disambiguates the old shared 'issue' key.
                conn.execute(
                    text("""
                    UPDATE tasks SET pr_repo='org/migration', pr_number=20
                    WHERE id='t-binding-migration'
                """)
                )
                conn.execute(
                    text("""
                    INSERT INTO discord_thread_bindings
                        (subject_type, subject_key, thread_id, created_at)
                    VALUES ('task_stream', 't-binding-migration', 'migrated-task', now()),
                           ('issue', 'org/migration#20', 'migrated-pr', now()),
                           ('issue', 'org/migration#21', 'migrated-issue', now()),
                           ('foreman_daily', 'migration:2026-01-01', 'legacy-foreman', now())
                """)
                )
                migration.upgrade()
                rows = (
                    conn.execute(
                        text("""
                    SELECT task_id, pr_number, issue_number, discord_thread_id,
                        last_message_at >= now() AS fresh
                    FROM conversation_bindings WHERE discord_thread_id LIKE 'migrated-%'
                """)
                    )
                    .mappings()
                    .all()
                )
                assert {
                    (
                        r["task_id"],
                        r["pr_number"],
                        r["issue_number"],
                        r["discord_thread_id"],
                        r["fresh"],
                    )
                    for r in rows
                } == {
                    ("t-binding-migration", None, None, "migrated-task", True),
                    (None, 20, None, "migrated-pr", True),
                    (None, None, 21, "migrated-issue", True),
                }
                assert (
                    conn.scalar(
                        text("""
                    SELECT count(*) FROM discord_thread_bindings
                    WHERE thread_id='legacy-foreman'
                """)
                    )
                    == 1
                )
                indexes = {
                    tuple(i["column_names"])
                    for i in inspect(conn).get_indexes("conversation_bindings")
                }
                assert {
                    ("task_id",),
                    ("pr_number", "repo"),
                    ("issue_number", "repo"),
                    ("archived_at",),
                } <= indexes
                migration.downgrade()
                assert (
                    conn.scalar(
                        text("""
                    SELECT count(*) FROM discord_thread_bindings
                    WHERE thread_id LIKE 'migrated-%'
                """)
                    )
                    == 3
                )
                migration.upgrade()
        finally:
            transaction.rollback()
    engine.dispose()
