# Bounded log retrieval — technical plan for #1620

Status: proposed design; no implementation or contract approval.

Issue: https://github.com/jmelloy/pioneer-square/issues/1620
Related requirement: https://github.com/jmelloy/pioneer-square/issues/1269
Source revision inspected: `5ce48f1e27248ac21e368010c18f66a19a142d6c`.

## Recommendation

Use mandatory, server-bounded cursor pages for all three log endpoints. Load the
newest page first, return its rows in ascending log-ID order, and let users navigate
older/newer pages. Keep the stable `/task/:id/log` URL and GitHub membership checks.
Do not delete saved output, silently return only the last N lines, or automatically
fetch every page into an array. Streaming is useful for a future explicit export,
not as a replacement for interactive pagination.

This is a design document, not an accepted specification. No repository-designated
SCEN/SPEC/TEST index was found in the inspected file inventory; this plan does not
invent one. Pagination changes the API response and initial visible history, so
those observable changes need approval before implementation.

## Current implementation and evidence

The source links below are pinned to the inspected revision.

| Surface | Current behavior | Pressure or risk |
| --- | --- | --- |
| [`backend/routes/tasks.py:56–82`](https://github.com/jmelloy/pioneer-square/blob/5ce48f1e27248ac21e368010c18f66a19a142d6c/backend/routes/tasks.py#L56-L82), `_fetch_log_rows` | Selects timestamp, line, worker, agent, data and level for a task; orders by `TaskLog.id ASC`; calls `result.all()`; decodes every `data` JSON into `detail`. No LIMIT. | All selected raw payloads, decoded objects and response dictionaries can coexist; response serialization adds further allocations. |
| `tasks.py:141–160`, `/guilds/{guild}/tasks/{task}/logs` | Checks membership and task ownership, including archived tasks; delegates to `_fetch_log_rows`; returns an array. | One request grows with the entire task history. |
| `tasks.py:163–210`, `/guilds/{guild}/logs` | Duplicates selection/decoding; chooses task, else worker, else agent. Worker branch includes only `task_id IS NULL`; agent branch includes task-associated lines. No LIMIT. | Worker/agent lifetime history is unbounded. Membership is checked for the URL guild, but the actual log predicates do not enforce that guild's ownership. |
| `tasks.py:533–584`, `/api/task/{task}/log` | Resolves guild from task, enforces membership, returns metadata plus all logs. `updated_at` comes from the final fetched row, or task creation. | Full history needed even to display metadata; pagination must not make `updated_at` depend on the selected page. |
| [`frontend/src/stores/tasks.ts:60–82`](https://github.com/jmelloy/pioneer-square/blob/5ce48f1e27248ac21e368010c18f66a19a142d6c/frontend/src/stores/tasks.ts#L60-L82) | `fetchTaskLogs` receives the whole array, maps and filters it, then replaces the task cache. | Browser response parsing, transformation arrays and reactive cache all scale with total history; replacement can overwrite WebSocket arrivals. |
| `frontend/src/stores/agents.ts:253–290` | Worker fetch stores all rows. Agent fetch maps all rows before slicing to 2,000. | Client-side slicing does not limit backend or transfer/parse memory. Live buffers have separate 500-entry caps. |
| `frontend/src/views/TaskLogView.vue:119–143` | Loads metadata and complete logs in one JSON request. | Stable viewer holds the whole history. |
| `frontend/src/components/IssueViewer.vue:307–341` | Fetches whole task logs directly, independently of the task store, and caches per expanded task. | Multiple expanded tasks multiply browser memory. |
| `frontend/src/components/LogPane.vue:99–104,162–188` and `log-pane/LogList.vue` | Pane dispatches to task/worker/agent stores. LogList filters, groups and renders the loaded array; it is not a virtualized list. | More loaded rows mean more grouping work, intermediate objects and DOM. Index-based expansion state needs reset or stable IDs when pages change. |

`frontend/src/utils/api.ts` uses `res.json()`; switching the server to streaming a
single giant JSON array would not make these consumers incremental.

[`backend/models.py:712–726`](https://github.com/jmelloy/pioneer-square/blob/5ce48f1e27248ac21e368010c18f66a19a142d6c/backend/models.py#L712-L726)
has an integer primary key, nullable task ID, timestamp, line, worker ID, agent ID,
text JSON data and level. Logs have no direct guild ID. Existing migrations add
single-column task/worker/agent indexes (`20260605_000000_add_database_indexes.py`
and `20260714_000000_add_task_logs_worker_agent_indexes.py`), not the proposed
filter-plus-ID indexes. Runtime database configuration is PostgreSQL-oriented
(`backend/database.py`); performance verification must use PostgreSQL rather than
relying on older SQLite architecture prose.

`backend/ws_handlers.py:614–663` persists terminal output and commits before
broadcast, but `TerminalOutputMsg` has no persisted log ID
(`backend/ws_types.py:118–129`). A timestamp/line pair is not a unique identity.

Adjacent exposure: `backend/routes/debug.py:399–403` also fetches every task log
before building a multi-source debug timeline. It is not a consumer of the three
routes, so changing their helper will not fix it. Track a separate bounded timeline
contract; do not claim that #1620 bounds every log reader in the application.

## Proposed HTTP contract

Apply one page contract to:

- `GET /guilds/{guild_id}/tasks/{task_id}/logs`
- `GET /guilds/{guild_id}/logs?worker_id=...` (and agent/task selectors)
- `GET /api/task/{task_id}/log` (retains its `task` metadata object)

Example response (IDs are illustrative):

```json
{
  "logs": [{"id": "4201", "timestamp": "2026-01-01T00:00:00Z", "line": "...", "detail": null}],
  "older_cursor": "<opaque cursor or null>",
  "newer_cursor": "<opaque cursor or null>"
}
```

Other existing log fields stay intact, including level and scope fields. Expose the
persisted ID as a decimal string in JSON/cursors to avoid JavaScript numeric
precision assumptions. The first two endpoints change from arrays to envelopes;
the stable endpoint keeps `task` and `logs` and adds the cursors.

- Start with `limit=200`, minimum 1, maximum 500. Validate with FastAPI query
  constraints; reject invalid sizes with 422 rather than allowing an unlimited mode.
  These are proposed starting values, not measured optimal settings.
- No cursor means newest page. Query descending, keep at most `limit` rows, then
  reverse those rows for chronological display.
- Older cursor: `id < boundary`, descending scan. Newer cursor: `id > boundary`,
  ascending scan. Use strict inequalities, never OFFSET or timestamp-only cursors.
- Fetch at most `limit + 1` rows to detect continuation in the requested direction;
  discard the sentinel before JSON detail decoding. If advertising a reverse cursor,
  use a bounded EXISTS probe to confirm it. Do not COUNT the entire history.
- Cursor contains a version, direction, boundary ID and canonical scope (guild,
  selector kind and ID). Encode it opaquely with strict size/type validation. Reject
  malformed or mismatched cursors with 400. Encoding is not authorization; reapply
  all scope and membership predicates on every request, even for a modified cursor.
- Keep existing selector precedence (`task_id`, then worker, then agent) for
  compatibility, and bind the cursor to the resulting effective selector. Preserve
  worker `task_id IS NULL` semantics. Do not add another independent filter behavior.
- Empty history returns `logs: []` and null cursors. An exhausted valid direction
  returns an empty page, not a 404. Include page cursors before client visibility
  filtering; a page of hidden entries must not falsely signal end-of-history.
- Keep existing 401/403 membership behavior, 404 for unknown task/guild, and archived
  task accessibility. No page fetch may turn off authentication.

### Ordering and concurrent appends

For fixed saved data, traversing older pages from the tail reaches every row exactly
once, including equal timestamps and gaps in IDs. New appends with higher IDs do
not shift older page boundaries; users can return to Latest or request newer pages.
There is no open transaction spanning HTTP requests and no promise of a frozen
snapshot of an actively changing log.

PostgreSQL sequence allocation is not commit ordering: a lower ID can commit after
a higher-ID page was read. Keyset pagination alone cannot guarantee an exactly-once
snapshot under arbitrary overlapping transactions. Explicitly retain this limit:
refresh/restart traversal exposes late commits; after writers quiesce, a fresh full
traversal must retrieve all saved rows. Test this separately from ordinary append
stability. If a frozen, complete point-in-time export is required, design it as a
separate export/snapshot feature, not an undocumented promise of the cursor API.

`task.updated_at` must be derived independently with a scoped `ORDER BY id DESC
LIMIT 1` timestamp query, falling back to `created_at`. Preserve its current meaning
(timestamp of greatest-ID row), rather than changing it to MAX(timestamp).

## Authorization must remain attached to the data query

The guild-wide route currently allows a foreign identifier to select logs despite
membership in only the URL guild. Pagination must not copy this gap into a shared
helper. Add regression coverage and notify maintainers of this related finding.

Resolve the selected entity in the authorized guild first. For task rows require
`Task.guild_id == guild_pk`; for worker-only rows require a matching Worker guild;
for agent rows require a matching Agent guild. Also enforce task ownership on
associated task log rows rather than treating worker/agent selection as blanket
access to any task. Return 404 for an entity outside the URL guild, and apply the
same rules to continuation/EXISTS/metadata queries. Do not trust cursor scope or
caller-supplied IDs as proof of ownership.

There is no immutable log guild field today. Before implementing these joins, audit
worker/agent deletion and reassignment: task-linked history can use Task ownership,
while orphaned non-task logs may lack verifiable ownership. Never bypass checks to
expose them. If historical attribution must survive owner removal/movement, a
separate reviewed migration adding immutable log guild attribution is needed; do
not guess ownership or delete those rows as part of pagination.

## Browser loading and live output

Use explicit page navigation as the smallest memory-bounded UI: **Older**, **Newer**,
and **Latest**, with a clear “showing a page of saved output” notice. Replace the
visible historical page instead of retaining every visited page. This keeps the
whole saved history reachable without making browser memory proportional to it.
No automatic fetch-until-exhausted loop and no unbounded page cache.

Keep a separate bounded live tail while the user reads history; arrivals must not
move their page. Latest refreshes the authoritative tail. Retain existing live
buffer bounds (task 2,000; agent/worker 500) unless profiling justifies changing them.
Evict inactive history pages on pane close/scope change; limit IssueViewer caching
to its active task page rather than accumulating one page for every visited task.

For safe live/history reconciliation:

1. Add an optional **server-assigned** `logId` to outbound `TerminalOutputMsg`, filled
   from the persisted row after commit; do not accept an incoming ID as authority.
   Carry it through frontend WS types, allowed-field lists and `LogEntry` mapping.
2. Deduplicate and order persisted entries by log ID, not text/timestamp. Nonpersisted
   events without IDs remain transient in the live buffer. Audit all constructors of
   `TerminalOutputMsg`; only persistence owners can provide an ID.
3. Never let an in-flight historical fetch overwrite live output. Keep page and tail
   state separate. Discard stale responses using the existing guild-generation guard
   plus a per-entity/page request generation or AbortController (`api` accepts a
   RequestInit signal). Reset all cursors on guild/entity change. Retry failed pages
   without clearing the currently visible page.
4. Reset index-based expansion state on page replacement and only auto-scroll in
   Latest when already at the bottom. Page-local tool-turn grouping may split a turn;
   label it as partial rather than inventing global turn counts. Preserve accessible
   Pi dialog handling and do not let switching history pages discard an active dialog;
   feed active UI events from the live buffer, independently of the historical page.

The stable viewer remains read-only; it can use Latest refresh rather than gaining
a new WebSocket connection. Keep login callback handling and the canonical link.

## Query and payload performance

With N matching rows, P page size and average payload B, current application memory
is O(N × B), plus JSON object/serialization overhead. SQL LIMIT makes a request
O(P × B) instead; overlapping requests multiply that bound. Browser grouping/rendering
becomes O(P + bounded live tail), not O(N). These are complexity estimates, not RSS
measurements. Response compression does not reduce pre-serialization allocations.

Add B-tree indexes matching keyset queries:

- `(task_id, id)` for task pages and latest metadata.
- `(agent_id, id)` for agent pages.
- `(worker_id, id) WHERE task_id IS NULL` for worker-only pages.

Keep index definitions synchronized in `backend/models.py` and a new Alembic
migration. Use representative `EXPLAIN (ANALYZE, BUFFERS)` results to decide whether
existing single-column indexes can be removed; do not drop them blindly. Avoid
including large line/data fields in indexes. Assess concurrent index creation for
production (Alembic autocommit handling), migration lock duration, disk and write
amplification; do not block a busy log table during an ordinary deploy by accident.

**Row bounds are not byte bounds.** `line` and `data` have no size cap. A single large
tool payload can still dominate a 200-row page; paging is a history-growth fix, not
a hard RSS ceiling. Preserve details in the first rollout and measure payload sizes.
If oversized rows dominate, prefer a separately approved summary-page plus
on-demand detail endpoint, or byte-aware pages, over silent truncation. A byte-aware
scheme must avoid first fetching P giant payloads and must allow a single oversized
entry to be retrieved separately so cursor progress cannot stall. Existing image
externalization reduces some payloads but explicitly retains raw images on storage
failure (`handle_terminal_output`); do not assume every row is small.

### Why not the alternatives?

- **Fixed last-N query only:** protects memory but strands older output; rejected.
- **OFFSET pages:** increasing scans and unstable offsets with inserts; rejected.
- **One streamed JSON array:** may reduce serialization buffering only with a real
  DB streaming cursor, but `res.json()` still accumulates it and the UI remains huge.
- **NDJSON/SSE for interactive history:** adds framing/retry/backpressure/connection
  lifecycle work without solving retained browser memory. Existing WS supplies live
  output; cursor pages are simpler for historical navigation.
- **Optional export later:** an authenticated NDJSON or text download can use bounded
  keyset batches, serialize incrementally and close DB sessions between batches.
  Never wrap `.all()` in `StreamingResponse`. Handle cancellation and slow clients
  without holding a pool connection indefinitely. Specify append/snapshot semantics
  separately. No export endpoint is necessary to complete this issue.

## Planned file changes

| Files | Planned responsibility |
| --- | --- |
| `backend/routes/tasks.py` | Replace `_fetch_log_rows` and duplicated guild decoder with one scoped bounded page reader; add validated parameters/envelopes, ID fields, cursor handling and independent latest-activity lookup. Keep decoding behavior for malformed `data`. |
| `backend/models.py`, `backend/alembic/versions/<new migration>.py` | Composite/partial index definitions and safe upgrade/downgrade; no log retention changes. |
| `backend/ws_handlers.py`, `backend/ws_types.py` | Return server-owned persisted IDs on terminal-output broadcasts. |
| `frontend/src/types.ts` | Log ID and page types, optional WS log ID, corresponding inbound allowed-field list. |
| `frontend/src/stores/tasks.ts`, `frontend/src/stores/agents.ts` | Cursor/request state per scope, one historical page plus bounded live tail, retry/stale-response handling, ID reconciliation. Reuse existing mapping/filter conventions; no generic paging framework needed. |
| `frontend/src/components/LogPane.vue`, `frontend/src/components/log-pane/LogList.vue` | Accessible page controls, loading/errors, stable history/live selection and correct scroll/expansion/dialog behavior. Keep LogList's renderer bounded by its input. |
| `frontend/src/views/TaskLogView.vue` | Consume paged metadata/log envelope; page controls and Latest refresh; preserve stable URL, auth and metadata. |
| `frontend/src/components/IssueViewer.vue` | Replace direct array fetch with page-aware loading; bounded active-task cache and stale-response protection. |
| Backend tests below | Replace array expectations and add page/authorization/concurrency checks. |
| Frontend tests and fixtures below | Update all mock response shapes and exercise navigation/live races. |

No worker protocol change is required: workers may ignore the optional outbound ID.
No new dependency, background export job or log deletion is proposed.

## Verification and rollout

1. **Backend correctness:** extend `backend/tests/test_task_log_view.py` and
   `test_task_finished_at.py`; add focused guild/task pagination tests. Cover 0, 1,
   P, P+1 and multiple pages; both directions; identical timestamps; sparse IDs;
   exact complete traversal after quiescence; invalid limits/cursors/scope reuse;
   malformed detail JSON; archived tasks and empty-history metadata fallback.
2. **Authorization:** 401/403/404 behavior on every page; member of guild A requesting
   guild B's task/worker/agent through A; cursor reuse across guilds and selector
   kinds; task-less worker lines and agent task lines. Check continuation probes
   and metadata cannot reveal foreign rows.
3. **Concurrent writes:** append higher IDs between page requests and verify older
   pages have no shifts/duplicates. Use two transactions committing out of sequence
   to document refresh semantics. Extend `test_terminal_output_ws_routing.py` to
   assert committed server IDs and optional-field backward compatibility.
4. **Frontend:** extend `stores/__tests__/tasks.spec.ts`, `agents.spec.ts`,
   `guildSwitch.spec.ts`, `views/__tests__/TaskLogView.spec.ts`; add coverage for
   IssueViewer/LogPane page controls. Test slow page responses plus WS arrivals,
   repeat fetches, entity/guild switch, retry, hidden-only pages, bounded retained
   arrays, scroll position, page-boundary grouping, active Pi dialogs and stable-link
   login. Update `frontend/tests/e2e/typography-fixture.ts` and any array mocks;
   review `backend/tests/test_artifacts.py` stable-viewer assertions.
5. **Performance:** compare 10k/100k/1m-row histories with identical distributions
   of small and large payloads on PostgreSQL. Measure endpoint peak RSS, response
   bytes, p50/p95 latency, event-loop responsiveness and query plans at first/deep
   pages; test 1/10/30 concurrent readers against active writers (current pool is
   10 plus 20 overflow). Measure browser retained heap/DOM after repeated page
   navigation and many task switches. Report actual results, not invented targets.
   Acceptance: no log query reads more than P+1 full payload rows, history size alone
   does not grow per-request/retained UI memory, and no deep-page OFFSET/sort over
   all matching payloads. Calibrate latency/RSS budgets on deployment hardware.
6. **Rollout:** approve the response/UX contract and ownership handling first; ship
   indexes, then coordinated backend/frontend pagination. If old browser bundles
   must coexist, temporarily offer a bounded legacy-shaped page plus a new envelope
   mode and visibly prompt refresh—never retain an unbounded compatibility branch.
   Remove transitional mode after clients refresh. Exercise stable URLs before
   release; monitor response sizes/latency, backend RSS and pool wait time.

## Decisions required before implementation

- Approve tail-first navigation, envelope shape, default 200/max 500 and bounded
  historical page replacement rather than ever-growing “Load all” arrays.
- Confirm ownership policy for orphaned/moved worker/agent history and prioritize
  the guild-route authorization gap; this plan does not claim it is fixed.
- Accept live pagination's non-snapshot semantics, or separately scope a stronger
  consistent-export requirement.
- Measure whether very large individual payloads require lazy detail retrieval in
  this rollout. Row pagination alone is not a strict byte-memory guarantee.

No code, database migration, tests or benchmark were executed as part of this
analysis. Evidence is source inspection and the two GitHub issues, not production
profiling or an exploit test.
