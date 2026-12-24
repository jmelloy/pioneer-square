"""Let each registered device choose question and result alerts.

Revision ID: 20261224_000000
Revises: 20261223_000003
"""

import sqlalchemy as sa
from alembic import op

revision = "20261224_000000"
down_revision = "20261223_000003"
branch_labels = None
depends_on = None


def upgrade():
    for name in ("notify_questions", "notify_results"):
        op.add_column(
            "push_tokens",
            sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.true()),
        )


def downgrade():
    op.drop_column("push_tokens", "notify_results")
    op.drop_column("push_tokens", "notify_questions")
