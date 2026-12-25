"""Index bounded chronological task-log timeline reads."""

from alembic import op

revision = "20261225_000000"
down_revision = "20261224_000003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Build the replacement before dropping the redundant task-only index.
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_task_logs_task_id_timestamp_id",
            "task_logs",
            ["task_id", "timestamp", "id"],
            postgresql_concurrently=True,
        )
        op.drop_index("ix_task_logs_task_id", postgresql_concurrently=True)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_task_logs_task_id", "task_logs", ["task_id"], postgresql_concurrently=True
        )
        op.drop_index("ix_task_logs_task_id_timestamp_id", postgresql_concurrently=True)
