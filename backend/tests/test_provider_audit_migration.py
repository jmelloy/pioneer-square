"""The provider audit migration adds nullable JSON and S3 references without changing rows."""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from _test_config import TEST_DATABASE_URL
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.engine.url import make_url


def test_provider_audit_migration_round_trip():
    path = Path(__file__).parents[1] / "alembic/versions/20261202_000006_provider_audit_payloads.py"
    spec = importlib.util.spec_from_file_location("provider_audit_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine(make_url(TEST_DATABASE_URL).set(drivername="postgresql+psycopg2"))
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("CREATE TEMP TABLE api_request_log (id INTEGER PRIMARY KEY) ON COMMIT DROP")
            )
            connection.execute(sa.text("INSERT INTO api_request_log VALUES (1)"))
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                row = connection.execute(sa.text("SELECT * FROM api_request_log")).mappings().one()
                assert row["id"] == 1
                assert len(row) == 10
                assert all(value is None for key, value in row.items() if key != "id")
                connection.execute(
                    sa.text(
                        "UPDATE api_request_log SET raw_usage = '{\"cacheReadInputTokens\": 80}'"
                    )
                )
                assert connection.execute(
                    sa.text("SELECT raw_usage FROM api_request_log")
                ).scalar_one() == {"cacheReadInputTokens": 80}
                migration.downgrade()
            assert connection.execute(sa.text("SELECT * FROM api_request_log")).one() == (1,)
    finally:
        engine.dispose()
