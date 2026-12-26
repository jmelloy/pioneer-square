# Message and task-log ULID backfill

This is the **second step**, after deploying the schema PR that adds nullable
`messages.ulid` / `task_logs.ulid` (`VARCHAR(26) COLLATE "C"`),
`pioneer_ulid_encode(numeric)`, and `pioneer_ulid()` defaults for new inserts.
No Alembic migration runs this data backfill. Integer primary keys, references,
and API IDs remain unchanged.

## Run

Use the existing Python environment with SQLAlchemy and asyncpg installed.
Explicitly set `DATABASE_URL` to the intended PostgreSQL database; the script
never loads `.env` or chooses a database for you. The database role needs SELECT
and UPDATE on the selected tables and EXECUTE on the encoder function.

```bash
export DATABASE_URL='postgresql+asyncpg://USER:PASSWORD@HOST/DATABASE'
python scripts/backfill_message_log_ulids.py --batch-size 1000
```

**Running the command writes immediately.** By default it processes `messages`,
then `task_logs`. To operate on just one allowlisted table:

```bash
python scripts/backfill_message_log_ulids.py --table task_logs --batch-size 500
```

Batch sizes must be 1–10000. Each table captures its minimum and maximum integer
ID once, then walks NULL rows in ID order using keyset pagination, with at most
one batch of row locks per transaction. Every batch writes only where
`ulid IS NULL`; existing ULIDs are never overwritten, including any populated
by an earlier integer-only backfill.

Historical ULIDs use `messages.created_at` or `task_logs.timestamp`:

```sql
pioneer_ulid_encode(
    floor(extract(epoch FROM historical_timestamp) * 1000) * power(2::numeric, 80)
    + id::numeric
)
```

The high 48 bits contain UTC epoch milliseconds, flooring sub-millisecond
precision. The low 80 bits contain the old positive integer ID, a deterministic
unique tie-breaker within each table when timestamps share a millisecond.
**ULID order follows historical timestamps and may differ from integer-ID
order.** Batching still follows integer IDs for efficient, finite scans.
Timestamp offsets are normalized by PostgreSQL's `timestamptz` epoch extraction.

NULL timestamps and timestamps outside `0 <= epoch_ms < 2^48` fail the batch:
the encoder rejects out-of-range values, and the script maps NULL timestamps
to a negative value to trigger that same rejection. No substitute date is
written. Repair invalid source dates before rerunning; earlier committed
batches remain intact.

Each batch commits independently and prints the committed count, cumulative
updates, and last integer ID. Interrupting or encountering an error rolls back
the active transaction, not earlier committed batches. Rerun the same command
to resume: non-NULL rows are skipped, so no checkpoint file is needed. A restart
rescans the integer index but does not rewrite completed rows.

The script waits on locked rows rather than skipping them. A 5-second local
lock timeout aborts the command with a nonzero exit status instead of silently
claiming completion. Resolve contention and rerun; decreasing batch size can
reduce lock duration. It does not automatically retry or spin on empty batches.

## Completion and cutover gate

The captured maximum ID makes each table's run finite during live writes.
The final `remaining_null` count covers **all IDs**, including any later NULL
inserts outside that bound. A nonzero count produces exit status 1: rerun and
investigate writers explicitly inserting NULL instead of using the new default.
Errors also exit nonzero; there is no completion claim for a failed table.

**Deploy phase 3 only after this phase has run and both NULL counts are zero.**
A successful command only reports count snapshots, not a constraint preventing
future NULLs or duplicates. If using `--table`, the other table has not been
checked. Independently verify both on the intended database immediately before
cutover:

```sql
SELECT 'messages' AS table_name, count(*) AS remaining_null
FROM messages WHERE ulid IS NULL
UNION ALL
SELECT 'task_logs', count(*) FROM task_logs WHERE ulid IS NULL;
```

Run one operator instance at a time to avoid unnecessary contention. Batches still
consume CPU and storage I/O and generate WAL and dead tuples; monitor disk space,
replica lag and application latency, and stop/reduce batch size if needed. This step
neither changes APIs nor enforces NOT NULL; those are separate rollout steps.

## Phase-3 handoff

Follow the full [cutover runbook](message-log-ulids.md#phase-3-incompatible-keyapi-cutover)
for format/uniqueness checks. First run `alembic upgrade 20261227_000000` while
old compatible replicas are live: this prepares checks/concurrent indexes but
keeps integer keys. After preparation succeeds, stop all old backend replicas
and database writers, then run `alembic upgrade head` for the short atomic swap
(`20261227_000001`). Start only matching phase-3 code afterward. The usual
migration-before-service-roll pipeline is **not safe** for the swap. There is no
Alembic `-x` maintenance flag or deployment tag; writer shutdown is an operational
prerequisite only for the final incompatible revision. A fresh empty database
can upgrade directly to head before starting the matching application.

Phase 3 builds indexes concurrently, validates constraints before its brief
locked key swap, renames integer IDs to retained `legacy_id` columns and promotes
the **stored** ULIDs to `id`. External A2A references are copied by joining to
`messages`, never by reconstructing ULIDs from timestamps or integer references:
existing generated ULIDs intentionally remain different from backfilled values.
The cutover is forward-only, with historical legacy mappings retained for
separately planned recovery/cleanup.
Legacy columns become nullable without identity/default allocation; new rows
leave them NULL, so integer sequence exhaustion cannot break ULID inserts.

This backfill script is **pre-cutover only**. Do not run it after phase 3, when
`id` is a ULID and the separate `ulid` column no longer exists.

## Focused checks

```bash
python -m unittest discover -s scripts -p 'test_backfill_message_log_ulids.py'
```

These tests connect only to `localhost:5433/pioneer_test` with the repository's
test credentials, create a unique disposable schema per test, and drop only
that schema. They do not load application configuration or connect to the app
database on port 5434. They apply the real ULID schema migration to minimal
schema-local tables and test historical timestamp encoding and chronological
ordering, same-millisecond ID tie-breakers, UTC offsets, sub-millisecond flooring,
invalid timestamp rejection, preservation of generated insert ULIDs, batching,
resumption, lock timeouts, finite scans, and rollback.
