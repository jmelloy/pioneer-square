"""Persist repository reconciliation checkpoints across backend restarts."""

import sqlalchemy as sa
from alembic import op

revision = "20261130_000002"
down_revision = "20261130_000001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "github_repository_syncs",
        sa.Column("repo", sa.String(), primary_key=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("github_repository_syncs")
