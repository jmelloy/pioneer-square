# Redundant worker Message cleanup

This optional, operator-run storage cleanup requires **#1804 deployed everywhere**:
conversation history must already project TaskLogs. After #1829, projected log IDs
use `log:<ULID>` rather than negative integers; see the
[ULID compatibility guide](message-log-ulids.md). There is no migration, startup
hook, or automatic deletion in this cleanup. Development/tests use only the
PostgreSQL test database on :5433; do not run development cleanup against the app
DB on :5434 or production.

1. Take and verify a restorable database backup. Confirm the intended
   `DATABASE_URL` explicitly in the operator shell (same setting as the backend;
   do not print credentials). Deploy #1804 before proceeding.
2. Prefer an off-peak window. Apply selects at most 100 candidate Messages per
   batch with `FOR UPDATE OF messages SKIP LOCKED`, then commits each batch
   separately. Only those Message rows are explicitly locked; other tables are
   read-only and unrelated writes can continue. Writes/references to selected
   Messages can wait until that batch commits. A 5-second lock timeout aborts
   other lock waits; this is not a zero-impact cleanup.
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
   Apply revalidates every candidate; it does not trust a previous dry-run. A
   conditional DELETE rechecks the validated Message and exact raw TaskLog,
   current same-guild primary binding, visibility, and absence of other
   suppressors/references at that DELETE's statement snapshot. Changed or missing
   replacements/bindings are retained. Other tables are **not globally stabilized**:
   changes after that snapshot, including future log retention or rebinding, can
   change conversation history independently of cleanup.

   Each committed batch immediately prints visited, actually deleted, skipped,
   and cumulative counts (no contents). On any error, the current batch rolls
   back; earlier committed batches and their progress reports remain. Fix the
   underlying error and rerun; the script is idempotent. Counts cover only visited
   candidates, not all guild Messages. Apply skips locked rows without counting
   them, and advances its ID cursor past them; they need a later rerun. Each guild
   scan has a fixed upper Message ID, so newer inserts also wait for a rerun.
   Dry-run does not lock rows, so its counts can differ. There is no force mode,
   vacuum, or sequence reset.

Only unambiguously redundant worker activity Messages are removed: exact
same-guild primary conversation, task, timestamp, sender, line, valid JSON detail,
level, and supported metadata, with one eligible log and no other suppressing
Message. API/human/Foreman messages, author-attributed/unknown metadata, malformed
JSON, orphan/mismatched/rebound bindings, and referenced A2A messages are retained.
Conservative skips are expected, not a reason to loosen checks on a live DB.
TaskLogs, artifacts, and foreman_turns are never modified by this script.

Conversation history now displays both legacy Messages and their TaskLog projections.
Cleanup removes the duplicate Message entries; the **`log:<ULID>` TaskLog projection IDs**
remain. Timestamp-based `since` boundaries remain valid; clients caching Message IDs
should reload conversation history after cleanup. Cleanup retains its conservative
checks, including retaining pairs with other matching Messages. Legacy consumers
of raw Message rows will no longer find deleted entries.
Reverting the deletion requires restoring the backup.
