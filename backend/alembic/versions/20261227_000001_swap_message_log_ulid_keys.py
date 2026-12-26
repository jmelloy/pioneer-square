"""Swap prepared ULID keys after stopping old replicas and writers.

Forward-only. Online preparation is revision 20261227_000000.
Only catalog checks precede the brief locked swap; see docs/message-log-ulids.md.
"""

import sqlalchemy as sa
from alembic import op

revision = "20261227_000001"
down_revision = "20261227_000000"
branch_labels = None
depends_on = None

TABLES = ("messages", "task_logs")
REPLACEMENT_INDEXES = (
    ("messages", "ix_messages_conversation_id_created_at_id"),
    ("messages", "ix_messages_conversation_plain_senders"),
    ("task_logs", "ix_task_logs_task_id_id"),
    ("task_logs", "ix_task_logs_task_id_timestamp_id"),
    ("task_logs", "ix_task_logs_worker_id_id"),
    ("task_logs", "ix_task_logs_agent_id_id"),
)


def upgrade() -> None:
    # Read catalog readiness only: never scan the large tables in the cutover revision.
    for table in TABLES:
        validated = op.get_bind().scalar(
            sa.text("""
                SELECT count(*) FROM pg_constraint
                WHERE conrelid = to_regclass(:table) AND contype = 'c' AND convalidated
                    AND conname IN (:not_null_name, :format_name)
            """),
            {
                "table": table,
                "not_null_name": f"ck_{table}_ulid_not_null",
                "format_name": f"ck_{table}_id_ulid",
            },
        )
        if validated != 2:
            raise RuntimeError(f"{table}: validated ULID preparation checks are required")
    indexes = [(table, f"{table}_ulid_cutover_pk", True) for table in TABLES]
    indexes += [(table, f"{name}_ulid_cutover", False) for table, name in REPLACEMENT_INDEXES]
    for table, name, unique in indexes:
        ready = op.get_bind().scalar(
            sa.text("""
                SELECT indisvalid AND indisready AND (NOT :unique OR indisunique)
                FROM pg_index WHERE indexrelid = to_regclass(:name)
                    AND indrelid = to_regclass(:table)
            """),
            {"table": table, "name": name, "unique": unique},
        )
        if not ready:
            raise RuntimeError(f"{name}: valid ULID preparation index is required")
    # Historical create-as-_new/rename migrations preserve the original PK names.
    inspector = sa.inspect(op.get_bind())
    primary_key_names = {table: inspector.get_pk_constraint(table)["name"] for table in TABLES}
    message_foreign_key_names = [
        fk["name"]
        for fk in inspector.get_foreign_keys("external_a2a_requests")
        if fk["constrained_columns"] == ["message_id"]
        and fk["referred_table"] == "messages"
        and fk["referred_columns"] == ["id"]
    ]
    if not all(primary_key_names.values()) or (
        len(message_foreign_key_names) != 1 or not message_foreign_key_names[0]
    ):
        raise RuntimeError("Expected named message/log primary keys and external message FK")

    # Only metadata changes on the large tables; the referencing audit table is tiny.
    # Validated NOT NULL checks let SET NOT NULL avoid a heap scan under this lock.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("LOCK TABLE messages, task_logs, external_a2a_requests IN ACCESS EXCLUSIVE MODE")
    op.add_column("external_a2a_requests", sa.Column("message_ulid", sa.String(26, collation="C")))
    # New rows already have random/timestamp ULIDs: never re-encode their integer IDs.
    op.execute("""
        UPDATE external_a2a_requests AS request SET message_ulid = (
            SELECT message.ulid FROM messages AS message WHERE message.id = request.message_id
        ) WHERE request.message_id IS NOT NULL
    """)
    unmapped = op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS (
            SELECT 1 FROM external_a2a_requests
            WHERE message_id IS NOT NULL AND message_ulid IS NULL
        )
    """)
    )
    if unmapped:
        raise RuntimeError("External message reference has no stored ULID mapping")
    op.drop_constraint(message_foreign_key_names[0], "external_a2a_requests", type_="foreignkey")
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN ulid SET NOT NULL")
        op.drop_constraint(f"ck_{table}_ulid_not_null", table, type_="check")
        op.drop_constraint(primary_key_names[table], table, type_="primary")
        op.alter_column(table, "id", new_column_name="legacy_id")
        # Retain historical mappings without making future inserts depend on integer capacity.
        op.execute(f"ALTER TABLE {table} ALTER COLUMN legacy_id DROP IDENTITY IF EXISTS")
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN legacy_id DROP DEFAULT, "
            "ALTER COLUMN legacy_id DROP NOT NULL"
        )
        op.alter_column(table, "ulid", new_column_name="id")
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {table}_pkey "
            f"PRIMARY KEY USING INDEX {table}_ulid_cutover_pk"
        )
    for table, name in REPLACEMENT_INDEXES:
        op.drop_index(name, table_name=table)
        op.execute(f"ALTER INDEX {name}_ulid_cutover RENAME TO {name}")
    op.alter_column("external_a2a_requests", "message_id", new_column_name="legacy_message_id")
    op.alter_column("external_a2a_requests", "message_ulid", new_column_name="message_id")
    # shortcut: audit table is tiny; refresh FK planner stats and revisit validation if it grows.
    op.execute("ANALYZE external_a2a_requests")
    op.create_foreign_key(
        "external_a2a_requests_message_id_fkey",
        "external_a2a_requests",
        "messages",
        ["message_id"],
        ["id"],
    )


def downgrade() -> None:
    raise RuntimeError(
        "ULID key cutover is forward-only; restore a coordinated backup or plan a separate "
        "reverse migration using retained historical mappings and new integer allocation"
    )
