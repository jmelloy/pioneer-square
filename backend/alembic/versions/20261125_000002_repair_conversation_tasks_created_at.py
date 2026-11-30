"""Repair databases missing the original conversation_tasks timestamp column."""

import sqlalchemy as sa
from alembic import op

revision = "20261125_000002"
down_revision = "20261125_000001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "conversation_tasks",
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        if_not_exists=True,
    )


def downgrade() -> None:
    # The original join-table migration owns this column; keep its schema intact.
    pass
