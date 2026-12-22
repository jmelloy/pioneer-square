"""Do not reset conversation binding archive timers for background messages.

Revision ID: 20261221_000000
Revises: 20261202_000008
"""

from alembic import op

revision = "20261221_000000"
down_revision = "20261202_000008"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("DROP TRIGGER conversation_tasks_message_activity ON messages")
    op.execute("""
        CREATE TRIGGER conversation_tasks_message_activity AFTER INSERT ON messages
        FOR EACH ROW WHEN (
            NEW.conversation_id IS NOT NULL
            AND NEW.message_type = 'chat'
            AND NEW.from_agent IN ('user', 'foreman')
            AND NEW.role IS NULL
        )
        EXECUTE FUNCTION touch_conversation_tasks_on_message();
    """)


def downgrade():
    op.execute("DROP TRIGGER conversation_tasks_message_activity ON messages")
    op.execute("""
        CREATE TRIGGER conversation_tasks_message_activity AFTER INSERT ON messages
        FOR EACH ROW WHEN (NEW.conversation_id IS NOT NULL)
        EXECUTE FUNCTION touch_conversation_tasks_on_message();
    """)
