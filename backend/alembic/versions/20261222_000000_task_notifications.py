"""Store per-task result notifications without backfilling past results.

Revision ID: 20261222_000000
Revises: 20261221_000002
"""

import sqlalchemy as sa
from alembic import op

revision = "20261222_000000"
down_revision = "20261221_000002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "task_notifications",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "task_id",
            sa.String(),
            sa.ForeignKey("tasks.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True)),
    )


def downgrade():
    op.drop_table("task_notifications")
