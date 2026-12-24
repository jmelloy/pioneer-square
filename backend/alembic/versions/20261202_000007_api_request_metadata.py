"""Record provider timings, outcomes, and Foreman invocation correlation."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_000007"
down_revision = "20261202_000006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name in (
        "foreman_run_id",
        "provider",
        "api_method",
        "region",
        "outcome",
        "error_code",
        "elapsed_ms_source",
    ):
        op.add_column("api_request_log", sa.Column(name, sa.String(), nullable=True))
    for name in ("provider_latency_ms", "elapsed_ms"):
        op.add_column("api_request_log", sa.Column(name, sa.Float(), nullable=True))
    op.add_column("api_request_log", sa.Column("http_status", sa.Integer(), nullable=True))
    op.create_index("ix_api_request_log_foreman_run_id", "api_request_log", ["foreman_run_id"])


def downgrade() -> None:
    op.drop_index("ix_api_request_log_foreman_run_id", table_name="api_request_log")
    for name in (
        "http_status",
        "elapsed_ms_source",
        "elapsed_ms",
        "provider_latency_ms",
        "error_code",
        "outcome",
        "region",
        "api_method",
        "provider",
        "foreman_run_id",
    ):
        op.drop_column("api_request_log", name)
