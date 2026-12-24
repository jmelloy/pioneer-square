"""Normalize guild installation bindings and cache complete repository payloads."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261223_000003"
down_revision = "20261223_000002"
branch_labels = None
depends_on = None

_BINDINGS = """
    WITH legacy AS (
        SELECT id AS guild_id, github_app_installation_id AS installation_id, 0 AS position
        FROM guilds
        UNION ALL
        SELECT g.id, binding.id, binding.position
        FROM guilds g CROSS JOIN LATERAL
            jsonb_array_elements_text(
                COALESCE(NULLIF(g.github_app_installation_ids::jsonb, 'null'::jsonb), '[]'))
            WITH ORDINALITY AS binding(id, position)
    ), unique_bindings AS (
        SELECT guild_id, installation_id, min(position) AS position
        FROM legacy WHERE installation_id IS NOT NULL AND installation_id <> ''
        GROUP BY guild_id, installation_id
    )
"""


def upgrade() -> None:
    op.alter_column("github_app_installations", "account", server_default="")
    op.alter_column("github_app_installations", "repository_selection", server_default="all")
    op.alter_column("github_app_installations", "active", server_default=sa.true())
    op.add_column(
        "github_app_installations",
        sa.Column(
            "permissions", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
    )
    op.add_column(
        "github_app_installations",
        sa.Column("repositories_synced_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "guild_github_app_installations",
        sa.Column(
            "guild_id",
            sa.Integer(),
            sa.ForeignKey("guilds.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "installation_id",
            sa.String(),
            sa.ForeignKey("github_app_installations.installation_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("position", sa.Integer(), nullable=False),
    )
    op.create_table(
        "github_installation_repositories",
        sa.Column(
            "installation_id",
            sa.String(),
            sa.ForeignKey("github_app_installations.installation_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("full_name", sa.String(), primary_key=True),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
    )
    op.execute(
        _BINDINGS
        + """
        INSERT INTO github_app_installations (installation_id, repositories)
        SELECT DISTINCT installation_id, '[]'::jsonb FROM unique_bindings
        ON CONFLICT (installation_id) DO NOTHING
        """
    )
    op.execute(
        _BINDINGS
        + """
        INSERT INTO guild_github_app_installations (guild_id, installation_id, position)
        SELECT guild_id, installation_id,
            row_number() OVER (PARTITION BY guild_id ORDER BY position) - 1
        FROM unique_bindings
        """
    )
    # GitHub owner/repository names are ASCII, so lower() is their casefold key.
    op.execute("""
        INSERT INTO github_installation_repositories (installation_id, full_name, payload)
        SELECT DISTINCT ON (installation_id, lower(repo.name))
            installation_id, lower(repo.name), jsonb_build_object('full_name', repo.name)
        FROM github_app_installations
        CROSS JOIN LATERAL jsonb_array_elements_text(repositories)
            WITH ORDINALITY AS repo(name, position)
        ORDER BY installation_id, lower(repo.name), repo.position
    """)
    op.drop_column("guilds", "github_app_installation_id")
    op.drop_column("guilds", "github_app_installation_ids")
    op.drop_column("github_app_installations", "repositories")


def downgrade() -> None:
    op.add_column("guilds", sa.Column("github_app_installation_id", sa.String(), nullable=True))
    op.add_column("guilds", sa.Column("github_app_installation_ids", sa.JSON(), nullable=True))
    op.add_column(
        "github_app_installations",
        sa.Column(
            "repositories",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.execute("""
        UPDATE guilds g SET
            github_app_installation_id = bindings.ids[1],
            github_app_installation_ids = to_json(bindings.ids)
        FROM (
            SELECT guild_id, array_agg(installation_id ORDER BY position) AS ids
            FROM guild_github_app_installations GROUP BY guild_id
        ) bindings WHERE g.id = bindings.guild_id
    """)
    op.execute("""
        UPDATE github_app_installations i SET repositories = repos.names
        FROM (
            SELECT installation_id,
                jsonb_agg(payload->>'full_name' ORDER BY full_name) AS names
            FROM github_installation_repositories GROUP BY installation_id
        ) repos WHERE i.installation_id = repos.installation_id
    """)
    op.drop_table("github_installation_repositories")
    op.drop_table("guild_github_app_installations")
    op.drop_column("github_app_installations", "repositories_synced_at")
    op.drop_column("github_app_installations", "permissions")
    for name in ("account", "repository_selection", "active", "repositories"):
        op.alter_column("github_app_installations", name, server_default=None)
