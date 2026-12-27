"""Add conversations.kind so each guild can hold one shared Guild conversation.

The Guild conversation receives Foreman activity that belongs to no single user
(worker connect/disconnect, periodic checks) instead of fanning it out.
"""

import sqlalchemy as sa
from alembic import op

revision = "20261228_000000"
down_revision = "20261227_000001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column("kind", sa.String(), nullable=False, server_default="user"),
    )
    op.create_index(
        "uq_conversations_guild_kind_guild",
        "conversations",
        ["guild_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'guild'"),
    )


def downgrade() -> None:
    op.drop_index("uq_conversations_guild_kind_guild", table_name="conversations")
    op.drop_column("conversations", "kind")
