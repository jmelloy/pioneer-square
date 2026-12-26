"""Enrollment joins main's migration chain without duplicate revision IDs."""

import warnings
from pathlib import Path

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from helpers import _sync_session, insert_guild
from models import Guild
from sqlalchemy import inspect
from sqlmodel import select


def _config(db_url=None):
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    if db_url:
        config.set_main_option("sqlalchemy.url", db_url)
    return config


def test_enrollment_migration_has_one_head_and_no_duplicate_revision_ids():
    with warnings.catch_warnings():
        warnings.filterwarnings("error", message="Revision .* is present more than once")
        script = ScriptDirectory.from_config(_config())
        assert len(script.get_heads()) == 1
        assert script.get_revision("20261224_000003").down_revision == "20261224_000002"


def test_enrollment_migration_round_trip_preserves_existing_guilds(client):
    _, db_url = client
    insert_guild(db_url, "g-enrollment-migration")
    config = _config(db_url)

    def tables():
        with _sync_session(db_url) as session:
            return inspect(session.connection()).get_table_names()

    assert "worker_enrollments" in tables()
    migration = ScriptDirectory.from_config(config).get_revision("20261224_000003").module
    # Exercise only this reversible revision, not later forward-only migrations.
    with _sync_session(db_url) as session:
        connection = session.connection()
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert "worker_enrollments" not in inspect(connection).get_table_names()
            assert "guilds" in inspect(connection).get_table_names()
            migration.upgrade()
        session.commit()
    assert "worker_enrollments" in tables()
    with _sync_session(db_url) as session:
        assert session.scalar(select(Guild).where(Guild.slug == "g-enrollment-migration"))
        indexes = inspect(session.connection()).get_indexes("worker_enrollments")
    index = next(index for index in indexes if index["name"] == "ix_worker_enrollment_identity")
    assert index["unique"]
    assert index["column_names"] == ["guild_id", "issuer", "subject"]
