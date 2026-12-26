"""Exercise task-log FTS migration and the conversation-visible search query plan."""

from pathlib import Path

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from helpers import _sync_session, insert_conversation, insert_guild, insert_task
from models import Guild, TaskLog, task_conversation_id
from routes.conversations import _conversation_logs
from sqlalchemy import create_engine, inspect, literal_column, text
from sqlalchemy.engine import make_url
from sqlmodel import select

_INDEX = "ix_task_logs_task_line_fts"


def test_task_log_search_index_migration_round_trip(client):
    _, db_url = client
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", db_url)

    migration = ScriptDirectory.from_config(cfg).get_revision("20261224_000001").module
    engine = create_engine(make_url(db_url).set(drivername="postgresql+psycopg2"))
    try:
        with engine.connect() as connection:
            context = MigrationContext.configure(connection)
            # Alembic must own the transaction for the revision's concurrent index DDL.
            with context.begin_transaction(), Operations.context(context):

                def indexes():
                    return {index["name"] for index in inspect(connection).get_indexes("task_logs")}

                assert _INDEX in indexes()
                try:
                    migration.downgrade()
                    assert _INDEX not in indexes()
                finally:
                    migration.upgrade()
                assert _INDEX in indexes()
    finally:
        engine.dispose()

    model_index = next(index for index in TaskLog.__table__.indexes if index.name == _INDEX)
    assert str(model_index.dialect_options["postgresql"]["where"]) == "task_id IS NOT NULL"


def test_conversation_log_search_uses_fts_index(client):
    _, db_url = client
    slug = "g-log-search-index"
    insert_guild(db_url, slug)
    conversation_id = insert_conversation(db_url, slug)
    insert_task(db_url, slug, "t-log-search-index", conversation_id=conversation_id)
    with _sync_session(db_url) as session:
        guild_pk = session.scalar(select(Guild.id).where(Guild.slug == slug))
        session.execute(
            text(
                "INSERT INTO task_logs (task_id, timestamp, line) "
                "SELECT 't-log-search-index', now(), "
                "CASE WHEN n = 1 THEN 'selectiveneedle' ELSE 'ordinary output' END "
                "FROM generate_series(1, 12000) n"
            )
        )
        session.execute(text("SELECT gin_clean_pending_list('ix_task_logs_task_line_fts')"))
        for table in ("task_logs", "tasks", "conversation_tasks", "messages"):
            session.execute(text(f"ANALYZE {table}"))
        stmt = _conversation_logs(guild_pk).where(
            task_conversation_id() == conversation_id,
            text(
                "to_tsvector('english'::regconfig, line) @@ "
                "plainto_tsquery('english'::regconfig, 'selectiveneedle')"
            ),
        )
        sql = str(stmt.compile(session.get_bind(), compile_kwargs={"literal_binds": True}))
        plan = session.execute(text("EXPLAIN (ANALYZE, FORMAT JSON) " + sql)).scalar_one()[0]

        def nodes(node):
            yield node
            for child in node.get("Plans", []):
                yield from nodes(child)

        query_nodes = list(nodes(plan["Plan"]))
        assert any(node.get("Index Name") == _INDEX for node in query_nodes), [
            (node["Node Type"], node.get("Index Name"), node.get("Actual Rows"))
            for node in query_nodes
        ]
        assert plan["Plan"]["Actual Rows"] == 1
        print(f"Task-log FTS indexed query: {plan['Execution Time']} ms")
