"""Durable complete GraphQL observations and lifecycle-delivery dedup."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261201_000001"
down_revision = "20261201_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("github_app_lifecycle_deliveries",
                    sa.Column("delivery_id", sa.String(), primary_key=True))
    op.create_table(
        "github_reconciliations",
        sa.Column("installation_id", sa.String(), primary_key=True),
        sa.Column("repo", sa.String(), primary_key=True),
        sa.Column("kind", sa.String(), primary_key=True),
        sa.Column("number", sa.Integer(), primary_key=True),
        sa.Column("snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("github_reconciliations")
    op.drop_table("github_app_lifecycle_deliveries")
