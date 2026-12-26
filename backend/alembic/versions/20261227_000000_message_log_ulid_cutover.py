"""Prepare the ULID key cutover online after the phase-2 backfill.

Checks and concurrent indexes commit independently; interrupted builds can be retried.
Integer IDs remain canonical until revision 20261227_000001. See docs/message-log-ulids.md.
"""

import sqlalchemy as sa
from alembic import op

revision = "20261227_000000"
down_revision = "20261226_000000"
branch_labels = None
depends_on = None

ULID_PATTERN = "^[0-7][0123456789ABCDEFGHJKMNPQRSTVWXYZ]{25}$"
TABLES = ("messages", "task_logs")
# Keep the ORM's index names, column order, predicate and INCLUDE coverage after the swap.
REPLACEMENT_INDEXES = (
    (
        "messages",
        "ix_messages_conversation_id_created_at_id",
        "(conversation_id, created_at, ulid)",
    ),
    (
        "messages",
        "ix_messages_conversation_plain_senders",
        "(conversation_id, from_agent, user_id, created_at, ulid) INCLUDE (guild_id) WHERE (role IS NULL)",
    ),
    ("task_logs", "ix_task_logs_task_id_id", "(task_id, ulid)"),
    ("task_logs", "ix_task_logs_task_id_timestamp_id", "(task_id, timestamp, ulid)"),
    ("task_logs", "ix_task_logs_worker_id_id", "(worker_id, ulid)"),
    ("task_logs", "ix_task_logs_agent_id_id", "(agent_id, ulid)"),
)


def _ensure_index(name: str, table: str, definition: str, *, unique: bool = False) -> None:
    valid = op.get_bind().scalar(
        sa.text(
            "SELECT indisvalid AND indisready FROM pg_index WHERE indexrelid = to_regclass(:name)"
        ),
        {"name": name},
    )
    if valid:
        return
    if valid is not None:
        # Failed concurrent builds leave an index that IF NOT EXISTS would silently skip.
        op.execute(f"DROP INDEX CONCURRENTLY {name}")
    op.execute(
        f"CREATE {'UNIQUE ' if unique else ''}INDEX CONCURRENTLY {name} ON {table} {definition}"
    )


def _ensure_check(table: str, name: str, expression: str) -> None:
    validated = op.get_bind().scalar(
        sa.text("""
            SELECT convalidated FROM pg_constraint
            WHERE conrelid = to_regclass(:table) AND conname = :name
        """),
        {"table": table, "name": name},
    )
    if validated is None:
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({expression}) NOT VALID")
    if not validated:
        # Autocommit releases ADD CHECK's exclusive lock before this table scan.
        op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")


def upgrade() -> None:
    # Each statement commits separately: no preflight/validation scan holds an exclusive lock.
    # Alembic commits its preceding transaction on entry to this block.
    with op.get_context().autocommit_block():
        previous_timeout = op.get_bind().scalar(sa.text("SHOW lock_timeout"))
        op.get_bind().execute(sa.text("SELECT set_config('lock_timeout', '5s', false)"))
        try:
            for table in TABLES:
                incomplete = op.get_bind().scalar(
                    sa.text(f"""
                        SELECT EXISTS (
                            SELECT 1 FROM {table}
                            WHERE ulid IS NULL OR ulid !~ :pattern
                        )
                    """),
                    {"pattern": ULID_PATTERN},
                )
                if incomplete:
                    raise RuntimeError(
                        f"{table}: NULL or invalid ULIDs; finish and verify phase-2 backfill first"
                    )
            for table in TABLES:
                _ensure_check(table, f"ck_{table}_ulid_not_null", "ulid IS NOT NULL")
                _ensure_check(table, f"ck_{table}_id_ulid", f"ulid ~ '{ULID_PATTERN}'")
            for table in TABLES:
                _ensure_index(f"{table}_ulid_cutover_pk", table, "(ulid)", unique=True)
            for table, name, definition in REPLACEMENT_INDEXES:
                _ensure_index(f"{name}_ulid_cutover", table, definition)
        finally:
            op.get_bind().execute(
                sa.text("SELECT set_config('lock_timeout', :timeout, false)"),
                {"timeout": previous_timeout},
            )


def downgrade() -> None:
    raise RuntimeError("ULID preparation is forward-only; retain validated checks and indexes")
