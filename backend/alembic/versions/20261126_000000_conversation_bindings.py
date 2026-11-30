"""Typed task/PR/issue Discord bindings with inactivity-based archival.

Unknown message history starts its inactivity clock at migration time, never at
thread creation: an old thread may still have recent messages.
"""

from alembic import op
import sqlalchemy as sa

revision = "20261126_000000"
down_revision = "20261125_000000"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "conversation_bindings",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("task_id", sa.Text(), sa.ForeignKey("tasks.id"), nullable=True),
        sa.Column("pr_number", sa.Integer(), nullable=True),
        sa.Column("issue_number", sa.Integer(), nullable=True),
        sa.Column("repo", sa.Text(), nullable=True),
        sa.Column("discord_thread_id", sa.Text(), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_message_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(CASE WHEN task_id IS NOT NULL THEN 1 ELSE 0 END + "
            "CASE WHEN pr_number IS NOT NULL THEN 1 ELSE 0 END + "
            "CASE WHEN issue_number IS NOT NULL THEN 1 ELSE 0 END) = 1",
            name="ck_conversation_bindings_subject",
        ),
        sa.CheckConstraint(
            "(pr_number IS NULL AND issue_number IS NULL) OR "
            "(repo IS NOT NULL AND length(trim(repo)) > 0)",
            name="ck_conversation_bindings_repo",
        ),
    )
    for name, columns, unique in (
        ("uq_conversation_bindings_task", ["task_id"], True),
        ("uq_conversation_bindings_pr_repo", ["pr_number", "repo"], True),
        ("uq_conversation_bindings_issue_repo", ["issue_number", "repo"], True),
        ("ix_conversation_bindings_archived_at", ["archived_at"], False),
    ):
        op.create_index(name, "conversation_bindings", columns, unique=unique)
    op.execute("""
        INSERT INTO conversation_bindings
            (id, task_id, discord_thread_id, created_at, last_message_at)
        SELECT gen_random_uuid(), subject_key, thread_id, created_at, now()
        FROM discord_thread_bindings WHERE subject_type = 'task_stream'
    """)
    # The old 'issue' subject represented both issues and standalone PRs.
    op.execute("""
        WITH subjects AS (
            SELECT b.*, split_part(subject_key, '#', 1) AS repo,
                split_part(subject_key, '#', 2)::integer AS number
            FROM discord_thread_bindings b WHERE subject_type = 'issue'
        ), classified AS (
            SELECT s.*, (
                EXISTS (SELECT 1 FROM github_pull_requests p
                    WHERE p.repo = s.repo AND p.number = s.number)
                OR EXISTS (SELECT 1 FROM tasks t
                    WHERE t.pr_repo = s.repo AND t.pr_number = s.number)
            ) AS is_pr FROM subjects s
        )
        INSERT INTO conversation_bindings
            (id, pr_number, issue_number, repo, discord_thread_id, created_at, last_message_at)
        SELECT gen_random_uuid(), CASE WHEN is_pr THEN number END,
            CASE WHEN NOT is_pr THEN number END, repo, thread_id, created_at, now()
        FROM classified
    """)
    op.execute("""
        DELETE FROM discord_thread_bindings WHERE subject_type IN ('task_stream', 'issue')
    """)


def downgrade():
    op.execute("""
        INSERT INTO discord_thread_bindings (subject_type, subject_key, thread_id, created_at)
        SELECT CASE WHEN task_id IS NOT NULL THEN 'task_stream' ELSE 'issue' END,
            CASE WHEN task_id IS NOT NULL THEN task_id
                ELSE repo || '#' || COALESCE(pr_number, issue_number)::text END,
            discord_thread_id, created_at
        FROM conversation_bindings
        ON CONFLICT DO NOTHING
    """)
    op.drop_table("conversation_bindings")
