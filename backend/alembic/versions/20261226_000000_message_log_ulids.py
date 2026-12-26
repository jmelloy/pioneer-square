"""Use portable, database-generated ULIDs for messages and task logs.

Historical IDs occupy the zero-timestamp ULID range, retaining insertion order.
This migration requires a maintenance window; both tables and their FK are rewritten.
"""

import secrets

import sqlalchemy as sa
from alembic import context, op

revision = "20261226_000000"
down_revision = "20261225_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.get_x_argument(as_dictionary=True).get("ulid_maintenance") != "1":
        raise RuntimeError(
            "ULID migration requires stopped old replicas and writers. See docs/message-log-ulids.md; "
            "after stopping them, run alembic -x ulid_maintenance=1 upgrade head."
        )
    # Lock the referencing table too so no writer can race the FK conversion.
    op.execute("LOCK TABLE messages, task_logs, external_a2a_requests IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        CREATE FUNCTION pioneer_ulid_encode(value numeric) RETURNS varchar(26)
        LANGUAGE plpgsql IMMUTABLE STRICT AS $$
        DECLARE
            alphabet constant text := '0123456789ABCDEFGHJKMNPQRSTVWXYZ';
            result text := '';
            remaining numeric := value;
        BEGIN
            IF value < 0 OR value >= power(2::numeric, 128) OR trunc(value) <> value THEN
                RAISE EXCEPTION 'ULID value out of range';
            END IF;
            FOR i IN 1..26 LOOP
                result := substr(alphabet, mod(remaining, 32)::integer + 1, 1) || result;
                remaining := div(remaining, 32);
            END LOOP;
            RETURN result;
        END $$
    """)
    op.execute("CREATE SEQUENCE pioneer_ulid_entropy_seq AS bigint NO CYCLE")
    # A random 80-bit starting point, reserving enough room for the sequence's lifetime.
    seed = secrets.randbelow(2**80 - 2**63)
    op.execute(f"""
        CREATE FUNCTION pioneer_ulid() RETURNS varchar(26)
        LANGUAGE sql VOLATILE AS $$
            SELECT pioneer_ulid_encode(
                floor(extract(epoch FROM clock_timestamp()) * 1000) * power(2::numeric, 80)
                + {seed}::numeric + nextval('pioneer_ulid_entropy_seq')
            )
        $$
    """)
    bind = op.get_bind()
    fk = next(
        fk
        for fk in sa.inspect(bind).get_foreign_keys("external_a2a_requests")
        if fk["constrained_columns"] == ["message_id"]
    )
    op.drop_constraint(fk["name"], "external_a2a_requests", type_="foreignkey")
    sequences = []
    for table in ("messages", "task_logs"):
        sequence = bind.scalar(sa.text(f"SELECT pg_get_serial_sequence('{table}', 'id')"))
        identity = next(
            column for column in sa.inspect(bind).get_columns(table) if column["name"] == "id"
        ).get("identity")
        if identity:
            op.execute(f"ALTER TABLE {table} ALTER COLUMN id DROP IDENTITY")
        elif sequence:
            sequences.append(sequence)
        op.execute(f"ALTER TABLE {table} ALTER COLUMN id DROP DEFAULT")
        op.execute(f"""
            ALTER TABLE {table} ALTER COLUMN id TYPE varchar(26) COLLATE "C"
            USING pioneer_ulid_encode(id::numeric)
        """)
        op.execute(f"ALTER TABLE {table} ALTER COLUMN id SET DEFAULT pioneer_ulid()")
        op.create_check_constraint(
            f"ck_{table}_id_ulid", table, "id ~ '^[0-7][0-9A-HJKMNP-TV-Z]{25}$'"
        )
    op.execute("""
        ALTER TABLE external_a2a_requests ALTER COLUMN message_id TYPE varchar(26) COLLATE "C"
        USING pioneer_ulid_encode(message_id::numeric)
    """)
    op.create_foreign_key(fk["name"], "external_a2a_requests", "messages", ["message_id"], ["id"])
    for sequence in sequences:
        # Names come from PostgreSQL, not application input; quote each identifier.
        quoted = ".".join(
            bind.dialect.identifier_preparer.quote(part) for part in sequence.split(".")
        )
        op.execute(f"DROP SEQUENCE {quoted}")


def downgrade() -> None:
    raise RuntimeError(
        "ULID migration is forward-only: new IDs cannot fit the old integer schema. "
        "Restore the pre-migration database backup together with the previous application release."
    )
