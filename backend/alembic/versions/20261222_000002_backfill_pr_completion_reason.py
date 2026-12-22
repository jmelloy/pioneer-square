"""Backfill terminal task PR outcomes and resolve errors with a merged PR."""

from alembic import op

revision = "20261222_000002"
down_revision = "20261222_000001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(r"""
        WITH task_prs AS (
            SELECT t.id,
                   CASE WHEN t.pr_repo IS NOT NULL AND t.pr_number IS NOT NULL
                        THEN t.pr_repo ELSE url.parts[1] END AS repo,
                   CASE WHEN t.pr_repo IS NOT NULL AND t.pr_number IS NOT NULL
                        THEN t.pr_number ELSE url.parts[2]::bigint END AS number
            FROM tasks t
            LEFT JOIN LATERAL regexp_match(
                t.pr_url,
                '^https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([0-9]{1,10})($|[/?#])'
            ) AS url(parts) ON t.pr_repo IS NULL OR t.pr_number IS NULL
            WHERE t.completion_reason IS NULL
              AND t.state IN ('done', 'failed', 'cancelled', 'error')
        )
        UPDATE tasks t
        SET completion_reason = CASE WHEN pr.merged OR pr.state = 'merged'
                                     THEN 'pr_merged' ELSE 'pr_closed_unmerged' END
        FROM task_prs link
        JOIN github_pull_requests pr ON pr.repo = link.repo AND pr.number = link.number
        WHERE t.id = link.id AND t.completion_reason IS NULL
          AND t.state IN ('done', 'failed', 'cancelled', 'error')
          AND (pr.merged OR pr.state IN ('merged', 'closed'))
    """)
    op.execute("UPDATE tasks SET state = 'done' WHERE state = 'error' AND completion_reason = 'pr_merged'")


def downgrade() -> None:
    # Values inferred from the cache cannot be distinguished from later webhook writes.
    pass
