# Message and task-log ULIDs: additive rollout

## Phase 1: expand (this change)

Run the normal deployment migration, `alembic upgrade head`, from `backend/` with
`DATABASE_URL` configured. No maintenance flag, tagged migration or stopped writers
is required.

Revision `20261226_000000` adds `ulid varchar(26) COLLATE "C" NULL` to `messages`
and `task_logs`. Each column is added **without a default**, then its default is
set to `pioneer_ulid()`. Adding a volatile default in the same `ADD COLUMN`
statement would rewrite existing rows; the two-step DDL avoids that. Historical
rows remain NULL. There is no UPDATE, backfill, index build, uniqueness check or
NOT NULL validation scanning the existing tables.

PostgreSQL still takes brief ACCESS EXCLUSIVE DDL locks on the two tables, held
until the migration transaction commits. These metadata-only changes do not
rewrite the heaps or their indexes, but can wait behind long-running transactions
and temporarily block readers/writers. Monitor lock waits during deployment; this
is not a lock-free migration or a guarantee of zero interruption.

The database owns generation, so raw SQL inserts and old ORM versions that know
nothing about `ulid` receive values when they omit the column. Current ORM fields
are nullable and declare the same server default. Explicit SQL NULL is still
allowed; this phase does not enforce that every future row has a ULID.

The generator uses the current database clock in milliseconds for the high 48
bits, with a random 80-bit starting point plus a shared, non-cycling bigint
sequence for the low bits. It emits 26-character Crockford Base32 ULIDs, with no
extension or new application dependency. Clock rollback can affect chronological
ordering; callers must continue using the existing integer IDs and ordering.
There is no unique index on `ulid` in this phase.

**Unchanged:** integer primary keys, identity/serial defaults, all existing
indexes and foreign keys (including `external_a2a_requests.message_id`), API
payloads/cursors, WebSocket messages and clients. The new columns are internal
rollout data, not replacement identifiers yet. Deploy the migration before the
new ORM models; old application replicas remain compatible afterward.

Downgrading this phase drops only the new columns and generator objects. It
preserves existing integer IDs, data and references, but discards any generated
ULIDs. Roll back the application models before downgrading the schema.

## Later phases (separate changes)

1. Backfill NULL ULIDs in bounded, resumable batches outside Alembic, with explicit
   operational controls. Do not add a full-table backfill to deployment migrations.
2. Verify coverage and uniqueness, then add any required indexes concurrently and
   validate constraints in a separately planned rollout.
3. Switch reads, references, APIs and clients only after compatibility work and
   validation. Any eventual primary-key/FK conversion and integer-column removal
   belongs to a later contract phase, not this migration.

No batch script, index creation, key conversion or API/client change is included
in phase 1.
