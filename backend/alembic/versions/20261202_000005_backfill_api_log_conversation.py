"""Backfill API request conversations from unambiguous linked turns."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_000005"
down_revision = "20261202_000004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE api_request_log AS request
            SET conversation_id = turns.conversation_id
            FROM (
                SELECT request_id, min(conversation_id) AS conversation_id,
                       min(guild_id) AS guild_id
                FROM foreman_turns
                WHERE request_id IS NOT NULL AND conversation_id IS NOT NULL
                GROUP BY request_id
                HAVING count(DISTINCT conversation_id) = 1
                   AND count(DISTINCT guild_id) = 1
            ) AS turns
            JOIN conversations AS conversation
              ON conversation.id = turns.conversation_id
             AND conversation.guild_id = turns.guild_id
            WHERE request.id = turns.request_id
              AND request.guild_id = turns.guild_id
              AND request.conversation_id IS NULL
            """
        )
    )


def downgrade() -> None:
    # Backfilled IDs cannot be distinguished from IDs recorded when requests were made.
    pass
