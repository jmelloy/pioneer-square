"""Upgrade/downgrade legacy installation data in a transaction-local test schema."""

import importlib.util
from pathlib import Path
from uuid import uuid4

from _test_config import TEST_DATABASE_URL
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


def test_installation_bindings_cache_migration_round_trip():
    path = (
        Path(__file__).parents[1]
        / "alembic/versions/20261223_000003_installation_bindings_cache.py"
    )
    spec = importlib.util.spec_from_file_location("installation_cache_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine(make_url(TEST_DATABASE_URL).set(drivername="postgresql+psycopg2"))
    try:
        with engine.connect() as connection, connection.begin() as transaction:
            schema = "installation_migration_" + uuid4().hex
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            connection.execute(
                text("""
                CREATE TABLE guilds (
                    id integer PRIMARY KEY,
                    github_app_installation_id varchar,
                    github_app_installation_ids json
                )
            """)
            )
            connection.execute(
                text("""
                CREATE TABLE github_app_installations (
                    installation_id varchar PRIMARY KEY,
                    account varchar NOT NULL,
                    repository_selection varchar NOT NULL,
                    repositories jsonb NOT NULL,
                    active boolean NOT NULL
                )
            """)
            )
            connection.execute(
                text("""
                INSERT INTO guilds VALUES
                    (1, '42', '["99", "42", "99", "7"]'),
                    (2, NULL, '["99", "8"]'),
                    (3, NULL, 'null'),
                    (4, '7', '[]'),
                    (5, NULL, NULL)
            """)
            )
            connection.execute(
                text("""
                INSERT INTO github_app_installations VALUES
                    ('42', 'KnownOrg', 'selected', '["Org/Repo", "org/repo", "Org/Other"]', false),
                    ('unbound', 'OtherOrg', 'all', '["Else/Repo"]', true)
            """)
            )
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                bindings = connection.execute(
                    text("""
                    SELECT guild_id, installation_id, position
                    FROM guild_github_app_installations ORDER BY guild_id, position
                """)
                ).all()
                assert bindings == [
                    (1, "42", 0),
                    (1, "99", 1),
                    (1, "7", 2),
                    (2, "99", 0),
                    (2, "8", 1),
                    (4, "7", 0),
                ]
                inventory = connection.execute(
                    text("""
                    SELECT account, repository_selection, active, permissions, repositories_synced_at
                    FROM github_app_installations WHERE installation_id = '42'
                """)
                ).one()
                assert tuple(inventory) == ("KnownOrg", "selected", False, {}, None)
                placeholder = connection.execute(
                    text("""
                    SELECT account, repository_selection, active, permissions, repositories_synced_at
                    FROM github_app_installations WHERE installation_id = '99'
                """)
                ).one()
                assert tuple(placeholder) == ("", "all", True, {}, None)
                repositories = connection.execute(
                    text("""
                    SELECT full_name, payload FROM github_installation_repositories
                    WHERE installation_id = '42' ORDER BY full_name
                """)
                ).all()
                assert repositories == [
                    ("org/other", {"full_name": "Org/Other"}),
                    ("org/repo", {"full_name": "Org/Repo"}),
                ]
                columns = (
                    connection.execute(
                        text("""
                    SELECT column_name FROM information_schema.columns
                    WHERE table_schema = :schema AND table_name = 'guilds'
                """),
                        {"schema": schema},
                    )
                    .scalars()
                    .all()
                )
                assert columns == ["id"]

                migration.downgrade()
                guilds = connection.execute(
                    text("""
                    SELECT id, github_app_installation_id, github_app_installation_ids
                    FROM guilds ORDER BY id
                """)
                ).all()
                assert guilds == [
                    (1, "42", ["42", "99", "7"]),
                    (2, "99", ["99", "8"]),
                    (3, None, None),
                    (4, "7", ["7"]),
                    (5, None, None),
                ]
                repositories = connection.execute(
                    text("""
                    SELECT repositories FROM github_app_installations WHERE installation_id = '42'
                """)
                ).scalar_one()
                assert repositories == ["Org/Other", "Org/Repo"]
                assert connection.execute(
                    text("""
                    SELECT repositories FROM github_app_installations WHERE installation_id = 'unbound'
                """)
                ).scalar_one() == ["Else/Repo"]
                # The reconstructed legacy schema must upgrade again without losing grants.
                migration.upgrade()
                assert connection.execute(
                    text("""
                    SELECT installation_id FROM guild_github_app_installations
                    WHERE guild_id = 1 ORDER BY position
                """)
                ).scalars().all() == ["42", "99", "7"]
                # Repository rows and guild bindings follow installation removal.
                connection.execute(
                    text("DELETE FROM github_app_installations WHERE installation_id = '42'")
                )
                assert (
                    connection.execute(
                        text("""
                    SELECT count(*) FROM github_installation_repositories WHERE installation_id = '42'
                """)
                    ).scalar_one()
                    == 0
                )
                assert (
                    connection.execute(
                        text("""
                    SELECT count(*) FROM guild_github_app_installations WHERE installation_id = '42'
                """)
                    ).scalar_one()
                    == 0
                )
            transaction.rollback()
    finally:
        engine.dispose()
