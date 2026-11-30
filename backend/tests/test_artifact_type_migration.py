"""Artifact type migration tolerates a column already present or absent."""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_artifact_type_migration_is_idempotent():
    path = Path(__file__).parents[1] / "alembic/versions/20261118_000003_artifact_type.py"
    spec = importlib.util.spec_from_file_location("artifact_type_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE artifacts (id TEXT PRIMARY KEY)"))
        connection.execute(sa.text("INSERT INTO artifacts (id) VALUES ('existing')"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()
            assert connection.execute(sa.text("SELECT type FROM artifacts")).scalar_one() == "image"
            migration.downgrade()
            migration.downgrade()
            assert [c["name"] for c in sa.inspect(connection).get_columns("artifacts")] == ["id"]
            migration.upgrade()
            assert connection.execute(sa.text("SELECT type FROM artifacts")).scalar_one() == "image"
    engine.dispose()
