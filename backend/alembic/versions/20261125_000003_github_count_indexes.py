"""Index cached GitHub issues and pull requests for repository state counts."""

from alembic import op

revision = "20261125_000003"
down_revision = "20261125_000002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_github_issues_repo_state", "github_issues", ["repo", "state"])
    op.create_index("ix_github_pull_requests_repo_state", "github_pull_requests", ["repo", "state"])


def downgrade() -> None:
    op.drop_index("ix_github_pull_requests_repo_state", table_name="github_pull_requests")
    op.drop_index("ix_github_issues_repo_state", table_name="github_issues")
