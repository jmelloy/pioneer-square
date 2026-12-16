"""Preserve provider usage and raw request/response audit payloads."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_000006"
down_revision = "20261202_000005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("api_request_log", sa.Column("raw_usage", sa.JSON(), nullable=True))
    for kind in ("raw_request", "raw_response"):
        op.add_column("api_request_log", sa.Column(kind, sa.JSON(), nullable=True))
        op.add_column(
            "api_request_log", sa.Column(f"{kind}_object_key", sa.String(), nullable=True)
        )
        op.add_column(
            "api_request_log", sa.Column(f"{kind}_object_bytes", sa.Integer(), nullable=True)
        )
        op.add_column("api_request_log", sa.Column(f"{kind}_sha256", sa.String(), nullable=True))


def downgrade() -> None:
    for kind in ("raw_response", "raw_request"):
        for suffix in ("_sha256", "_object_bytes", "_object_key", ""):
            op.drop_column("api_request_log", kind + suffix)
    op.drop_column("api_request_log", "raw_usage")
