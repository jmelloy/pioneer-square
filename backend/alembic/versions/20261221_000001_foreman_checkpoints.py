"""Store opt-in conversation compaction checkpoints without changing source turns.

Revision ID: 20261221_000001
Revises: 20261221_000000
"""

import sqlalchemy as sa
from alembic import op

revision = "20261221_000001"
down_revision = "20261221_000000"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "foreman_checkpoints",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("guild_id", sa.Integer(), sa.ForeignKey("guilds.id"), nullable=False),
        sa.Column(
            "conversation_id", sa.Integer(), sa.ForeignKey("conversations.id"), nullable=False
        ),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("predecessor_id", sa.Integer(), sa.ForeignKey("foreman_checkpoints.id")),
        sa.Column("renderer_version", sa.Integer(), nullable=False),
        sa.Column("source_start_id", sa.Integer(), nullable=False),
        sa.Column("source_end_id", sa.Integer(), nullable=False),
        sa.Column("source_count", sa.Integer(), nullable=False),
        sa.Column("source_digest", sa.String(), nullable=False),
        sa.Column("summary_json", sa.String(), nullable=False),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("prompt_version", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "conversation_id", "generation", name="uq_foreman_checkpoint_generation"
        ),
    )


def downgrade():
    op.drop_table("foreman_checkpoints")
