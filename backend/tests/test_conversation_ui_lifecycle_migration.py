"""Migration 20260904_020000: backfill Conversation UI/lifecycle fields from
Thread (issue #1274).

Covers the PR #1286 review finding: the backfill must prefer a conversation's
*active* thread over merely its most-recently-updated one, matching
the former Foreman thread service's own definition of "the"
thread for a conversation. Runs the real migration up/down against the test
database (rather than reimplementing its SQL) so the assertions cover the
migration itself.
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, timedelta

sys.path.insert(0, os.path.dirname(__file__))
from alembic.config import Config as AlembicConfig
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from helpers import _sync_session, insert_conversation, insert_guild
from models import Conversation, Thread
from sqlalchemy import inspect

_REVISION = "20260904_020000_add_ui_lifecycle_fields_to_conversations"


def _alembic_config(db_url: str) -> AlembicConfig:
    alembic_ini = os.path.join(os.path.dirname(__file__), "..", "alembic.ini")
    cfg = AlembicConfig(alembic_ini)
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _rerun_migration(db_url: str, conversation_id: int) -> dict:
    """Observe the backfill without persisting changes to the current schema."""
    cfg = _alembic_config(db_url)
    migration = ScriptDirectory.from_config(cfg).get_revision(_REVISION).module
    # Later migrations can be forward-only; exercise this revision in isolation.
    with _sync_session(db_url) as session:
        indexes = {
            index["name"] for index in inspect(session.connection()).get_indexes("conversations")
        }
        with Operations.context(MigrationContext.configure(session.connection())):
            migration.downgrade()
            migration.upgrade()
        result = session.get(Conversation, conversation_id).model_dump()
        # Dropping old columns also drops indexes added by later revisions.
        session.rollback()
        assert indexes == {
            index["name"] for index in inspect(session.connection()).get_indexes("conversations")
        }
        return result


def test_backfill_prefers_active_thread_over_more_recently_touched_one(client):
    _, db_url = client
    insert_guild(db_url, "g-mig-1274a")
    conversation_id = insert_conversation(db_url, "g-mig-1274a")

    now = datetime.now(UTC)
    with _sync_session(db_url) as session:
        # The conversation's real active thread -- but it hasn't been
        # touched in two days.
        session.add(
            Thread(
                id="thread-1274-active",
                conversation_id=conversation_id,
                discord_thread_id="discord-active",
                name="active session",
                status="active",
                created_at=now - timedelta(days=2),
                updated_at=now - timedelta(days=2),
            )
        )
        # A closed thread that was touched an hour ago -- more recent than
        # the active thread, but not the one the app considers current.
        session.add(
            Thread(
                id="thread-1274-closed",
                conversation_id=conversation_id,
                discord_thread_id="discord-closed",
                name="closed session",
                status="closed",
                created_at=now - timedelta(days=3),
                updated_at=now - timedelta(hours=1),
            )
        )
        session.commit()

    conversation = _rerun_migration(db_url, conversation_id)

    assert conversation["status"] == "active"
    assert conversation["name"] == "active session"
    assert conversation["discord_thread_id"] == "discord-active"


def test_backfill_falls_back_to_most_recently_updated_when_none_active(client):
    _, db_url = client
    insert_guild(db_url, "g-mig-1274b")
    conversation_id = insert_conversation(db_url, "g-mig-1274b")

    now = datetime.now(UTC)
    with _sync_session(db_url) as session:
        session.add(
            Thread(
                id="thread-1274-archived-old",
                conversation_id=conversation_id,
                discord_thread_id="discord-archived-old",
                name="older archived session",
                status="archived",
                created_at=now - timedelta(days=3),
                updated_at=now - timedelta(days=3),
            )
        )
        session.add(
            Thread(
                id="thread-1274-closed-new",
                conversation_id=conversation_id,
                discord_thread_id="discord-closed-new",
                name="newer closed session",
                status="closed",
                created_at=now - timedelta(days=2),
                updated_at=now - timedelta(hours=1),
            )
        )
        session.commit()

    conversation = _rerun_migration(db_url, conversation_id)

    assert conversation["status"] == "closed"
    assert conversation["name"] == "newer closed session"
    assert conversation["discord_thread_id"] == "discord-closed-new"
