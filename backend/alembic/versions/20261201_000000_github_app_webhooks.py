"""App inventory and per-guild webhook delivery deduplication."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261201_000000"
down_revision = "20261130_000002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for constraint in sa.inspect(op.get_bind()).get_unique_constraints("github_events"):
        if constraint["column_names"] == ["delivery_id"]:
            op.drop_constraint(constraint["name"], "github_events", type_="unique")
    op.create_index("uq_github_events_guild_delivery", "github_events", ["guild_id", "delivery_id"], unique=True)
    op.create_table(
        "github_app_installations",
        sa.Column("installation_id", sa.String(), primary_key=True),
        sa.Column("account", sa.String(), nullable=False),
        sa.Column("repository_selection", sa.String(), nullable=False),
        sa.Column("repositories", postgresql.JSONB(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("github_app_installations")
    # A delivery can now exist in several guilds. Refuse a destructive downgrade
    # rather than deleting those guilds' history to restore global uniqueness.
    op.create_unique_constraint("github_events_delivery_id_key", "github_events", ["delivery_id"])
    op.drop_index("uq_github_events_guild_delivery", "github_events")
