"""Add artifacts.type (image | html | text | pdf)."""

import sqlalchemy as sa
from alembic import op

revision = "20261118_000003"
down_revision = "20261118_000002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("artifacts")}
    if "type" not in columns:
        op.add_column("artifacts", sa.Column("type", sa.Text(), nullable=False, server_default="image"))


def downgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("artifacts")}
    if "type" in columns:
        op.drop_column("artifacts", "type")
