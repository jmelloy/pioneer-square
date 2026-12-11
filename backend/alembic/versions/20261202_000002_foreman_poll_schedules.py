"""Persist guild-wide Foreman poll schedules and dispatcher leases."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_000002"
down_revision = "20261202_000001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "foreman_poll_schedules",
        sa.Column("guild_id", sa.Integer(), sa.ForeignKey("guilds.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("next_run_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("backoff_seconds", sa.Float(), nullable=False),
        sa.Column("claimed_by", sa.String(), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
    )
    op.create_index("ix_foreman_poll_due", "foreman_poll_schedules", ["next_run_time", "claimed_at"])
    op.execute(
        "INSERT INTO foreman_poll_schedules (guild_id, next_run_time, backoff_seconds, revision) "
        "SELECT id, now() + interval '300 seconds', 300, 0 FROM guilds WHERE deleted_at IS NULL"
    )


def downgrade() -> None:
    op.drop_table("foreman_poll_schedules")
