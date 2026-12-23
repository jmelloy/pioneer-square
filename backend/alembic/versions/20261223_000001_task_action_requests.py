"""Deduplicate user-initiated task actions and interactive launches."""

import sqlalchemy as sa
from alembic import op

revision = "20261223_000001"
down_revision = "20261223_000000"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "task_action_requests",
        sa.Column("user_id", sa.String(), primary_key=True),
        sa.Column("request_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "task_id",
            sa.Text(),
            # Interactive launches reserve their request before inserting the task.
            sa.ForeignKey("tasks.id", ondelete="CASCADE", deferrable=True, initially="DEFERRED"),
            nullable=False,
        ),
        sa.Column("payload_hash", sa.String(), nullable=False),
        sa.Column("pending", sa.Boolean(), nullable=False),
    )


def downgrade():
    op.drop_table("task_action_requests")
