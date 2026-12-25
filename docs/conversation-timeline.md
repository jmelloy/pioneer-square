# Conversation timeline log retrieval

Implemented for #1825, following the synthetic profiling in #1822.

`backend/routes/conversations.py::list_conversation_messages` reads Messages and
TaskLogs separately and merges their latest 100 entries. Task-log retrieval now:

1. Starts from this conversation's `conversation_tasks` bindings.
2. Keeps guild-owned tasks whose earliest binding is this conversation, ordered by
   binding `created_at`, then `conversation_id`. Archived bindings still count.
3. Uses a LATERAL chronological read per task, applying cursor, visibility and
   legacy-Message suppression **before** `ORDER BY timestamp DESC, id DESC LIMIT 100`.
4. Takes the global log top 100, then merges with the Message top 100 as before.

Rows below a task's top 100 cannot enter the global top 100. At most `100 × eligible tasks`
candidates reach the global log sort; this does **not** bound rows examined
when hidden or duplicate logs must be skipped. Large task fanout remains a limit.

Legacy suppression uses the known conversation ID instead of repeatedly resolving
its primary binding for each log. Worker mirrors still match sender/task/time,
regardless of content or multiplicity. API mirrors still require an exact
`Artifact: ` line. No historical rows are deleted or rewritten. Shared discovery
and participant queries retain their existing primary-binding semantics.

Migration `20261225_000000` creates `(task_id, timestamp, id)` concurrently, then
concurrently removes the redundant task-only index. `(task_id, id)` remains for
insertion-order log replay. Downgrade restores the task-only index first. Deploy
the migration before the query: the LATERAL shape without its index can be slower.

## Local validation

Disposable PostgreSQL 18.3, freshly migrated UTF8 database, UTC timezone, synthetic
16-task history with 160,000 physically interleaved logs, nonchronological IDs,
timestamp ties and 10% hidden logs. Median `EXPLAIN (ANALYZE, BUFFERS)` execution
milliseconds over five warm samples after warm-up; both variants have the new index:

| Workload | Original retrieval, latest page | Bounded retrieval, latest page |
| --- | ---: | ---: |
| No legacy mirrors | 56.96 ms | 0.77 ms |
| 90% of timestamp groups mirrored by worker Messages | 346.98 ms | 23.75 ms |

Exact log ID/timestamp/content/order equality passed on the latest page and two
subsequent log-cursor pages for both workloads. Raw plans and the reproduction
script are attached to the implementation task log. These are synthetic warm-cache
query measurements, not endpoint/load, production, or migration write-cost results.
No production data was accessed.

Executable coverage lives in `backend/tests/test_conversation_activity.py` and
`backend/tests/test_task_log_timeline_index.py`: multi-task ordering and signed
cursor pagination, filters before limits, legacy duplicate semantics, primary and
archived binding precedence, cross-guild isolation, indexed per-task limits and a
migration round trip. The indexed-limit regression test also fails when the original
route is restored as a negative control.

Validation: 211 targeted tests passed; the full backend suite passed with 2,917
passed and 2 skipped (unchanged base: 2,912 passed and 2 skipped). Ruff lint and
format checks passed. For isolated local runs, set `PYTHON_DOTENV_DISABLED=1` and
point **both** `TEST_DATABASE_URL` and `DATABASE_URL` at a disposable UTF8/UTC
PostgreSQL database; this prevents parent-directory `.env` configuration from
changing test behavior.
