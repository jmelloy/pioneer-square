"""The timestamp repair preserves links and tolerates already-correct databases."""

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from _test_config import TEST_DATABASE_URL
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.engine.url import make_url


@pytest.mark.parametrize("has_created_at", [False, True])
def test_repair_conversation_tasks_created_at(has_created_at):
    path = (
        Path(__file__).parents[1]
        / "alembic/versions/20261125_000002_repair_conversation_tasks_created_at.py"
    )
    spec = importlib.util.spec_from_file_location("conversation_tasks_timestamp_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = sa.create_engine(make_url(TEST_DATABASE_URL).set(drivername="postgresql+psycopg2"))
    try:
        with engine.begin() as connection:
            # A temporary table shadows the real table without altering shared test data.
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE conversation_tasks (task_id TEXT PRIMARY KEY) ON COMMIT DROP"
                )
            )
            timestamp = datetime(2026, 1, 1, tzinfo=UTC)
            if has_created_at:
                connection.execute(
                    sa.text(
                        "ALTER TABLE conversation_tasks ADD COLUMN created_at "
                        "TIMESTAMPTZ NOT NULL DEFAULT now()"
                    )
                )
                connection.execute(
                    sa.text("INSERT INTO conversation_tasks VALUES ('existing', :timestamp)"),
                    {"timestamp": timestamp},
                )
            else:
                connection.execute(sa.text("INSERT INTO conversation_tasks VALUES ('existing')"))

            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                migration.upgrade()
                migration.downgrade()

            stored = connection.execute(
                sa.text("SELECT created_at FROM conversation_tasks WHERE task_id = 'existing'")
            ).scalar_one()
            assert stored.tzinfo is not None
            if has_created_at:
                assert stored == timestamp
            connection.execute(sa.text("INSERT INTO conversation_tasks (task_id) VALUES ('new')"))
            assert (
                connection.execute(
                    sa.text("SELECT created_at FROM conversation_tasks WHERE task_id = 'new'")
                ).scalar_one()
                is not None
            )
            with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
                connection.execute(
                    sa.text("INSERT INTO conversation_tasks VALUES ('null-timestamp', NULL)")
                )
    finally:
        engine.dispose()
