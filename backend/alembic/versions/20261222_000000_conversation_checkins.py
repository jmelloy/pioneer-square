"""Store one pending Foreman check-in per conversation."""

import sqlalchemy as sa
from alembic import op

revision = "20261222_000000"
down_revision = "20261221_000002"
branch_labels = None
depends_on = None


def _replace_activity_trigger(extra_condition: str) -> None:
    op.execute("DROP TRIGGER conversation_tasks_message_activity ON messages")
    op.execute(f"""
        CREATE TRIGGER conversation_tasks_message_activity AFTER INSERT ON messages
        FOR EACH ROW WHEN (
            NEW.conversation_id IS NOT NULL
            AND NEW.message_type = 'chat'
            AND NEW.from_agent IN ('user', 'foreman')
            AND NEW.role IS NULL
            {extra_condition}
        )
        EXECUTE FUNCTION touch_conversation_tasks_on_message();
    """)


def upgrade() -> None:
    op.add_column("conversations", sa.Column("next_check_at", sa.DateTime(timezone=True)))
    op.create_index(
        "ix_conversations_next_check_at",
        "conversations",
        ["next_check_at", "id"],
        postgresql_where=sa.text("next_check_at IS NOT NULL"),
    )
    _replace_activity_trigger("AND NEW.source IS DISTINCT FROM 'foreman-automated'")


def downgrade() -> None:
    _replace_activity_trigger("")
    op.drop_index("ix_conversations_next_check_at", table_name="conversations")
    op.drop_column("conversations", "next_check_at")
