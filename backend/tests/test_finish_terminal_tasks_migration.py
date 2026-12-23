"""Terminal tasks left active by the old issue-close rule get finished_at."""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from _test_config import TEST_DATABASE_URL
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.engine import make_url


def test_finish_terminal_tasks():
    path = Path(__file__).parents[1] / "alembic/versions/20261223_000000_finish_terminal_tasks.py"
    spec = importlib.util.spec_from_file_location("finish_terminal_tasks", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine(make_url(TEST_DATABASE_URL).set(drivername="postgresql+psycopg2"))
    try:
        with engine.begin() as db:
            db.exec_driver_sql("""
                CREATE TEMP TABLE tasks (
                    id text PRIMARY KEY, state text, created_at timestamptz,
                    finished_at timestamptz
                ) ON COMMIT DROP
            """)
            db.exec_driver_sql("""
                INSERT INTO tasks VALUES
                ('done-plan', 'done', '2026-12-01', NULL),
                ('failed', 'failed', '2026-12-02', NULL),
                ('already', 'done', '2026-12-03', '2026-12-04'),
                ('working', 'working', '2026-12-05', NULL),
                ('review', 'awaiting-review', '2026-12-06', NULL)
            """)
            with Operations.context(MigrationContext.configure(db)):
                migration.upgrade()
                migration.downgrade()
            stored = dict(db.exec_driver_sql("SELECT id, finished_at::date::text FROM tasks").all())
            assert stored == {
                "done-plan": "2026-12-01",
                "failed": "2026-12-02",
                "already": "2026-12-04",
                "working": None,
                "review": None,
            }
    finally:
        engine.dispose()
