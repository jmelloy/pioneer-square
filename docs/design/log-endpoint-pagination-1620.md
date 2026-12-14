# Log endpoint pagination (#1620)

Implementation notes for issue #1620. The design document referenced in the task
was absent from the implementation checkout.

## API

These endpoints accept `cursor` (default `0`) and `limit` (default and maximum
`1000`, minimum `1`):

- `GET /guilds/{guild_id}/tasks/{task_id}/logs`
- `GET /guilds/{guild_id}/logs?task_id=...|worker_id=...|agent_id=...`
- `GET /api/task/{task_id}/log`

Each returns `{ "logs": [...], "next_cursor": 123 }`. The stable task-log endpoint
also returns its existing `task` metadata. `next_cursor: null` means no further
page was available when the query ran. Clients must retain the same endpoint and
filters while following a cursor. Invalid limits and cursors return HTTP 422.

The two guild endpoints previously returned arrays. This is a response-shape
change; all in-repository consumers now follow pages automatically.

## Ordering and queries

Pages use `TaskLog.id > cursor`, ascending ID order, and fetch at most `limit + 1`
rows. The extra row determines whether another page exists; the cursor identifies
the last returned row, not the lookahead row. Equal or delayed timestamps do not
change traversal order. Appends between page requests with IDs above the cursor
remain eligible, including appends older than the current page by timestamp.
Pages are live reads, not a fixed snapshot or a subscription to future output.

Authorization and ownership checks run on every request, before the log query.
Cursors convey no access rights. Guild filter precedence remains task, then
worker, then agent; worker logs still exclude task output.

Composite indexes on `(task_id, id)`, `(worker_id, id)`, and `(agent_id, id)` support
filtered keyset queries. The migration builds them concurrently to avoid blocking
log writes. Stable-view `updated_at` uses the newest saved log, not the page tail.

## Consumers and memory

Task, worker, agent, issue, and permalink views load one page at a time. Stores
check guild generation before applying each page and stop traversal after a guild
switch. Completed pages are displayed while later pages load. Agent logs retain
the existing 2000-line display cap.

This bounds rows materialized per backend request, not total browser history or
individual log-line size. Task and worker views still retain fetched history.

## Verification

- `backend/tests/test_guild_logs.py`: all five endpoint/filter paths, page sizes,
  replay ordering, complete traversal, delayed-timestamp appends, authentication,
  ownership, parameter validation, and the default page bound.
- `backend/tests/test_task_log_view.py`: metadata, archived tasks, membership,
  and latest-activity metadata across pages.
- `frontend/src/stores/__tests__/logPagination.spec.ts`: incremental display,
  ordered accumulation, termination, and guild-switch isolation.
- `frontend/src/views/__tests__/TaskLogView.spec.ts`: permalink pagination.
