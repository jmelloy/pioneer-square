"""Persist installation-wide API backoff across replicas/restarts."""

import sqlalchemy as sa
from alembic import op

revision = "20261201_000002"
down_revision = "20261201_000001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "github_app_poll_states",
        sa.Column("installation_id", sa.String(), primary_key=True),
        sa.Column("retry_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("github_app_poll_states")
