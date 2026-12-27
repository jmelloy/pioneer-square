"""Keep timeline and insertion-order replay indexes in sync with the schema."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import database
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from helpers import _sync_session, insert_conversation, insert_guild, insert_task
from models import TaskLog
from routes.conversations import list_conversation_messages
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

_TIMELINE_INDEX = "ix_task_logs_task_id_timestamp_id"
_TASK_INDEX = "ix_task_logs_task_id"
_REPLAY_INDEX = "ix_task_logs_task_id_id"


def test_task_log_timeline_index_migration_round_trip(client):
    _, db_url = client
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", db_url)

    migration = ScriptDirectory.from_config(cfg).get_revision("20261225_000000").module
    engine = create_engine(make_url(db_url).set(drivername="postgresql+psycopg2"))
    try:
        with engine.connect() as connection:
            context = MigrationContext.configure(connection)
            # Alembic must own the transaction for the revision's concurrent index DDL.
            with context.begin_transaction(), Operations.context(context):

                def indexes():
                    return {
                        index["name"]: index["column_names"]
                        for index in inspect(connection).get_indexes("task_logs")
                    }

                current = indexes()
                assert current[_TIMELINE_INDEX] == ["task_id", "timestamp", "id"]
                assert current[_REPLAY_INDEX] == ["task_id", "id"]
                assert _TASK_INDEX not in current
                try:
                    migration.downgrade()
                    previous = indexes()
                    assert previous[_TASK_INDEX] == ["task_id"]
                    assert previous[_REPLAY_INDEX] == ["task_id", "id"]
                    assert _TIMELINE_INDEX not in previous
                finally:
                    migration.upgrade()
                assert indexes() == current
    finally:
        engine.dispose()

    model_indexes = {
        index.name: [col.name for col in index.columns] for index in TaskLog.__table__.indexes
    }
    assert model_indexes[_TIMELINE_INDEX] == current[_TIMELINE_INDEX]
    assert _TASK_INDEX not in model_indexes


async def test_timeline_reads_indexed_timestamp_window(client, monkeypatch):
    _, db_url = client
    slug = "g-timeline-plan"
    insert_guild(db_url, slug)
    conversation_id = insert_conversation(db_url, slug)
    for i in range(4):
        insert_task(db_url, slug, f"t-timeline-plan-{i}", conversation_id=conversation_id)
    with _sync_session(db_url) as session:
        session.execute(
            text(
                "INSERT INTO task_logs (task_id, timestamp, line) "
                "SELECT 't-timeline-plan-' || t, "
                "'2026-01-01'::timestamptz + n * interval '1 second', 'Output' "
                "FROM generate_series(1, 2000) n CROSS JOIN generate_series(0, 3) t "
                "ORDER BY n, t"
            )
        )
        for table in ("task_logs", "tasks", "conversation_tasks", "messages"):
            session.execute(text(f"ANALYZE {table}"))
        session.commit()

    statements = []
    async with database.AsyncSessionLocal() as db:
        original_exec = db.exec

        async def capture(statement, *args, **kwargs):
            if "SELECT task_logs.id" in str(statement):
                statements.append(statement)
            return await original_exec(statement, *args, **kwargs)

        monkeypatch.setattr(db, "exec", capture)
        since = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=1970)
        rows = await list_conversation_messages(slug, conversation_id, "unused", db, since=since)
    assert len(rows["messages"]) == 120
    assert rows["has_previous"] is False
    assert len(statements) == 1
    with _sync_session(db_url) as session:
        sql = str(statements[0].compile(session.get_bind(), compile_kwargs={"literal_binds": True}))
        plan = session.execute(text("EXPLAIN (ANALYZE, FORMAT JSON) " + sql)).scalar_one()[0]

    def nodes(node):
        yield node
        for child in node.get("Plans", []):
            yield from nodes(child)

    query_nodes = list(nodes(plan["Plan"]))
    assert any(node.get("Index Name") == _TIMELINE_INDEX for node in query_nodes)
    assert any('timestamp" >' in node.get("Index Cond", "") for node in query_nodes)
    assert statements[0]._limit_clause is None
    assert "JOIN LATERAL" not in sql
    assert plan["Plan"]["Actual Rows"] == 120
