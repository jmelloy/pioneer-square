"""Stamp finished_at on terminal tasks the old issue-close rule left active.

Before b124b5e2, done sub-tasks of a still-open issue kept finished_at NULL
until the issue closed. Finalize no longer waits, so those rows would stay in
the active lists forever.
"""

from alembic import op

revision = "20261223_000000"
down_revision = "20261222_000002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # created_at, not now(): the real finish time is unknown, and now() would push
    # these old tasks to the top of recently-finished lists and 7-day sweeps.
    op.execute("""
        UPDATE tasks SET finished_at = created_at
        WHERE finished_at IS NULL AND state IN ('done', 'failed', 'cancelled', 'error')
    """)


def downgrade() -> None:
    # Backfilled rows cannot be told apart from ones finalized normally.
    pass
