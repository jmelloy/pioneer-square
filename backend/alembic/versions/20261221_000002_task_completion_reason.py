"""Separate PR closure outcomes from task state (#1720).

Revision ID: 20261221_000002
Revises: 20261221_000001
"""

import sqlalchemy as sa
from alembic import op

revision = "20261221_000002"
down_revision = "20261221_000001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("tasks", sa.Column("completion_reason", sa.String(), nullable=True))


def downgrade():
    op.drop_column("tasks", "completion_reason")
