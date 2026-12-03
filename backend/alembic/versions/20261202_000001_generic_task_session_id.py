"""Rename the coding agent session column without changing stored IDs."""

from alembic import op

revision = "20261202_000001"
down_revision = "20261202_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("tasks", "claude_session_id", new_column_name="session_id")


def downgrade() -> None:
    op.alter_column("tasks", "session_id", new_column_name="claude_session_id")
