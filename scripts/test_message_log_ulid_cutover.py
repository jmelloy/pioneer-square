"""Real cutover checks: unittest discover -s scripts -p 'test_message_log_ulid_cutover.py'.

Only localhost:5433/pioneer_test is used; every test owns a disposable schema.
"""

import importlib.util
import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from uuid import uuid4

import backfill_message_log_ulids as backfill
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

TEST_DATABASE_URL = "postgresql+asyncpg://pioneer:pioneer_password@localhost:5433/pioneer_test"


def load_migration(filename):
    path = Path(__file__).parents[1] / "backend/alembic/versions" / filename
    spec = importlib.util.spec_from_file_location(filename, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


phase1 = load_migration("20261226_000000_message_log_ulids.py")
prepare = load_migration("20261227_000000_message_log_ulid_cutover.py")
cutover = load_migration("20261227_000001_swap_message_log_ulid_keys.py")


class MessageLogUlidCutoverTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.schema = f"test_ulid_cutover_{uuid4().hex}"
        self.admin = create_async_engine(TEST_DATABASE_URL)
        async with self.admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.engine = create_async_engine(
            TEST_DATABASE_URL,
            connect_args={"server_settings": {"search_path": self.schema}},
        )
        async with self.engine.begin() as conn:
            await conn.execute(
                text("""
                CREATE TABLE messages (
                    id serial PRIMARY KEY, guild_id integer NOT NULL DEFAULT 1,
                    conversation_id integer, from_agent text, user_id text, role text,
                    created_at timestamptz NOT NULL DEFAULT now(), content text NOT NULL,
                    meta text, task_id text
                )
            """)
            )
            await conn.execute(
                text("""
                CREATE TABLE task_logs (
                    id serial PRIMARY KEY, task_id text, worker_id text, agent_id text,
                    timestamp timestamptz NOT NULL DEFAULT now(), line text NOT NULL
                )
            """)
            )
            await conn.execute(
                text("""
                CREATE TABLE external_a2a_requests (
                    id serial PRIMARY KEY,
                    message_id integer REFERENCES messages(id), payload text
                )
            """)
            )
            for table, name, definition in prepare.REPLACEMENT_INDEXES:
                await conn.execute(
                    text(f"CREATE INDEX {name} ON {table} {definition.replace('ulid', 'id')}")
                )
            for table, column, predicate, name in (
                ("messages", "content", "conversation_id", "ix_messages_conversation_content_fts"),
                ("task_logs", "line", "task_id", "ix_task_logs_task_line_fts"),
            ):
                await conn.execute(
                    text(f"""
                        CREATE INDEX {name} ON {table} USING gin
                        (to_tsvector('english'::regconfig, {column}))
                        WHERE {predicate} IS NOT NULL
                    """)
                )
            await conn.execute(
                text("""
                INSERT INTO messages (content, conversation_id, meta, created_at)
                VALUES ('historical message', 7, '{"nested": [1, "unchanged"]}',
                        '2020-01-02T03:04:05.123456+00:00')
            """)
            )
            await conn.execute(
                text("""
                INSERT INTO task_logs (task_id, worker_id, agent_id, line, timestamp)
                VALUES ('t-1', 'w-1', 'a-1', 'historical log',
                        '2021-02-03T04:05:06.234567+00:00')
            """)
            )
        await self.migrate(phase1)
        async with self.engine.begin() as conn:
            await conn.execute(
                text("""
                INSERT INTO messages (content, conversation_id, created_at)
                VALUES ('generated message', 7, '2019-01-01T00:00:00+00:00')
            """)
            )
            await conn.execute(
                text("""
                INSERT INTO task_logs (task_id, worker_id, agent_id, line, timestamp)
                VALUES ('t-1', 'w-1', 'a-1', 'generated log', '2018-01-01T00:00:00+00:00')
            """)
            )
            await conn.execute(
                text("""
                INSERT INTO external_a2a_requests (message_id, payload)
                VALUES (1, 'old reference'), (2, 'generated reference'), (NULL, 'no reference')
            """)
            )
        with redirect_stdout(io.StringIO()):
            for table in backfill.TABLES:
                self.assertEqual(await backfill.backfill_table(self.engine, table, 1), 0)

    async def asyncTearDown(self):
        await self.engine.dispose()
        async with self.admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))
        await self.admin.dispose()

    async def migrate(self, migration=None, *, downgrade=False):
        migrations = [migration] if migration else ([cutover] if downgrade else [prepare, cutover])

        def run(conn):
            context = MigrationContext.configure(conn)
            with Operations.context(context), context.begin_transaction():
                for revision in migrations:
                    (revision.downgrade if downgrade else revision.upgrade)()

        async with self.engine.connect() as conn:
            await conn.run_sync(run)

    async def execute(self, sql, parameters=None):
        async with self.engine.begin() as conn:
            result = await conn.execute(text(sql), parameters or {})
            return result.all() if result.returns_rows else []

    async def relation_files(self):
        return await self.execute("""
            SELECT relname, oid, relfilenode FROM pg_class
            WHERE relnamespace = current_schema()::regnamespace
                AND (relname IN ('messages', 'task_logs') OR relname LIKE '%_fts')
            ORDER BY relname
        """)

    async def test_cutover_preserves_heaps_payloads_fts_and_stored_fk_mapping(self):
        before = {
            table: await self.execute(f"SELECT * FROM {table} ORDER BY id")
            for table in backfill.TABLES
        }
        files = await self.relation_files()
        prepared_pk_oids = {}
        statements = []
        exclusive_before_validation = []

        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)
            if "VALIDATE CONSTRAINT" in statement:
                exclusive_before_validation.extend(
                    conn.execute(
                        text("""
                        SELECT relation::regclass::text FROM pg_locks
                        WHERE pid = pg_backend_pid() AND mode = 'AccessExclusiveLock'
                    """)
                    ).scalars()
                )
            if statement.startswith("LOCK TABLE messages"):
                for table in backfill.TABLES:
                    prepared_pk_oids[table] = conn.scalar(
                        text(f"SELECT '{table}_ulid_cutover_pk'::regclass::oid")
                    )

        event.listen(self.engine.sync_engine, "before_cursor_execute", record)
        try:
            await self.migrate()
        finally:
            event.remove(self.engine.sync_engine, "before_cursor_execute", record)
        self.assertEqual(exclusive_before_validation, [])
        lock_position = next(
            i for i, sql in enumerate(statements) if sql.startswith("LOCK TABLE messages")
        )
        index_statements = [
            (i, sql)
            for i, sql in enumerate(statements)
            if sql.startswith("CREATE ") and "INDEX " in sql
        ]
        self.assertEqual(len(index_statements), 8)
        self.assertTrue(
            all(i < lock_position and "CONCURRENTLY" in sql for i, sql in index_statements)
        )
        self.assertEqual(await self.relation_files(), files)
        for table in backfill.TABLES:
            rows = await self.execute(f"SELECT * FROM {table} ORDER BY legacy_id")
            for old, new in zip(before[table], rows, strict=True):
                old, new = old._asdict(), new._asdict()
                self.assertEqual(new.pop("legacy_id"), old.pop("id"))
                self.assertEqual(new.pop("id"), old.pop("ulid"))
                self.assertEqual(new, old)
            columns = await self.execute(f"""
                SELECT column_name, data_type, character_maximum_length, collation_name,
                       is_nullable, column_default FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = '{table}'
                    AND column_name IN ('id', 'legacy_id') ORDER BY column_name
            """)
            self.assertEqual(tuple(columns[0][:5]), ("id", "character varying", 26, "C", "NO"))
            self.assertIn("pioneer_ulid()", columns[0].column_default)
            self.assertEqual(columns[1].data_type, "integer")
            self.assertIsNone(columns[1].column_default)
            self.assertEqual(columns[1].is_nullable, "YES")
            primary = await self.execute(f"""
                SELECT conindid, pg_get_constraintdef(oid) FROM pg_constraint
                WHERE conrelid = '{table}'::regclass AND contype = 'p'
            """)
            self.assertEqual(primary[0][0], prepared_pk_oids[table])
            self.assertEqual(primary[0][1], "PRIMARY KEY (id)")
            checks = await self.execute(f"""
                SELECT conname, convalidated FROM pg_constraint
                WHERE conrelid = '{table}'::regclass AND contype = 'c'
            """)
            self.assertEqual(checks, [(f"ck_{table}_id_ulid", True)])
        expected_fk_ids = [row.ulid for row in before["messages"]] + [None]
        references = await self.execute("""
            SELECT message_id, legacy_message_id, payload FROM external_a2a_requests ORDER BY id
        """)
        self.assertEqual([row.message_id for row in references], expected_fk_ids)
        self.assertEqual([row.legacy_message_id for row in references], [1, 2, None])
        self.assertEqual(
            [row.payload for row in references],
            ["old reference", "generated reference", "no reference"],
        )
        external_type = await self.execute("""
            SELECT data_type, character_maximum_length, collation_name, is_nullable
            FROM information_schema.columns WHERE table_schema = current_schema()
                AND table_name = 'external_a2a_requests' AND column_name = 'message_id'
        """)
        self.assertEqual(external_type, [("character varying", 26, "C", "YES")])
        fk = await self.execute("""
            SELECT pg_get_constraintdef(oid), convalidated FROM pg_constraint
            WHERE conrelid = 'external_a2a_requests'::regclass AND contype = 'f'
        """)
        self.assertEqual(fk, [("FOREIGN KEY (message_id) REFERENCES messages(id)", True)])
        for table, name, definition in prepare.REPLACEMENT_INDEXES:
            index = await self.execute(f"""
                SELECT pg_get_indexdef(indexrelid), indisvalid, indisready
                FROM pg_index WHERE indexrelid = '{name}'::regclass
            """)
            self.assertEqual(index[0][1:], (True, True))
            self.assertNotIn("legacy_id", index[0][0])
            self.assertIn(definition.replace("ulid", "id"), index[0][0].replace('"', ""))
        inserted = await self.execute(
            "INSERT INTO messages (content) VALUES ('new') RETURNING id, legacy_id"
        )
        self.assertRegex(inserted[0].id, prepare.ULID_PATTERN)
        self.assertIsNone(inserted[0].legacy_id)
        logs = await self.execute(
            "INSERT INTO task_logs (line) VALUES ('new') RETURNING id, legacy_id"
        )
        self.assertRegex(logs[0].id, prepare.ULID_PATTERN)
        self.assertIsNone(logs[0].legacy_id)
        await self.execute(
            "INSERT INTO external_a2a_requests (message_id) VALUES (:id)", {"id": inserted[0].id}
        )
        self.assertEqual(
            (
                await self.execute(
                    "SELECT legacy_message_id FROM external_a2a_requests ORDER BY id DESC LIMIT 1"
                )
            )[0][0],
            None,
        )
        for table, payload in (("messages", "content"), ("task_logs", "line")):
            for invalid in (None, "Z" * 26, "a" * 26, "0" * 25):
                with self.subTest(table=table, invalid=invalid), self.assertRaises(DBAPIError):
                    await self.execute(
                        f"INSERT INTO {table} (id, {payload}) VALUES (:id, 'bad')", {"id": invalid}
                    )
        with self.assertRaises(DBAPIError):
            await self.execute(
                "INSERT INTO external_a2a_requests (message_id) VALUES ('00000000000000000000000000')"
            )

    async def test_historical_primary_key_and_foreign_key_names_are_reflected_before_lock(self):
        # 20260512_000002 creates messages_new then renames it without renaming its PK.
        await self.execute(
            "ALTER TABLE messages RENAME CONSTRAINT messages_pkey TO messages_new_pkey"
        )
        await self.execute(
            'ALTER TABLE task_logs RENAME CONSTRAINT task_logs_pkey TO "Historical log PK"'
        )
        await self.execute(
            "ALTER TABLE external_a2a_requests RENAME CONSTRAINT "
            'external_a2a_requests_message_id_fkey TO "Historical message FK"'
        )
        statements = []

        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(self.engine.sync_engine, "before_cursor_execute", record)
        try:
            await self.migrate()
        finally:
            event.remove(self.engine.sync_engine, "before_cursor_execute", record)
        lock_position = next(
            i for i, sql in enumerate(statements) if sql.startswith("LOCK TABLE messages")
        )
        self.assertTrue(
            any("pg_catalog.pg_constraint" in sql for sql in statements[:lock_position])
        )
        self.assertFalse(any("pg_catalog" in sql for sql in statements[lock_position:]))
        constraints = await self.execute("""
            SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid)
            FROM pg_constraint WHERE
                (conrelid IN ('messages'::regclass, 'task_logs'::regclass) AND contype = 'p')
                OR (conrelid = 'external_a2a_requests'::regclass AND contype = 'f')
            ORDER BY conrelid::regclass::text
        """)
        self.assertEqual(
            constraints,
            [
                (
                    "external_a2a_requests",
                    "external_a2a_requests_message_id_fkey",
                    "FOREIGN KEY (message_id) REFERENCES messages(id)",
                ),
                ("messages", "messages_pkey", "PRIMARY KEY (id)"),
                ("task_logs", "task_logs_pkey", "PRIMARY KEY (id)"),
            ],
        )
        self.assertEqual(
            (
                await self.execute("""
                SELECT count(*) FROM external_a2a_requests r
                JOIN messages m ON r.legacy_message_id = m.legacy_id AND r.message_id = m.id
            """)
            )[0][0],
            2,
        )

    async def test_exhausted_identity_and_serial_sequences_do_not_affect_ulid_inserts(self):
        await self.execute("ALTER TABLE messages ALTER COLUMN id DROP DEFAULT")
        await self.execute("DROP SEQUENCE messages_id_seq")
        await self.execute(
            "ALTER TABLE messages ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY"
        )
        for table in backfill.TABLES:
            await self.execute(
                f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), 2147483647, true)"
            )
        await self.migrate()
        for table, payload in (("messages", "content"), ("task_logs", "line")):
            inserted = await self.execute(
                f"INSERT INTO {table} ({payload}) VALUES ('new') RETURNING id, legacy_id"
            )
            self.assertRegex(inserted[0].id, prepare.ULID_PATTERN)
            self.assertIsNone(inserted[0].legacy_id)
            column = await self.execute(f"""
                SELECT is_identity, column_default, is_nullable FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = '{table}'
                    AND column_name = 'legacy_id'
            """)
            self.assertEqual(column, [("NO", None, "YES")])

    async def test_pending_backfill_and_invalid_values_fail_before_schema_switch(self):
        for table in backfill.TABLES:
            for value in (None, "8" * 26, "z" * 26, "0" * 25):
                with self.subTest(table=table, value=value):
                    old = (await self.execute(f"SELECT ulid FROM {table} WHERE id = 1"))[0][0]
                    await self.execute(
                        f"UPDATE {table} SET ulid = :value WHERE id = 1", {"value": value}
                    )
                    with self.assertRaisesRegex(RuntimeError, "finish and verify phase-2"):
                        await self.migrate()
                    self.assertEqual(
                        (await self.execute(f"SELECT id FROM {table} ORDER BY id"))[0][0], 1
                    )
                    await self.execute(
                        f"UPDATE {table} SET ulid = :value WHERE id = 1", {"value": old}
                    )

    async def test_duplicate_ulids_fail_safely_and_invalid_index_is_rebuilt_on_retry(self):
        await self.execute(
            "UPDATE messages SET ulid = (SELECT ulid FROM messages WHERE id = 1) WHERE id = 2"
        )
        with self.assertRaises(DBAPIError):
            await self.migrate()
        invalid = await self.execute("""
            SELECT indisvalid FROM pg_index WHERE indexrelid = 'messages_ulid_cutover_pk'::regclass
        """)
        self.assertEqual(invalid, [(False,)])
        self.assertEqual(
            (await self.execute("SELECT message_id FROM external_a2a_requests ORDER BY id"))[0][0],
            1,
        )
        await self.execute("UPDATE messages SET ulid = pioneer_ulid() WHERE id = 2")
        await self.migrate()
        self.assertEqual((await self.execute("SELECT count(*) FROM messages"))[0][0], 2)

    async def test_interrupted_preparation_is_reused_and_failed_swap_rolls_back(self):
        def fail_swap(conn, cursor, statement, parameters, context, executemany):
            if statement.startswith("ALTER TABLE messages RENAME id TO legacy_id"):
                raise InterruptedError("interrupted atomic swap")

        event.listen(self.engine.sync_engine, "before_cursor_execute", fail_swap)
        try:
            with self.assertRaisesRegex(InterruptedError, "atomic swap"):
                await self.migrate()
        finally:
            event.remove(self.engine.sync_engine, "before_cursor_execute", fail_swap)
        self.assertEqual((await self.execute("SELECT id FROM messages ORDER BY id"))[0][0], 1)
        self.assertEqual(
            (await self.execute("SELECT message_id FROM external_a2a_requests ORDER BY id"))[0][0],
            1,
        )
        prepared = await self.execute("""
            SELECT indexrelid FROM pg_index WHERE indexrelid = 'messages_ulid_cutover_pk'::regclass
        """)
        await self.migrate()
        self.assertEqual(await self.execute("SELECT 'messages_pkey'::regclass::oid"), prepared)

    async def test_interrupted_check_addition_is_committed_and_validation_can_resume(self):
        def interrupt_validation(conn, cursor, statement, parameters, context, executemany):
            if "VALIDATE CONSTRAINT ck_messages_ulid_not_null" in statement:
                raise InterruptedError("before validation")

        event.listen(self.engine.sync_engine, "before_cursor_execute", interrupt_validation)
        try:
            with self.assertRaisesRegex(InterruptedError, "before validation"):
                await self.migrate()
        finally:
            event.remove(self.engine.sync_engine, "before_cursor_execute", interrupt_validation)
        checks = await self.execute("""
            SELECT convalidated FROM pg_constraint
            WHERE conrelid = 'messages'::regclass AND conname = 'ck_messages_ulid_not_null'
        """)
        self.assertEqual(checks, [(False,)])
        await self.migrate()
        self.assertEqual((await self.execute("SELECT count(*) FROM messages"))[0][0], 2)

    async def test_task_log_duplicates_are_rejected_too(self):
        await self.execute(
            "UPDATE task_logs SET ulid = (SELECT ulid FROM task_logs WHERE id = 1) WHERE id = 2"
        )
        with self.assertRaises(DBAPIError):
            await self.migrate()
        self.assertEqual((await self.execute("SELECT id FROM messages ORDER BY id"))[0][0], 1)
        await self.execute("UPDATE task_logs SET ulid = pioneer_ulid() WHERE id = 2")
        await self.migrate()

    async def test_online_preparation_preserves_integer_ids_and_old_writer_defaults(self):
        before = await self.execute("SELECT id, ulid FROM messages ORDER BY id")
        await self.migrate(prepare)
        self.assertEqual(await self.execute("SELECT id, ulid FROM messages ORDER BY id"), before)
        inserted = (
            await self.execute("""
            INSERT INTO messages (content) VALUES ('old writer after preparation') RETURNING id, ulid
        """)
        )[0]
        self.assertEqual(inserted.id, 3)
        self.assertRegex(inserted.ulid, prepare.ULID_PATTERN)
        logs = (
            await self.execute("""
            INSERT INTO task_logs (line) VALUES ('old log writer') RETURNING id, ulid
        """)
        )[0]
        self.assertEqual(logs.id, 3)
        self.assertRegex(logs.ulid, prepare.ULID_PATTERN)
        await self.execute(
            "INSERT INTO external_a2a_requests (message_id) VALUES (:id)", {"id": inserted.id}
        )
        await self.migrate(cutover)
        self.assertEqual(
            (
                await self.execute(
                    "SELECT message_id FROM external_a2a_requests ORDER BY id DESC LIMIT 1"
                )
            )[0][0],
            inserted.ulid,
        )

    async def test_swap_requires_validated_checks_and_valid_prepared_indexes(self):
        with self.assertRaisesRegex(RuntimeError, "validated ULID preparation checks"):
            await self.migrate(cutover)
        await self.migrate(prepare)
        await self.execute("ALTER TABLE messages DROP CONSTRAINT ck_messages_id_ulid")
        with self.assertRaisesRegex(RuntimeError, "validated ULID preparation checks"):
            await self.migrate(cutover)
        await self.migrate(prepare)
        await self.execute("DROP INDEX ix_task_logs_worker_id_id_ulid_cutover")
        with self.assertRaisesRegex(RuntimeError, "valid ULID preparation index"):
            await self.migrate(cutover)
        self.assertEqual((await self.execute("SELECT id FROM messages ORDER BY id"))[0][0], 1)
        await self.migrate()

    async def test_external_mapping_plan_uses_indexed_message_lookups(self):
        await self.execute("""
            INSERT INTO messages (content)
            SELECT 'extra message ' || n FROM generate_series(1, 20000) n
        """)
        await self.execute("ANALYZE messages")
        await self.execute(
            "ALTER TABLE messages RENAME CONSTRAINT messages_pkey TO messages_new_pkey"
        )
        await self.migrate(prepare)
        plans = []
        fk_plans = []

        def explain_mapping(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().startswith("UPDATE external_a2a_requests"):
                plans.append(conn.scalar(text("EXPLAIN (FORMAT JSON) " + statement))[0]["Plan"])
            if statement.startswith(
                "ALTER TABLE external_a2a_requests ADD CONSTRAINT external_a2a_requests_message_id_fkey"
            ):
                fk_plans.append(
                    conn.scalar(
                        text("""
                    EXPLAIN (FORMAT JSON)
                    SELECT fk.message_id FROM ONLY external_a2a_requests fk
                    LEFT JOIN ONLY messages pk ON pk.id = fk.message_id
                    WHERE pk.id IS NULL AND fk.message_id IS NOT NULL
                """)
                    )[0]["Plan"]
                )

        event.listen(self.engine.sync_engine, "before_cursor_execute", explain_mapping)
        try:
            await self.migrate(cutover)
        finally:
            event.remove(self.engine.sync_engine, "before_cursor_execute", explain_mapping)
        self.assertEqual(len(plans), 1)

        def message_nodes(plan):
            nodes = [plan] if plan.get("Relation Name") == "messages" else []
            for child in plan.get("Plans", []):
                nodes.extend(message_nodes(child))
            return nodes

        lookups = message_nodes(plans[0])
        self.assertTrue(lookups)
        self.assertTrue(all(node["Node Type"] == "Index Scan" for node in lookups), lookups)
        self.assertTrue(all(node["Index Name"] == "messages_new_pkey" for node in lookups))
        self.assertEqual(len(fk_plans), 1)
        fk_lookups = message_nodes(fk_plans[0])
        self.assertTrue(fk_lookups)
        self.assertTrue(
            all(node["Node Type"] in ("Index Scan", "Index Only Scan") for node in fk_lookups),
            fk_lookups,
        )
        self.assertTrue(all(node["Index Name"] == "messages_pkey" for node in fk_lookups))

    async def test_unvalidated_dangling_external_reference_aborts_swap_without_data_loss(self):
        await self.execute("""
            ALTER TABLE external_a2a_requests DROP CONSTRAINT external_a2a_requests_message_id_fkey
        """)
        await self.execute("UPDATE external_a2a_requests SET message_id = 123456 WHERE id = 1")
        await self.execute("""
            ALTER TABLE external_a2a_requests ADD CONSTRAINT external_a2a_requests_message_id_fkey
            FOREIGN KEY (message_id) REFERENCES messages(id) NOT VALID
        """)
        await self.migrate(prepare)
        with self.assertRaisesRegex(RuntimeError, "no stored ULID mapping"):
            await self.migrate(cutover)
        self.assertEqual((await self.execute("SELECT id FROM messages ORDER BY id"))[0][0], 1)
        self.assertEqual(
            (await self.execute("SELECT message_id FROM external_a2a_requests WHERE id = 1"))[0][0],
            123456,
        )
        self.assertEqual(
            await self.execute("""
                SELECT column_name FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = 'external_a2a_requests'
                    AND column_name = 'message_ulid'
            """),
            [],
        )

    async def test_downgrade_explicitly_refuses_unsafe_rollback(self):
        with self.assertRaisesRegex(RuntimeError, "forward-only"):
            await self.migrate(downgrade=True)


if __name__ == "__main__":
    unittest.main()
