"""Backfill only missing API conversation IDs with unambiguous same-guild evidence."""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from _test_config import TEST_DATABASE_URL
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.engine.url import make_url


def test_backfill_api_log_conversation():
    path = (
        Path(__file__).parents[1]
        / "alembic/versions/20261202_000005_backfill_api_log_conversation.py"
    )
    spec = importlib.util.spec_from_file_location("api_log_conversation_backfill", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = sa.create_engine(make_url(TEST_DATABASE_URL).set(drivername="postgresql+psycopg2"))
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE api_request_log "
                    "(id INTEGER PRIMARY KEY, guild_id INTEGER, conversation_id INTEGER) "
                    "ON COMMIT DROP"
                )
            )
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE foreman_turns "
                    "(request_id INTEGER, guild_id INTEGER NOT NULL, conversation_id INTEGER) "
                    "ON COMMIT DROP"
                )
            )
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE conversations "
                    "(id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL) ON COMMIT DROP"
                )
            )
            connection.execute(
                sa.text("INSERT INTO conversations VALUES (10, 1), (20, 1), (30, 2)")
            )
            connection.execute(
                sa.text(
                    """
                    INSERT INTO api_request_log VALUES
                        (1, 1, NULL), (2, 1, NULL), (3, 1, 20), (4, 1, NULL),
                        (5, 1, NULL), (6, 1, NULL), (7, 1, NULL), (8, 1, NULL),
                        (9, NULL, NULL), (10, 1, NULL)
                    """
                )
            )
            connection.execute(
                sa.text(
                    """
                    INSERT INTO foreman_turns VALUES
                        (1, 1, 10), (1, 1, 10), (1, 1, NULL),
                        (2, 1, 10), (2, 1, 20),
                        (3, 1, 10),
                        (4, 1, NULL),
                        (6, 2, 30),
                        (7, 1, 30),
                        (8, 1, 10), (8, 2, 10),
                        (9, 1, 10),
                        (10, 1, 10),
                        (NULL, 1, 10)
                    """
                )
            )

            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                migration.upgrade()
                migration.downgrade()

            stored = dict(
                connection.execute(
                    sa.text("SELECT id, conversation_id FROM api_request_log ORDER BY id")
                ).all()
            )
            assert stored == {
                1: 10,  # Repeated turns and unstamped turns do not create ambiguity.
                2: None,  # Two distinct conversations.
                3: 20,  # Preserve the request's existing attribution.
                4: None,  # Only NULL turn IDs.
                5: None,  # No linked turns.
                6: None,  # Turn belongs to another guild.
                7: None,  # Conversation belongs to another guild.
                8: None,  # Mixed guilds on linked turns.
                9: None,  # Request guild is unknown.
                10: 10,
            }
    finally:
        engine.dispose()
