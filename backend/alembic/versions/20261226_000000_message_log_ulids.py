"""Add nullable, database-generated ULIDs without rewriting historical rows."""

import secrets

import sqlalchemy as sa
from alembic import op

revision = "20261226_000000"
down_revision = "20261225_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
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
    for table in ("messages", "task_logs"):
        # A volatile default on ADD COLUMN would rewrite every historical row.
        op.add_column(table, sa.Column("ulid", sa.String(26, collation="C"), nullable=True))
        op.alter_column(table, "ulid", server_default=sa.text("pioneer_ulid()"))


def downgrade() -> None:
    for table in ("messages", "task_logs"):
        op.drop_column(table, "ulid")
    op.execute("DROP FUNCTION pioneer_ulid()")
    op.execute("DROP SEQUENCE pioneer_ulid_entropy_seq")
    op.execute("DROP FUNCTION pioneer_ulid_encode(numeric)")
