"""Attribute API request logs to conversations."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_000004"
down_revision = "20261202_000003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("api_request_log", sa.Column("conversation_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_api_request_log_conversation_id",
        "api_request_log",
        "conversations",
        ["conversation_id"],
        ["id"],
    )


def downgrade() -> None:
    op.drop_constraint("fk_api_request_log_conversation_id", "api_request_log", type_="foreignkey")
    op.drop_column("api_request_log", "conversation_id")
