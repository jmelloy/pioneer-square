"""Add owner-approved DNSid worker enrollment."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_000003"
down_revision = "20261202_000002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "worker_enrollments",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("guild_id", sa.Integer(), sa.ForeignKey("guilds.id"), nullable=False),
        sa.Column("issuer", sa.String(), nullable=False),
        sa.Column("subject", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("repos", sa.String(), nullable=False),
        sa.Column("org", sa.String()),
        sa.Column("hostname", sa.String()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("approved_by", sa.String(), sa.ForeignKey("users.id")),
        sa.Column("worker_id", sa.String(), sa.ForeignKey("workers.id")),
    )
    op.create_index(
        "ix_worker_enrollment_identity",
        "worker_enrollments",
        ["guild_id", "issuer", "subject"],
        unique=True,
    )


def downgrade():
    op.drop_table("worker_enrollments")
