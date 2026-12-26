# Message and task-log ULIDs: staged rollout

## Phase 1: expand

Revision `20261226_000000` adds nullable `ulid varchar(26) COLLATE "C"` to
`messages` and `task_logs`, without a default in the ADD COLUMN statement, then
sets `DEFAULT pioneer_ulid()` separately. Historical rows remain NULL; this
avoids the heap rewrite a volatile default on ADD COLUMN would cause.

This additive revision can use the normal migration-before-roll deployment,
without stopped writers or a special Alembic flag. It takes brief ACCESS
EXCLUSIVE DDL locks until its transaction commits, but does not scan/backfill
historical rows or build indexes. Old replicas continue using integer IDs;
omitted ULIDs receive database-generated values, while explicit NULL is allowed.

The generator emits 26-character Crockford Base32 ULIDs using the current
millisecond clock, a random 80-bit starting point and a shared non-cycling bigint
sequence. Clock rollback can affect chronological ordering. Phase 1 does not
change integer primary keys, foreign keys, indexes, APIs or cursors.

## Phase 2: backfill outside Alembic

Follow [message-log-ulid-backfill.md](message-log-ulid-backfill.md). The batched
script fills only NULLs using each row's source timestamp (`messages.created_at`
or `task_logs.timestamp`) for the ULID's millisecond timestamp and its integer ID
for the low-bit, same-millisecond tie-breaker:

```sql
pioneer_ulid_encode(
    floor(extract(epoch FROM source_timestamp) * 1000) * power(2::numeric, 80)
    + id::numeric
)
```

Existing non-NULL generated ULIDs are preserved, even when their generation time
differs from the row's source timestamp. Backfilled ordering is timestamp-first,
not global integer-ID order; retain the source timestamp for full event-time
precision. Run and verify phase 2 on the intended database **before deploying
phase 3**; deployment migrations do not perform this backfill.

## Docker Compose bootstrap

