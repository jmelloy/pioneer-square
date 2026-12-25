# Task-log conversation timeline profile (#1822)

## Recommendation

**Use bounded chronological per-task reads together with `(task_id, timestamp, id)` if optimization is authorized. Do not ship an index-only change as the latest-page fix.** The index helps selective older-page predicates, but does not provide chronological ordering across multiple task IDs. Restructuring alone still scans/sorts each task's full matching history and can be slower.

Investigation only: no application, schema, or test changes. All experimental DDL and query variants ran in an isolated disposable database. Findings follow [#1820](https://github.com/jmelloy/pioneer-square/issues/1820) and address only [#1822](https://github.com/jmelloy/pioneer-square/issues/1822).

## Query and indexes inspected

Source revision: `0bdfc825`.

- [Timeline query](https://github.com/jmelloy/pioneer-square/blob/0bdfc825/backend/routes/conversations.py#L750-L815): fetches up to 100 logs ordered by `(timestamp DESC, id DESC)`, separately from Messages, then merges the two bounded sources. SQL `LIMIT 100` bounds the result, not the work below the final sort.
- [Visibility and legacy deduplication](https://github.com/jmelloy/pioneer-square/blob/0bdfc825/backend/routes/conversations.py#L64-L103): joins Tasks for guild ownership, filters allowed levels and nonblank lines, and anti-joins legacy activity Messages by task/time/sender or artifact content.
- [Primary conversation lookup](https://github.com/jmelloy/pioneer-square/blob/0bdfc825/backend/models.py#L30-L42): scalar earliest binding ordered by `(created_at, conversation_id)`. A secondary conversation binding does not qualify a task.
- [TaskLog indexes](https://github.com/jmelloy/pioneer-square/blob/0bdfc825/backend/models.py#L775-L801): single-column owner indexes, `(task_id,id)`, `(worker_id,id)`, `(agent_id,id)`, and partial line FTS GIN. None orders one task's logs by timestamp. The existing `(task_id,id)` still serves ID-based task-log replay; do not replace it with the proposed chronological index.
- Fresh `alembic upgrade head` and `pg_indexes` agree on these indexes. This does not establish which migrations/indexes are present or valid in production.

## Method

PostgreSQL 18.3 on local Apple ARM64; default planner settings, JIT on, 128 MB shared buffers, 4 MB work_mem, UTC session. A fresh database was migrated through repository Alembic head. No production database was accessed.

Compiled the current query directly from its SQLModel predicates. Compared four combinations: current query/existing indexes, current query/new index, per-task LATERAL top-100/existing indexes, and LATERAL/new index. The experimental inner query retains **all visibility, deduplication and cursor predicates before its per-task limit**. The outer query keeps Task guild and primary-conversation selection, sorts candidates chronologically and takes 100. No planner hints or disabled join strategies.

Four synthetic workload shapes:

| Shape | Target tasks | Target logs | Legacy activity Messages |
|---|---:|---:|---:|
| Single long task | 1 | 20,000 | 0 |
| Multiple long tasks | 16 | 160,000 | 0 |
| Many shorter tasks | 100 | 100,000 | 0 |
| Legacy-heavy | 16 | 160,000 | 144,000 |

Each also has 20 unrelated tasks with 1,000 logs each and one secondary binding into the target conversation. Rows have ~224-character lines and 1 KB data strings. IDs are not chronological; timestamps tie across tasks. Level/blank filters remove 12% of logs. Legacy-heavy data has worker Message matches for 90% of raw target logs. This deliberately stresses the existing deduplication path rather than assuming it is free.

Ran latest-page and older-page predicates. The older boundary is `2026-01-01T00:08:20Z`, source 0, ID 1,000,000,000: a synthetic log-side boundary, not an endpoint cursor-validation test. It retains roughly 2.5%, 5%, or 50% of raw target history depending on shape. Each measurement is the median of five `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` execution times after one warm-up. Asserted exact result/payload/order equality between the two query shapes in all 16 shape/index/page combinations; each returned 100 rows.

Repeated execution is not a fully cached benchmark: the wider datasets exceed shared_buffers. Shared reads can be served by the OS cache; these are not measured physical-device reads. Timings are local server execution only, excluding network, API serialization and the separate Message query. Planner choices depend on data/statistics; these are workload-shape experiments, not production latency predictions.

## Measurements

Latest-page median server execution, milliseconds:

| Shape | Current | Index only | Restructure only | Both |
|---|---:|---:|---:|---:|
| Single long task | 4.85 | 5.31 | 22.12 | **0.09** |
| Multiple long tasks | 67.19 | 67.91 | 107.62 | **1.29** |
| Many shorter tasks | 46.81 | 37.77 | 70.58 | **8.21** |
| Legacy-heavy | 476.90 | 492.36 | 80.81 | **22.46** |

Older-page median server execution, milliseconds:

| Shape | Current | Index only | Restructure only | Both |
|---|---:|---:|---:|---:|
| Single long task | 2.78 | 0.22 | 3.08 | **0.12** |
| Multiple long tasks | 40.84 | 3.78 | 46.35 | **1.33** |
| Many shorter tasks | 33.79 | 21.82 | 49.93 | **9.96** |
| Legacy-heavy | 69.53 | 23.64 | 61.37 | **11.18** |

### What does the work?

For the 16-task, 160,000-log latest page:

- Current plan: 16 bitmap scans visit **10,000 raw logs/task**. Visibility filtering leaves 140,800 logs for the anti-join and final top-N sort. The log-producing nested loop takes ~48 ms, versus ~13 ms added by final sorting; the sort is not the only or primary work. The anti-join's empty Message input is scanned once in this plan.
- Index-only plan: still uses the task-ID bitmap path and sorts **140,800** eligible logs. Its work and time are essentially unchanged. A task-leading B-tree cannot supply the global timestamp order across all tasks to this unchanged plan.
- Both: backward chronological index scans emit 100 eligible logs/task, filtering about 13 additional raw rows/task. Only **1,600** candidates enter the final sort. The median plan has **1,902 shared hits, 0 reads**, versus **66 hits, 26,793 reads** for the current query.
- Older-page index-only plan does use the new index to restrict timestamp ranges, but still sorts **7,040** qualifying logs. The tuple predicate is retained as a filter while the index condition uses `timestamp <= boundary`; do not assume the full mixed-source cursor tuple is an exact index bound.

Legacy-heavy latest page:

- Current: scans the same 160,000 raw logs, performs **140,800 Message index probes**, and evaluates primary-binding lookup **124,800 times** during successful legacy matching. Only 16,000 unduplicated logs reach the sort. The anti-join dominates: the log-producing nested loop finishes around 52 ms, while the anti-join finishes around 475 ms.
- Both: still needs **13,952 Message probes**, scanning about 991 raw logs/task to find 100 eligible unduplicated entries. Primary-binding lookup within legacy matching becomes a per-task initplan (16 executions). This explains why it remains materially slower than the no-legacy case even after restructuring.
- Thus the bottleneck is **unbounded candidate processing before LIMIT**, including deduplication, not merely a missing sort index. No measured basis here for adding a separate Message/dedup index before reducing candidate volume.

The candidate index occupied ~1.6 MB, 7.2 MB and 4.8 MB for the single, multiple and many-task datasets respectively (including background logs). These are index sizes, not migration duration or write-overhead measurements.

## Targeted follow-up plan, not implementation

1. Resolve target tasks once, retaining guild ownership and **earliest binding** semantics; do not substitute arbitrary membership or filter out finished/archived history.
2. For each eligible task, apply cursor, allowed-level, nonblank and legacy-dedup predicates, then ordered top-100. Merge those candidates with global log top-100, then retain the existing Message/log merge and payload behavior. Per-task top-100 is sufficient: a task's 101st eligible row already has 100 eligible rows ahead of it in the total log order.
3. Pair this query shape with `(task_id,timestamp,id)`. A normal ascending B-tree supports the required backward scan. Retain the existing ID-pagination index. Avoid including wide line/data payloads without further evidence.
4. Keep `_conversation_logs` semantics shared without imposing timeline limits on its search/participants callers. Preserve signed cursor validation, source ordering (logs before Messages at equal timestamps), ID tie-breaking and artifact deduplication. Existing [activity tests](https://github.com/jmelloy/pioneer-square/blob/0bdfc825/backend/tests/test_conversation_activity.py#L517-L709) cover important contracts.
5. Before shipping, repeat EXPLAIN with deployed PostgreSQL/settings and production-like task fanout, timestamp ties, legacy density, hidden-line density and payload sizes. Extend correctness tests to cover positive/negative cursor ties, task visibility/security and high duplicate/filter rates. Verify index validity after any separately authorized migration.

**Remaining limit:** candidate output is at most `100 × eligible tasks`, not constant work per conversation. Hidden/duplicated rows can force more scanning, and tasks with fewer than 100 eligible rows may exhaust their histories. The outer task/binding selection is also unbounded in guild task count. The 100-task case already costs more than the 16-task case after optimization. No claim of bounded worst-case database work.

## Evidence and reproduction

Published task artifacts: `results.csv`, `plans.json` (full median plans including buffers), `queries.json` (exact compiled variants), `profile-script.txt`, `indexes.txt`, `environment.json`, and this report.

For reproduction, use a **new disposable PostgreSQL 18 database only**, migrate from `backend/` with `DATABASE_URL=postgresql+asyncpg://localhost:55482/task_log_profile python -m alembic upgrade head`, then run the saved script from the repository root after configuring its disposable connection/socket paths. The script truncates fixture tables with CASCADE and creates/drops the experimental index; never run against an existing/shared database. Start from a fresh migrated database rather than reusing previous fixture statistics.

No production plans, endpoint benchmarks, cold-cache tests, concurrent-load tests, write-overhead benchmarks or application test suite runs were performed. SQL result-equivalence checks passed; they do not replace the future implementation's API regression tests.
