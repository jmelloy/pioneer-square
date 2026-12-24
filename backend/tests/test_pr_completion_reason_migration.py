"""Backfill missing PR outcomes without changing completion time."""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from _test_config import TEST_DATABASE_URL
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.engine import make_url


def test_backfill_pr_completion_reasons():
    path = (
        Path(__file__).parents[1]
        / "alembic/versions/20261222_000002_backfill_pr_completion_reason.py"
    )
    spec = importlib.util.spec_from_file_location("backfill_pr_completion_reason", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine(make_url(TEST_DATABASE_URL).set(drivername="postgresql+psycopg2"))
    try:
        with engine.begin() as db:
            db.exec_driver_sql("""
                CREATE TEMP TABLE tasks (
                    id text PRIMARY KEY, state text, finished_at timestamptz,
                    pr_repo text, pr_number integer, pr_url text, completion_reason text
                ) ON COMMIT DROP
            """)
            db.exec_driver_sql("""
                CREATE TEMP TABLE github_pull_requests (
                    repo text, number integer, state text, merged boolean,
                    PRIMARY KEY (repo, number)
                ) ON COMMIT DROP
            """)
            db.exec_driver_sql("""
                INSERT INTO github_pull_requests VALUES
                ('o/app', 11, 'merged', true), ('o/app', 12, 'closed', false),
                ('o/app', 13, 'open', false), ('other/app', 11, 'open', false)
            """)
            db.exec_driver_sql("""
                INSERT INTO tasks VALUES
                ('legacy', 'done', now(), NULL, NULL, 'https://github.com/o/app/pull/11?x=1', NULL),
                ('partial', 'done', NULL, 'o/app', NULL, 'https://github.com/o/app/pull/11', NULL),
                ('closed', 'failed', now(), 'o/app', 12, NULL, NULL),
                ('open', 'done', now(), 'o/app', 13, NULL, NULL),
                ('missing', 'done', now(), 'o/app', 14, NULL, NULL),
                ('wrong-repo', 'done', now(), 'other/app', 11, NULL, NULL),
                ('working', 'working', NULL, 'o/app', 11, NULL, NULL),
                ('existing', 'done', now(), 'o/app', 12, NULL, 'pr_merged'),
                ('merged-error', 'error', now(), 'o/app', 11, NULL, NULL),
                ('known-merged-error', 'error', now(), NULL, NULL, NULL, 'pr_merged'),
                ('closed-error', 'error', now(), 'o/app', 12, NULL, NULL),
                ('not-github', 'done', now(), NULL, NULL, 'https://example.org/o/app/pull/11', NULL)
            """)
            snapshot = "SELECT id, finished_at FROM tasks ORDER BY id"
            before = db.exec_driver_sql(snapshot).all()
            with Operations.context(MigrationContext.configure(db)):
                migration.upgrade()
                migration.upgrade()
                migration.downgrade()

            assert db.exec_driver_sql(snapshot).all() == before
            stored = {
                task_id: (state, reason)
                for task_id, state, reason in db.exec_driver_sql(
                    "SELECT id, state, completion_reason FROM tasks"
                )
            }
            assert stored == {
                "legacy": ("done", "pr_merged"),
                "partial": ("done", "pr_merged"),
                "closed": ("failed", "pr_closed_unmerged"),
                "open": ("done", None),
                "missing": ("done", None),
                "wrong-repo": ("done", None),
                "working": ("working", None),
                "existing": ("done", "pr_merged"),
                "merged-error": ("done", "pr_merged"),
                "known-merged-error": ("done", "pr_merged"),
                "closed-error": ("error", "pr_closed_unmerged"),
                "not-github": ("done", None),
            }
    finally:
        engine.dispose()
