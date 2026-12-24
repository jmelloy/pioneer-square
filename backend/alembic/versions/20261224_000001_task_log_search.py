"""Index conversation keyword search over task-log-backed worker activity."""

import sqlalchemy as sa
from alembic import op

revision = "20261224_000001"
down_revision = "20261224_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_task_logs_task_line_fts",
            "task_logs",
            [sa.text("to_tsvector('english'::regconfig, line)")],
            postgresql_using="gin",
            postgresql_where=sa.text("task_id IS NOT NULL"),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_task_logs_task_line_fts", table_name="task_logs", postgresql_concurrently=True
        )
