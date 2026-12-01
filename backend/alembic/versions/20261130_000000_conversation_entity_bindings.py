"""Extend conversation_tasks to bind tasks, PRs, and issues.

Revision ID: 20261130_000000
Revises: 20261125_000000
"""

import sqlalchemy as sa
from alembic import op

revision = "20261130_000000"
down_revision = "20261125_000000"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("conversation_tasks")}
    if "id" not in columns:
        op.add_column(
            "conversation_tasks", sa.Column("id", sa.Integer(), sa.Identity(), nullable=False)
        )
    primary_key = inspector.get_pk_constraint("conversation_tasks")
    if primary_key["constrained_columns"] != ["id"]:
        if primary_key["name"]:
            op.drop_constraint(primary_key["name"], "conversation_tasks", type_="primary")
        op.create_primary_key("pk_conversation_tasks", "conversation_tasks", ["id"])
    op.alter_column("conversation_tasks", "task_id", nullable=True)
    for name in ("pr_number", "issue_number"):
        op.add_column("conversation_tasks", sa.Column(name, sa.Integer(), nullable=True))
    op.add_column("conversation_tasks", sa.Column("repo", sa.Text(), nullable=True))
    op.add_column(
        "conversation_tasks",
        sa.Column(
            "last_message_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.add_column("conversation_tasks", sa.Column("archived_at", sa.DateTime(timezone=True)))
    op.execute(
        "UPDATE conversation_tasks ct SET last_message_at = "
        "GREATEST(ct.created_at, c.updated_at) FROM conversations c WHERE c.id = ct.conversation_id"
    )
    op.create_check_constraint(
        "ck_conversation_tasks_one_entity",
        "conversation_tasks",
        "(task_id IS NOT NULL)::int + (pr_number IS NOT NULL)::int + (issue_number IS NOT NULL)::int = 1",
    )
    op.create_check_constraint(
        "ck_conversation_tasks_repo",
        "conversation_tasks",
        "(pr_number IS NULL AND issue_number IS NULL) OR (repo IS NOT NULL AND btrim(repo) <> '')",
    )
    for entity, columns in (
        ("task", ["conversation_id", "task_id"]),
        ("pr", ["conversation_id", "pr_number", "repo"]),
        ("issue", ["conversation_id", "issue_number", "repo"]),
    ):
        op.create_unique_constraint(
            f"uq_conversation_tasks_{entity}", "conversation_tasks", columns
        )
    for name, columns in (
        ("pr_repo", ["pr_number", "repo"]),
        ("issue_repo", ["issue_number", "repo"]),
        ("archived_at", ["archived_at"]),
    ):
        op.create_index(f"ix_conversation_tasks_{name}", "conversation_tasks", columns)
    # Messages arrive through HTTP, WebSocket, Discord, and the foreman.
    op.execute("""
        CREATE FUNCTION touch_conversation_tasks_on_message() RETURNS trigger AS $$
        BEGIN
            UPDATE conversation_tasks
            SET last_message_at = GREATEST(last_message_at, NEW.created_at), archived_at = NULL
            WHERE conversation_id = NEW.conversation_id;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE TRIGGER conversation_tasks_message_activity AFTER INSERT ON messages
        FOR EACH ROW WHEN (NEW.conversation_id IS NOT NULL)
        EXECUTE FUNCTION touch_conversation_tasks_on_message();
    """)


def downgrade():
    # Refuse a lossy downgrade rather than silently deleting PR/issue bindings.
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM conversation_tasks WHERE task_id IS NULL) "
        "THEN RAISE EXCEPTION 'Remove PR/issue bindings before downgrade'; END IF; END $$"
    )
    op.execute("DROP TRIGGER conversation_tasks_message_activity ON messages")
    op.execute("DROP FUNCTION touch_conversation_tasks_on_message()")
    for name in ("pr_repo", "issue_repo", "archived_at"):
        op.drop_index(f"ix_conversation_tasks_{name}", table_name="conversation_tasks")
    for name in ("one_entity", "repo"):
        op.drop_constraint(f"ck_conversation_tasks_{name}", "conversation_tasks", type_="check")
    for name in ("task", "pr", "issue"):
        op.drop_constraint(f"uq_conversation_tasks_{name}", "conversation_tasks", type_="unique")
    op.drop_constraint("pk_conversation_tasks", "conversation_tasks", type_="primary")
    op.alter_column("conversation_tasks", "task_id", nullable=False)
    op.create_primary_key(
        "pk_conversation_tasks", "conversation_tasks", ["conversation_id", "task_id"]
    )
    for name in ("id", "pr_number", "issue_number", "repo", "last_message_at", "archived_at"):
        op.drop_column("conversation_tasks", name)
