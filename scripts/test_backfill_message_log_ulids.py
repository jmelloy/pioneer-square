"""Run: python -m unittest discover -s scripts -p 'test_backfill_message_log_ulids.py'.

Only connects to postgres-test on localhost:5433, in disposable unique schemas.
The real schema migration installs the ULID columns, encoder, and insert defaults.
"""

import argparse
import importlib.util
import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import backfill_message_log_ulids as backfill
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

TEST_DATABASE_URL = "postgresql+asyncpg://pioneer:pioneer_password@localhost:5433/pioneer_test"
TIMESTAMP_COLUMNS = {"messages": "created_at", "task_logs": "timestamp"}


def decode_ulid(ulid: str) -> tuple[int, int]:
    value = 0
    for char in ulid:
        value = value * 32 + "0123456789ABCDEFGHJKMNPQRSTVWXYZ".index(char)
    return value >> 80, value & ((1 << 80) - 1)


class BackfillValidationTests(unittest.TestCase):
    def test_batch_size_validation(self):
        for value in ("0", "-1", "10001"):
            with self.assertRaises(argparse.ArgumentTypeError):
                backfill.batch_size_arg(value)
        with self.assertRaises(ValueError):
            backfill.batch_size_arg("not-an-integer")
        self.assertEqual(backfill.batch_size_arg("1"), 1)
        self.assertEqual(backfill.batch_size_arg("10000"), 10000)


class BackfillPostgresTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.schema = f"test_ulid_backfill_{uuid4().hex}"
        self.admin = create_async_engine(TEST_DATABASE_URL)
        async with self.admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.engine = create_async_engine(
            TEST_DATABASE_URL,
            connect_args={"server_settings": {"search_path": self.schema}},
        )
        path = (
            Path(__file__).parents[1]
            / "backend/alembic/versions/20261226_000000_message_log_ulids.py"
        )
        spec = importlib.util.spec_from_file_location("message_log_ulids", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)

        def upgrade_schema(conn):
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()

        async with self.engine.begin() as conn:
            for table in backfill.TABLES:
                await conn.execute(
                    text(f"""
                        CREATE TABLE {table} (
                            id bigint PRIMARY KEY,
                            reference_id integer NOT NULL DEFAULT 42,
                            {TIMESTAMP_COLUMNS[table]} timestamptz NOT NULL
                                DEFAULT '2000-01-01 00:00:00+00'
                        )
                    """)
                )
            await conn.run_sync(upgrade_schema)

    async def asyncTearDown(self):
        await self.engine.dispose()
        async with self.admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))
        await self.admin.dispose()

    async def rows(self, table="messages"):
        async with self.engine.connect() as conn:
            return (await conn.execute(text(f"SELECT * FROM {table} ORDER BY id"))).all()

    async def test_batches_order_resume_and_preserve_nonnull_ids_and_references(self):
        for table in backfill.TABLES:
            with self.subTest(table=table):
                async with self.engine.begin() as conn:
                    await conn.execute(
                        text(f"""
                            INSERT INTO {table} (id, ulid, reference_id) VALUES
                            (50, NULL, 5), (1, NULL, 6), (20, :existing, 7),
                            (7, NULL, 8), (30, NULL, 9)
                        """),
                        {"existing": "Z" * 26},
                    )
                before = [(row.id, row.reference_id) for row in await self.rows(table)]

                def interrupt_after_commit(message, **kwargs):
                    if "batch=1" in message:
                        self.assertIn("committed=2 updated=2 last_id=7", message)
                        raise InterruptedError("operator stopped after one committed batch")

                with patch.object(backfill, "print", interrupt_after_commit, create=True):
                    with self.assertRaises(InterruptedError):
                        await backfill.backfill_table(self.engine, table, 2)
                rows = await self.rows(table)
                self.assertEqual([row.id for row in rows if row.ulid is None], [30, 50])
                self.assertEqual(rows[2].ulid, "Z" * 26)

                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(await backfill.backfill_table(self.engine, table, 2), 0)
                self.assertIn("updated=2 batches=1 remaining_null=0", output.getvalue())
                rows = await self.rows(table)
                self.assertEqual([(row.id, row.reference_id) for row in rows], before)
                self.assertEqual(
                    [decode_ulid(row.ulid) if row.id != 20 else row.ulid for row in rows],
                    [
                        (946684800000, 1),
                        (946684800000, 7),
                        "Z" * 26,
                        (946684800000, 30),
                        (946684800000, 50),
                    ],
                )
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(await backfill.backfill_table(self.engine, table, 2), 0)
                self.assertEqual(await self.rows(table), rows)

    async def test_failed_batch_rolls_back_but_prior_batches_stay_committed(self):
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO messages (id, ulid) VALUES (1, NULL), (3, NULL), (7, NULL), (10, NULL)"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE messages ADD CONSTRAINT fail_batch CHECK (id != 7 OR ulid IS NULL)"
                )
            )
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(DBAPIError):
            await backfill.backfill_table(self.engine, "messages", 2)
        self.assertIn("batch=1 committed=2", output.getvalue())
        self.assertNotIn("batch=2", output.getvalue())
        self.assertEqual([row.id for row in await self.rows() if row.ulid is None], [7, 10])
        async with self.engine.begin() as conn:
            await conn.execute(text("ALTER TABLE messages DROP CONSTRAINT fail_batch"))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(await backfill.backfill_table(self.engine, "messages", 2), 0)

    async def test_lock_timeout_does_not_skip_locked_rows_or_report_completion(self):
        async with self.engine.begin() as conn:
            await conn.execute(text("INSERT INTO messages (id, ulid) VALUES (1, NULL), (2, NULL)"))
        output = io.StringIO()
        async with self.engine.begin() as blocker:
            await blocker.execute(text("SELECT id FROM messages WHERE id = 1 FOR UPDATE"))
            with redirect_stdout(output), self.assertRaises(DBAPIError) as raised:
                await backfill.backfill_table(self.engine, "messages", 1)
        self.assertEqual(raised.exception.orig.sqlstate, "55P03")
        self.assertNotIn("remaining_null=0", output.getvalue())
        self.assertTrue(all(row.ulid is None for row in await self.rows()))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(await backfill.backfill_table(self.engine, "messages", 1), 0)

    async def test_fixed_upper_bound_reports_new_null_rows_and_nonzero_exit(self):
        async with self.engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO messages (id, ulid) VALUES (1, NULL), (3, NULL), (7, NULL)")
            )

        def insert_after_bounds(conn, cursor, statement, parameters, context, executemany):
            if statement.startswith("SELECT min(id)"):
                conn.execute(text("INSERT INTO messages (id, ulid) VALUES (100, NULL)"))

        event.listen(self.engine.sync_engine, "after_cursor_execute", insert_after_bounds)
        output = io.StringIO()
        try:
            with (
                patch.object(backfill, "create_async_engine", return_value=self.engine),
                redirect_stdout(output),
            ):
                self.assertEqual(await backfill.run(TEST_DATABASE_URL, ("messages",), 2), 1)
        finally:
            event.remove(self.engine.sync_engine, "after_cursor_execute", insert_after_bounds)
        self.assertIn("upper_id=7", output.getvalue())
        self.assertIn("updated=3 batches=2 remaining_null=1", output.getvalue())
        self.assertIn("do not cut over", output.getvalue())
        self.assertEqual([row.id for row in await self.rows() if row.ulid is None], [100])

    async def test_generated_insert_ulids_are_preserved_across_backfill(self):
        for table in backfill.TABLES:
            with self.subTest(table=table):
                async with self.engine.begin() as conn:
                    await conn.execute(text(f"INSERT INTO {table} (id, ulid) VALUES (50, NULL)"))
                    generated = (
                        await conn.execute(
                            text(f"INSERT INTO {table} (id) VALUES (100), (101) RETURNING id, ulid")
                        )
                    ).all()
                self.assertEqual(len({row.ulid for row in generated}), 2)
                for row in generated:
                    self.assertRegex(row.ulid, r"^[0-7][0123456789ABCDEFGHJKMNPQRSTVWXYZ]{25}$")
                    self.assertNotEqual(row.ulid, {100: "34", 101: "35"}[row.id].zfill(26))
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(await backfill.backfill_table(self.engine, table, 1), 0)
                rows = await self.rows(table)
                self.assertEqual(decode_ulid(rows[0].ulid), (946684800000, 50))
                self.assertEqual([(row.id, row.ulid) for row in rows[1:]], generated)

    async def test_historical_dates_order_ulids_instead_of_integer_ids(self):
        for table, timestamp_column in TIMESTAMP_COLUMNS.items():
            with self.subTest(table=table):
                async with self.engine.begin() as conn:
                    await conn.execute(
                        text(f"""
                        INSERT INTO {table} (id, ulid, {timestamp_column}) VALUES
                        (1, NULL, '2024-01-02 00:00:00+00'),
                        (50, NULL, '2024-01-01 00:00:00+00')
                    """)
                    )
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(await backfill.backfill_table(self.engine, table, 1), 0)
                rows = await self.rows(table)
                self.assertEqual(
                    [decode_ulid(row.ulid) for row in rows],
                    [(1704153600000, 1), (1704067200000, 50)],
                )
                self.assertEqual(
                    [row.id for row in sorted(rows, key=lambda row: row.ulid)], [50, 1]
                )
                self.assertIn("batch=1 committed=1 updated=1 last_id=1", output.getvalue())

    async def test_same_millisecond_uses_id_tiebreak_with_utc_offsets_and_floor(self):
        for table, timestamp_column in TIMESTAMP_COLUMNS.items():
            with self.subTest(table=table):
                async with self.engine.begin() as conn:
                    await conn.execute(
                        text(f"""
                        INSERT INTO {table} (id, ulid, {timestamp_column}) VALUES
                        (20, NULL, '2024-01-01 00:00:00.123001+00'),
                        (50, NULL, '2023-12-31 19:00:00.123999-05'),
                        (1, NULL, '2024-01-01 00:00:00.124000+00')
                    """)
                    )
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(await backfill.backfill_table(self.engine, table, 2), 0)
                rows = await self.rows(table)
                self.assertEqual(
                    [decode_ulid(row.ulid) for row in rows],
                    [(1704067200124, 1), (1704067200123, 20), (1704067200123, 50)],
                )
                self.assertEqual(len({row.ulid for row in rows}), 3)
                self.assertEqual(
                    [row.id for row in sorted(rows, key=lambda row: row.ulid)], [20, 50, 1]
                )

    async def test_invalid_timestamps_reject_and_roll_back_entire_batch(self):
        for table, timestamp_column in TIMESTAMP_COLUMNS.items():
            async with self.engine.begin() as conn:
                await conn.execute(
                    text(f"ALTER TABLE {table} ALTER COLUMN {timestamp_column} DROP NOT NULL")
                )
            for timestamp_sql in (
                "NULL",
                "TIMESTAMPTZ '1969-12-31 23:59:59.999999+00'",
                "TIMESTAMPTZ 'epoch' + INTERVAL '281474976710656 milliseconds'",
                "TIMESTAMPTZ 'infinity'",
                "TIMESTAMPTZ '-infinity'",
            ):
                with self.subTest(table=table, timestamp=timestamp_sql):
                    async with self.engine.begin() as conn:
                        await conn.execute(text(f"DELETE FROM {table}"))
                        await conn.execute(text(f"INSERT INTO {table} (id, ulid) VALUES (1, NULL)"))
                        await conn.execute(
                            text(f"""
                            INSERT INTO {table} (id, ulid, {timestamp_column})
                            VALUES (2, NULL, {timestamp_sql})
                        """)
                        )
                    output = io.StringIO()
                    with redirect_stdout(output), self.assertRaises(DBAPIError) as raised:
                        await backfill.backfill_table(self.engine, table, 2)
                    self.assertEqual(raised.exception.orig.sqlstate, "P0001")
                    self.assertNotIn("committed=", output.getvalue())
                    self.assertNotIn("remaining_null=0", output.getvalue())
                    async with self.engine.connect() as conn:
                        self.assertEqual(
                            (
                                await conn.execute(
                                    text(f"SELECT id, ulid FROM {table} ORDER BY id")
                                )
                            ).all(),
                            [(1, None), (2, None)],
                        )

    async def test_empty_tables_exit_without_spinning(self):
        output = io.StringIO()
        with (
            patch.object(backfill, "create_async_engine", return_value=self.engine),
            redirect_stdout(output),
        ):
            self.assertEqual(await backfill.run(TEST_DATABASE_URL, backfill.TABLES, 2), 0)
        self.assertEqual(output.getvalue().count("updated=0 batches=0 remaining_null=0"), 2)

    async def test_invalid_inputs_are_rejected_before_querying(self):
        with self.assertRaises(ValueError):
            await backfill.backfill_table(self.engine, "messages; DROP TABLE messages", 1)
        for size in (0, -1, 10001):
            with self.assertRaises(ValueError):
                await backfill.backfill_table(self.engine, "messages", size)


if __name__ == "__main__":
    unittest.main()
