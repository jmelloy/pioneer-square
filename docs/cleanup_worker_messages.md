# Redundant worker Message cleanup

This optional, operator-run storage cleanup requires **#1804 deployed everywhere**:
conversation history must already project TaskLogs, with negative log IDs. There is
no migration, startup hook, or automatic deletion. Development/tests use only the
PostgreSQL test database on :5433; do not run development cleanup against the app
DB on :5434 or production.

1. Take and verify a restorable database backup. Confirm the intended
   `DATABASE_URL` explicitly in the operator shell (same setting as the backend;
   do not print credentials). Deploy #1804 before proceeding.
2. Schedule a maintenance/off-peak window. Apply takes PostgreSQL write-excluding
   table locks on messages, task_logs, tasks, conversation_tasks, conversations,
   and external_a2a_requests. This **blocks application writers**, not ordinary
   reads, during each batch of at most 100 candidate Messages. Each batch commits
   separately; a 5-second lock-acquisition timeout aborts rather than waiting
   indefinitely. This is not a zero-impact online cleanup.
3. From the repository root, in the installed Python environment, review counts:
   ```sh
   python scripts/cleanup_worker_messages.py --guild <guild-slug>
   ```
   Dry-run is the default and performs no writes. Omit `--guild` to scan all
   non-deleted guilds. Reports contain counts, not message/log contents.
4. With the same database and guild selection, explicitly apply:
   ```sh
   python scripts/cleanup_worker_messages.py --guild <guild-slug> --apply
   ```
   Apply re-reads and revalidates every candidate under locks in the same
   transaction as deletion; it does not trust a previous dry-run. On any error,
   the current batch rolls back, earlier committed batches remain. Fix contention
   or the underlying error and rerun; the script is idempotent. Counts can change
   between dry-run and apply. There is no force mode, vacuum, or sequence reset.

Only unambiguously redundant worker activity Messages are removed: exact
same-guild primary conversation, task, timestamp, sender, line, valid JSON detail,
level, and supported metadata, with one eligible log and no other suppressing
Message. API/human/Foreman messages, author-attributed/unknown metadata, malformed
JSON, orphan/mismatched/rebound bindings, and referenced A2A messages are retained.
Conservative skips are expected, not a reason to loosen checks on a live DB.
TaskLogs, artifacts, and foreman_turns are never modified by this script.

Visible conversation content is preserved, but deleted historical **positive
Message cursors/IDs become negative TaskLog IDs**. Old positive `before_id` cursors
can return 404; reload conversation history to obtain new cursors. Raw `meta`
serialization and equal-timestamp ordering can also change. This only preserves
the current conversation-history view, not legacy consumers of raw Message rows.
Reverting the deletion requires restoring the backup.