For a **fresh, empty PostgreSQL database**, create `.env` as described in the
[README quickstart](../README.md#quickstart-with-docker-compose), then run:

```bash
docker compose run --rm --build backend sh -c 'cd backend && alembic upgrade head'
docker compose up --build
```

The one-off command starts PostgreSQL and waits for its configured health check.
It overrides the backend command to migrate without starting `pioneer serve`.
Normal startup repeats the completed migration check safely. A new installation
can also use `docker compose up --build` directly. No maintenance flag is needed.

**Existing deployments must not use this bootstrap as an online upgrade path.**
Complete the backfill and follow the phase-3 prepare → stop → swap → start
procedure below. The old rewrite/`ulid_maintenance` instructions are obsolete;
no bypass flag replaces the required deployment coordination.

## Legacy SQLite databases

The SQLite-to-PostgreSQL importer has been retired and removed from this repository.
The former README recipe, which said to upgrade to head and then run
`scripts/migrate_sqlite_to_postgres.py`, is not a supported migration path. Do not
copy a script from an old checkout and run it against the current schema.

Keep the original SQLite database and a verified backup unchanged. There is no
validated historical-release import procedure maintained here; a migration of old
SQLite data needs a separately reviewed, version-specific import plan. This ULID
rollout assumes an existing PostgreSQL database or a fresh PostgreSQL installation.

## Phase 3: incompatible key/API cutover

Two ordinary revisions follow `20261226_000000` in the same phase-3 release:
`20261227_000000` prepares validated checks and concurrent indexes **online**,
while integer IDs remain canonical; `20261227_000001` performs the incompatible
key swap after old replicas/writers stop. The swap promotes the existing ULID
columns, without casting/re-encoding or rewriting either large table:

| Table | Final key/reference | Retained mapping |
| --- | --- | --- |
| `messages` | `id varchar(26) COLLATE "C"` primary key | nullable `legacy_id` integer |
| `task_logs` | `id varchar(26) COLLATE "C"` primary key | nullable `legacy_id` integer |
| `external_a2a_requests` | nullable `message_id varchar(26) COLLATE "C"` FK | nullable `legacy_message_id` integer |

The new primary keys are NOT NULL, retain `DEFAULT pioneer_ulid()`, and have
validated canonical ULID checks (`ck_messages_id_ulid`, `ck_task_logs_id_ulid`).
Integer `legacy_id` columns retain historical values only. Their identity/default
and NOT NULL requirements are removed; new ORM inserts leave them NULL and no
longer depend on integer sequence capacity. Dropping an identity removes its
owned sequence; old serial sequences can remain unused until later cleanup.
Legacy mappings are recovery data, not a public integer-ID compatibility API.
New external audit rows may also have NULL `legacy_message_id`.

### Required deployment sequence

A fresh **empty** database can use normal `alembic upgrade head` and then start
the phase-3 application: there are no historical rows to backfill or old replicas
to drain. Existing databases require the staged procedure below.

1. Deploy phase 1 and run phase 2 to completion on **both** tables. Check NULL,
   format and uniqueness results below. Take/verify a recoverable backup and
   schedule a coordinated cutover window.
2. With `DATABASE_URL` explicitly configured, run **only online preparation**
   from `backend/`, while the old compatible backend is still serving:

   ```bash
   alembic upgrade 20261227_000000
   ```

   This revision keeps integer IDs/defaults/FKs intact and permits old writers
   that omit `ulid` to continue inserting. It now rejects explicit NULL/invalid
   ULIDs, so correct such writers first. Concurrent index creation can take
   substantial time and disk; monitor I/O, WAL, replica lag and long-running
   transactions. Complete this work **before** the outage window.
3. **Stop all old backend replicas and other database writers before the swap.**
   Drain requests/background tasks and pause producers/reconnecting workers as
   needed. Keep old replicas stopped; old code cannot run against the final
   schema, and the scheduler must not restart it. Run the short cutover:

   ```bash
   alembic upgrade head
   ```

   With preparation already applied, revision `20261227_000001` checks catalog
   readiness and performs the locked metadata/FK swap, without rebuilding large
   indexes or rescanning large tables. There is **no** `-x` maintenance option,
   tag or feature flag; writer shutdown is an operational prerequisite.
4. Start only the matching phase-3 backend/API and clients, then resume traffic
   and workers. Verify string ULID message/log IDs, log pagination and external
   A2A replay/reference behavior before ending the cutover window.

**The normal migration-before-service-roll pipeline is insufficient for the
swap:** it leaves incompatible old replicas live during/after the schema change.
Use online prepare → coordinated stop → swap → start instead. Do not run
`upgrade head` online against an existing deployment merely because the first
revision is online-compatible.

Before the cutover, all counts in these checks must be zero:

```sql
SELECT 'messages' AS table_name,
       count(*) FILTER (WHERE ulid IS NULL) AS remaining_null,
       count(*) FILTER (WHERE ulid !~ '^[0-7][0123456789ABCDEFGHJKMNPQRSTVWXYZ]{25}$') AS invalid
FROM messages
UNION ALL
SELECT 'task_logs', count(*) FILTER (WHERE ulid IS NULL),
       count(*) FILTER (WHERE ulid !~ '^[0-7][0123456789ABCDEFGHJKMNPQRSTVWXYZ]{25}$')
FROM task_logs;

SELECT 'messages' AS table_name, count(*) AS duplicate_groups
FROM (SELECT ulid FROM messages WHERE ulid IS NOT NULL GROUP BY ulid HAVING count(*) > 1) d
UNION ALL
SELECT 'task_logs', count(*)
FROM (SELECT ulid FROM task_logs WHERE ulid IS NOT NULL GROUP BY ulid HAVING count(*) > 1) d;
```

### Transaction and lock boundaries

The preparation revision `20261227_000000` is deliberately **not one atomic
transaction**:

- Entry into Alembic's autocommit block commits any preceding transaction.
  Preflight NULL/format checks run as standalone statements, leaving no scan
  transaction open when DDL locks are requested. Missing/invalid backfill fails
  without changing key columns.
- Each `ADD CHECK ... NOT VALID` commits before its separate `VALIDATE
  CONSTRAINT` statement. Adding a check briefly takes ACCESS EXCLUSIVE;
  validation scans under SHARE UPDATE EXCLUSIVE, not that exclusive lock.
  Validated checks prevent later NULL/invalid ULIDs. Constraints already added
  or validated by an interrupted attempt are reused.
- Both ULID unique indexes and all six id-dependent composite replacement
  indexes are built **CONCURRENTLY**, committing individually. Existing valid
  preparation indexes are reused; invalid indexes left by failed/interrupted
  builds are dropped concurrently and rebuilt, not silently skipped with
  `IF NOT EXISTS`. Duplicate ULIDs fail the unique build before the key swap.

The swap revision `20261227_000001` is a separate atomic transaction:

- Catalog-only checks require both validated preparation checks on each table
  and all eight valid/ready preparation indexes, including unique PK candidates.
  Missing preparation fails before taking the exclusive table lock.
- The transaction acquires ACCESS EXCLUSIVE on `messages`, `task_logs` and
  the tiny `external_a2a_requests` table, with a five-second lock timeout. It
  sets NOT NULL using the validated proof checks (no heap scan), renames
  integer `id` to `legacy_id` and `ulid` to `id`, and attaches the prebuilt
  unique indexes as primary keys. Legacy integer allocation is disabled and
  `legacy_id` becomes nullable. Original PK/FK names are reflected before this
  lock, including names retained by historical table-renaming migrations;
  final constraints use canonical names. It replaces old composite indexes by
  renaming their prebuilt counterparts to the original ORM names. No large-table index
  is built under this lock. Payloads, unrelated indexes and both FTS indexes
  are unchanged; the large-table heaps are not rewritten.
- The small external audit table is updated under the final lock by **looking
  up each integer `message_id` through the old messages PK and copying its stored
  ULID**, using a correlated scalar subquery instead of a join plan that might
  scan the large messages table. A guard aborts the swap if any original
  non-NULL reference maps to NULL, including corrupted/unvalidated old FK state.
  Reconstructing ULIDs from integers or timestamps would corrupt references to post-phase-1
  messages, whose ULIDs were generated rather than backfilled. Existing NULL
  references remain NULL. After swapping reference columns, the migration
  analyzes only the tiny audit table before restoring/validating the FK so its
  anti-join plan favors new-PK index probes instead of scanning all messages.
  Local PostgreSQL tests with 20,002 messages verify old-PK mapping lookups and
  new-PK lookups for the equivalent FK validation query. This is plan evidence,
  **not production timing or a universal planner guarantee**: rehearse on a
  restored production-sized database and revisit FK validation if the audit
  table stops being tiny or planner/statistics behavior changes.
- The swap and Alembic revision update commit together. A failure during the
  swap rolls it back; already committed preparatory checks/indexes remain.
  The preparatory session lock timeout is restored; the final timeout is local
  to its transaction.

### Failure recovery and later cleanup

On NULL/invalid/duplicate failures during online preparation, the integer schema
remains compatible with old replicas. Correct the underlying data deliberately
(do not blindly overwrite stored ULIDs), finish/reverify backfill if needed, and
rerun `alembic upgrade 20261227_000000`. A failed/interrupted preparation has not
advanced its revision marker; committed checks/indexes can be reused.

After stopping writers for the swap, leave them stopped on failure while
checking the schema and Alembic revision state. The swap is transactional; retry
`alembic upgrade head` after resolving the cause. Missing/corrupt preparation
metadata requires investigation, not proceeding with an unvalidated swap. Do not
restart old replicas unless you have confirmed the swap did not commit. If it
did commit, complete the phase-3 deploy.

Downgrade is explicitly refused: rollback requires a coordinated backup restore
or a separately reviewed reverse migration using retained historical mappings
and a new integer allocation strategy for rows written after cutover (whose
`legacy_id` is NULL). Do not deploy old code as an application
rollback against this schema. Dropping legacy columns/sequences and retiring
the historical encoder are **later cleanup work**, not part of this revision.
Do not rerun the phase-2 backfill script after cutover; the old column names and
integer-key contract no longer exist.

### API and client compatibility

- Persisted message/log IDs and paging cursors are ULID strings, not JSON numbers.
- Omit the log `cursor` parameter for the first page; subsequent pages use the
  returned `next_cursor`. Numeric cursors, **including `0`**, are rejected.
- Conversation history uses an exclusive timestamp `since` boundary, not
  `before_id` or ID pagination. Preserve the exact returned timestamp string
  when resuming. Message IDs are bare ULIDs; task-log-backed activity uses
  `log:<ULID>` to distinguish the two source tables. See
  [conversation timeline](conversation-timeline.md).
- Deploy the matching web bundle and updated iOS app. Reload cached browsers
  and discard saved numeric cursors. Old iOS clients decoding integer IDs must
  update before using the phase-3 API.
- Conversation/task/worker/guild identifiers are unchanged. The stable
  `/task/:id/log` permalink is unchanged because task IDs are unaffected.
  External A2A/Discord IDs are unrelated.

### Focused database checks

```bash
python -m unittest discover -s scripts -p 'test_message_log_ulid_cutover.py'
```

The tests connect only to `localhost:5433/pioneer_test` using repository test
credentials and disposable unique schemas, never the app database. They apply
phase 1 and the real batched phase-2 backfill, including generated ULIDs, then
exercise the cutover, stored FK mapping, types/defaults/constraints, concurrent
index preparation/retry, historical noncanonical constraint names, old-writer
compatibility after preparation, exhausted integer sequences, swap readiness and
rollback, indexed mapping/FK-validation plans, dangling-reference protection, and
unchanged heap/FTS relation files.
