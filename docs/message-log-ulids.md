# Message and task-log ULIDs (#1829)

## Storage and generation

Migration `20261226_000000` changes only `messages.id`, `task_logs.id`, and the
referencing `external_a2a_requests.message_id`. IDs are uppercase, 26-character
Crockford Base32 ULIDs stored as `varchar(26) COLLATE "C"`. Primary keys, covering
indexes, FTS indexes, null references and row contents are retained; PostgreSQL
rebuilds indexes affected by the column type change. The foreign key is removed
and restored inside the same locked transaction. Old serial/identity sequences
are removed. ORM models and raw SQL inserts use the same database default.

The repository uses stock `postgres:18` images and managed RDS PostgreSQL, not a
custom extension-enabled image. The local image's `pg_available_extensions` has
no ULID extension. Rather than require an unverified RDS extension or change the
container image, two small PostgreSQL functions implement encoding/generation.
No new Python or server extension dependency is required. This deliberately does
not use pg-ulid's native binary type; text IDs use more index/storage space.

`pioneer_ulid()` combines the database wall clock (48-bit milliseconds) with a
randomly seeded 80-bit counter. A shared, non-cycling bigint sequence increments
that counter across backend processes and both tables. This preserves allocation
order within a millisecond instead of randomly reordering same-millisecond log
pages. Sequence headroom is reserved when choosing the seed. Do not reset this
sequence or replace the function independently of the database. Physical backup
and logical dump/restore must include its state and the functions. Application
roles distinct from the migration owner need USAGE on the sequence and EXECUTE
on both functions, plus their normal table privileges. IDs are not secret tokens.

As with the old sequence cursors, allocation order is not transaction commit
order: concurrent uncommitted inserts are not a snapshot guarantee. ULID clock
ordering also assumes a nondecreasing database wall clock. Explicit imported IDs
can be outside allocation order. This change does not introduce a durable event
stream or stronger cursor isolation.

## Historical data

Old nonnegative integer IDs are encoded directly into the zero-timestamp ULID
range, for example `32` becomes `00000000000000000000000010`. This deterministic
mapping preserves numeric ID ordering and permits the foreign key to be converted
without a permanent mapping table. IDs are unique per table, just as before;
historical IDs may match between the two tables. New generated IDs sort after
all historical rows. The historical ULID timestamp is **not** the creation time:
continue using `messages.created_at` / `task_logs.timestamp` for event time.
Backfilling from those timestamps would reorder existing ID-paged logs.

## API and clients

- Persisted message IDs and log-page cursors are strings, not JSON numbers.
- Omit the log `cursor` parameter for the first page. Subsequent pages use the
  returned `next_cursor` ULID. Old numeric cursors are rejected.
- Conversation `before_id` is a message ULID or `log:<ULID>` for task-log-backed
  activity. The prefix replaces the old negative numeric log IDs and avoids
  collisions between the two source tables. Preserve it unchanged when paging.
- Conversation, task, worker and guild identifiers are unchanged. Task log
  permalink paths remain unchanged. Remote A2A/Discord IDs are unrelated.
- Deploy the web bundle and updated iOS application with the backend. Reload
  cached browser clients and discard saved numeric paging cursors. Old iOS
  clients decoding these fields as integers need an update before this rollout.
- Maintenance exporters, guild copying and cleanup use string IDs. The old
  SQLite importer targets an obsolete schema and is not supported against this
  schema; import into its compatible historical release before upgrading.

## Deployment checklist

1. Rehearse on a production-sized restored backup. Record row counts for both
   tables and null/non-null A2A reference counts; retain a verified full backup
   and rollback application images. Budget disk for table/index rewrites and WAL,
   replica lag, and extra text index space. No production timing is claimed here.
2. Stop backend replicas (including embedded Foreman/background writers),
   standalone proxies and workers, and block incoming HTTP/WebSocket traffic.
   The usual ECS migration-before-service-roll alone is **not sufficient**:
   old replicas must not continue reading/writing this incompatible schema.
3. Run `alembic -x ulid_maintenance=1 upgrade head` once from `backend/` with the
   migration role. The explicit flag confirms that writers and old replicas are
   stopped; without it this revision fails before changing data. Do not add this
   flag to normal automated deployments. The usual pipeline will fail safely at
   this revision until an operator performs the maintenance migration. After it
   succeeds, normal deployments can resume. This revision takes ACCESS EXCLUSIVE
   locks on both tables and the referencing
   table. Use an operator-chosen lock/statement timeout based on rehearsal; an
   error rolls this revision back transactionally. Do not cancel just because a
   large rewrite takes time. Earlier migrations may have their own autocommit
   boundaries; inspect Alembic revision/index state before retrying a failed
   multi-revision upgrade.
4. Compare recorded row/reference counts, check the FK is validated and IDs match
   `^[0-7][0-9A-HJKMNP-TV-Z]{25}$`, then run `ANALYZE messages; ANALYZE task_logs;`.
   Verify application-role function/sequence privileges if roles differ.
5. Start only the updated backend and matching clients. Check chat creation,
   historical conversation paging, task/agent/guild log paging, A2A replay
   records and worker log ingestion before reopening traffic.

This migration is intentionally forward-only: generated ULIDs cannot fit the
former integer columns. `alembic downgrade` fails before altering data. Rollback
requires restoring the **entire** pre-migration database backup and the previous
application/client release while writers remain stopped. Do not cast/truncate
ULIDs to integers, regenerate IDs, or restore just one table. Any writes accepted
after the backup must be reconciled separately before rollback.

No designated specification root or artifact rules were found. This is the
issue's implementation/deployment documentation, not a new specification system.
