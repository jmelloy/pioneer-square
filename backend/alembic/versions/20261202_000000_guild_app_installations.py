"""Allow multiple GitHub App installation bindings per guild."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_000000"
down_revision = "20261201_000002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("guilds", sa.Column("github_app_installation_ids", sa.JSON(), nullable=True))


def downgrade() -> None:
    connection = op.get_bind()
    additional = connection.execute(
        sa.text(
            "SELECT 1 FROM guilds, "
            "json_array_elements_text(github_app_installation_ids) AS binding(id) "
            "WHERE binding.id IS DISTINCT FROM github_app_installation_id LIMIT 1"
        )
    ).first()
    if additional:
        raise RuntimeError("Remove additional guild installation bindings before downgrading")
    op.drop_column("guilds", "github_app_installation_ids")
