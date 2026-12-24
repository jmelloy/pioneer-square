"""Index insertion-ordered task, worker, and agent log pages."""

from alembic import op

revision = "20261202_000003"
down_revision = "20261202_000002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Avoid blocking log writes while indexing retained histories.
    with op.get_context().autocommit_block():
        for owner in ("task_id", "worker_id", "agent_id"):
            op.create_index(
                f"ix_task_logs_{owner}_id",
                "task_logs",
                [owner, "id"],
                postgresql_concurrently=True,
            )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for owner in ("task_id", "worker_id", "agent_id"):
            op.drop_index(f"ix_task_logs_{owner}_id", postgresql_concurrently=True)
