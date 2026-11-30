"""Store the GitHub webhook sender's avatar URL."""

import sqlalchemy as sa
from alembic import op

revision = "20261125_000001"
down_revision = "20261125_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("github_events", sa.Column("sender_avatar_url", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("github_events", "sender_avatar_url")
