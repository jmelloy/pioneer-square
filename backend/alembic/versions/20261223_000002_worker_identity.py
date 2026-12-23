"""Store each worker's one-time avatar description."""

import sqlalchemy as sa
from alembic import op

revision = "20261223_000002"
down_revision = "20261223_000001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workers", sa.Column("avatar_description", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("workers", "avatar_description")
