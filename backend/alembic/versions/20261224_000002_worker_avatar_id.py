"""Persist curated worker avatar selections independently of generated names."""

import sqlalchemy as sa
from alembic import op

revision = "20261224_000002"
down_revision = "20261224_000001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workers", sa.Column("avatar_id", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("workers", "avatar_id")
