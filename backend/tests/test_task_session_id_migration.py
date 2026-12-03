"""Renaming the session column preserves existing IDs and NULLs in both directions."""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_task_session_id_migration_round_trip():
    path = Path(__file__).parents[1] / "alembic/versions/20261202_000001_generic_task_session_id.py"
    spec = importlib.util.spec_from_file_location("task_session_id_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE tasks (id TEXT, claude_session_id TEXT)"))
        connection.execute(
            sa.text("INSERT INTO tasks VALUES ('existing', 'claude-session'), ('empty', NULL)")
        )
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            assert connection.execute(
                sa.text("SELECT id, session_id FROM tasks ORDER BY id")
            ).all() == [("empty", None), ("existing", "claude-session")]
            connection.execute(sa.text("INSERT INTO tasks VALUES ('pi', 'pi-session')"))
            migration.downgrade()
            assert connection.execute(
                sa.text("SELECT id, claude_session_id FROM tasks ORDER BY id")
            ).all() == [("empty", None), ("existing", "claude-session"), ("pi", "pi-session")]
