# Guild log ownership enforcement

## Status and scope

Proposed design only for [issue #1613](https://github.com/jmelloy/pioneer-square/issues/1613).
No application code or tests are changed by this document. Source inspected at
`5ce48f1e27248ac21e368010c18f66a19a142d6c`.

Goal: require the object selected by `GET /guilds/{guild_id}/logs` to belong to
the guild in the URL before retrieving its logs. “Ownership” here means guild
association, not the identity of the human who registered a worker or created a task.
Any existing authorized guild member retains access to that guild's logs.

No repository-designated SCEN/SPEC/TEST index or artifact rules were found in the
inspected documentation. This is a proposed implementation plan based on the issue
and source evidence, not an accepted specification or proof that the defect is fixed.

## Findings and source evidence

### Missing object authorization

[`backend/routes/tasks.py`](../../backend/routes/tasks.py), `get_guild_logs`
(lines 163–213 at the inspected revision), uses `Depends(require_member())`.
[`backend/auth_deps.py`](../../backend/auth_deps.py), `require_member` and
`ensure_membership`, authenticate the bearer session and check membership of the
**URL guild**. They do not inspect `task_id`, `worker_id`, or `agent_id` query parameters.

The handler checks that the guild slug exists, then selects `TaskLog` rows using
only the selected identifier:

| Branch, in priority order | Current log predicate | Missing check |
| --- | --- | --- |
| `task_id` | `TaskLog.task_id == task_id` | `Task.id == task_id` and `Task.guild_id == guild_pk` |
| `worker_id` | `TaskLog.worker_id == worker_id` and `TaskLog.task_id IS NULL` | `Worker.id == worker_id` and `Worker.guild_id == guild_pk` |
| `agent_id` | `TaskLog.agent_id == agent_id` | `Agent.id == agent_id` and `Agent.guild_id == guild_pk` |

A user who belongs to guild A can therefore request `/guilds/A/logs?task_id=<B-task>`
(and similarly a B worker or agent) and retrieve B's matching rows if the identifier
is known. Membership of B is never required. This is a broken object-level
authorization / cross-guild disclosure, not a missing login check.

[`backend/models.py`](../../backend/models.py) defines `Task`, `Worker`, and `Agent`
with globally unique string primary keys and integer `guild_id` foreign keys.
`TaskLog` has no guild column: `task_id` is an optional foreign key, while
`worker_id` and `agent_id` are optional indexed strings without foreign keys.
Checking for a log's existence cannot establish guild ownership.

### Existing safe patterns and callers

- `get_task_logs` in [`backend/routes/tasks.py`](../../backend/routes/tasks.py)
  resolves the URL slug through `get_guild_pk`, checks task ID **and** guild PK,
  returns `404 Task not found` on mismatch, then calls `_fetch_log_rows`.
  It intentionally permits finished tasks.
- `get_task_log_page` in the same file resolves a task's guild and calls
  `ensure_membership` before reading logs. Its stable `/api/task/{task_id}/log`
  interface is unrelated to the vulnerable query handler and needs no change.
- [`frontend/src/stores/agents.ts`](../../frontend/src/stores/agents.ts),
  `fetchWorkerLogs` and `fetchAgentLogs`, call the affected route with one filter
  and already catch request failures. No frontend change is needed.
- [`frontend/src/stores/tasks.ts`](../../frontend/src/stores/tasks.ts) and
  [`frontend/src/components/IssueViewer.vue`](../../frontend/src/components/IssueViewer.vue)
  use the separate task-specific log endpoint. Keep these callers unchanged.
- [`backend/tests/test_task_finished_at.py`](../../backend/tests/test_task_finished_at.py),
  `test_get_task_logs_accessible_after_finish`, covers access control and finished
  task readability for that separate endpoint. No direct `get_guild_logs` regression
  coverage was found in the searched backend tests.

Related [issue #1269](https://github.com/jmelloy/pioneer-square/issues/1269)
requires protected, stable task-log links; this fix must not change those URLs.

## Proposed implementation

Keep the fix local to `get_guild_logs`; no new authorization framework is needed.

1. Retain `Depends(require_member())`. Object ownership supplements guild membership;
   it does not replace it or broaden accepted credentials.
2. Retain the current missing-filter guard and `400 Specify worker_id, agent_id, or task_id`.
   Resolve the URL slug using the existing `get_guild_pk(db, guild_id)` helper instead
   of the handler's slug-only existence query. Preserve `404 Guild not found`.
3. In each existing filter branch, before executing the log query, select the matching
   object ID with both its ID predicate and its `guild_id == guild_pk` predicate.
   Use `Task`, `Worker`, or `Agent` respectively; add `Worker` and `Agent` imports.
4. If the scoped lookup yields no object, raise `HTTPException(404, ...)` using
   `Task not found`, `Worker not found`, or `Agent not found`. Use exactly the same
   response for an unknown identifier and an identifier belonging to another guild.
   Do not perform a global existence lookup to distinguish them.
5. Only after that lookup succeeds, execute the existing `TaskLog` query with its
   existing selected-ID predicate. Preserve the worker branch's `task_id IS NULL`:
   worker logs are not a request for every task run by that worker.
6. Leave ordering (`TaskLog.id ASC`), output fields, JSON `data` to `detail` decoding,
   and malformed-data behavior unchanged. Do not replace the task branch with
   `_fetch_log_rows`: that helper omits `task_id` from the result, unlike this route.

The ownership lookup follows the established task-log pattern. Because object IDs
are primary keys, it adds one indexed object lookup per successful request and
requires no migration, backfill, new index, dependency, or configuration.

### Compatibility and error contract to preserve

| Request by a member of URL guild A | Planned result |
| --- | --- |
| A object with matching logs | `200`, unchanged matching rows |
| A object with no logs | `200 []` |
| B object or nonexistent object | `404`, same resource-specific error |
| No nonempty filter | Existing `400` |
| Multiple nonempty filters | Preserve `task_id` > `worker_id` > `agent_id` precedence |
| Missing/invalid session | Existing `401` from authentication |
| Authenticated nonmember of URL guild | Existing `403` from membership |
| Missing URL guild, authenticated caller | Existing `404 Guild not found` |

Validate the **effective** filter only. A valid A worker must not authorize a higher
priority B task in the same request. Conversely, an ignored lower-priority filter
must not change the established selection semantics. Rejecting multiple filters
would be a separate API change and is not proposed here.

Missing objects previously produced an empty result (or matching orphaned rows).
Returning 404 instead is intentional fail-closed behavior. Do not filter ownership
lookups by active task state, `finished_at`, worker online state, or agent online state;
archived tasks and offline retained entities still have legitimate log history.

## Planned file changes

| File | Planned change |
| --- | --- |
| `backend/routes/tasks.py` | Import `Agent`/`Worker`; use `get_guild_pk`; add scoped ownership checks in all three branches; clarify handler docstring. |
| `backend/tests/test_guild_log_ownership.py` (new) | Focused HTTP regression tests using existing database/client helpers and real membership dependencies. |
| `docs/design/1613-guild-log-ownership.md` | This proposed design and its limits. |

Reuse [`backend/tests/helpers.py`](../../backend/tests/helpers.py): `insert_guild`,
`insert_member`, `insert_task`, `insert_worker`, `insert_agent`, `make_auth_token`,
and `_sync_session`. Create `TaskLog` records directly in the focused tests.
No shared fixture, router registration, exports, frontend, worker, or deployment
changes are expected. Keep fixture helpers unchanged unless implementation uncovers
a concrete missing capability.

## Regression and verification plan

Use the real `client` fixture from
[`backend/tests/conftest.py`](../../backend/tests/conftest.py), backed by PostgreSQL.
The fixture does not truncate between individual tests, so use unique slugs and IDs.
Do not override `require_member` or mock object ownership.

Create guilds A and B with **different owners**, and a session for a user who is a
member only of A. `insert_guild` defaults both guilds to `gh-user-test`; leaving that
default in place would weaken the isolation test. Seed each guild with distinct
workers, agents, tasks, and recognizable log lines plus structured `data` sentinels.

Parameterize task, worker, and agent filters where it keeps tests readable:

1. Request each B identifier under A's URL: expect 404, the same error as a missing
   identifier, and no B log line or structured detail in the body. Confirm all three
   cases reproduce disclosure before the fix and pass after it.
2. Request each A identifier: expect 200 and the exact intended rows. Give each object
   multiple rows to check ascending insertion-ID order and unchanged response fields,
   including `task_id`, `level`, and decoded `detail`.
3. Include task-associated and taskless worker rows: the worker filter returns only
   the taskless rows. Include task-associated and taskless agent rows: both remain
   readable through the agent branch when they match that agent.
4. Request existing A objects without logs: expect `200 []`. Request unknown objects:
   expect the corresponding 404, not an empty success. Include orphaned worker/agent
   log identifiers without owner rows to ensure logs alone cannot authorize access.
5. Check finished A task and offline A worker/agent access remains allowed.
6. Check authentication/membership failures and authenticated unknown-guild behavior;
   retain the missing-filter 400 case for an authorized guild member.
7. Check multiple filters: foreign task + local worker returns task 404; local task +
   foreign lower-priority filters returns local task logs; foreign worker + local
   agent returns worker 404; local worker + foreign agent returns local worker logs.
8. Optionally give the same user membership in both guilds and confirm B's objects
   still cannot be requested through A's URL: access is URL-guild scoped, not the
   union of a user's memberships.

At implementation time, start the documented test database and run:

```bash
docker compose up -d postgres-test
cd backend
python -m pytest tests/test_guild_log_ownership.py tests/test_task_finished_at.py tests/test_task_log_view.py
python -m pytest
cd ..
ruff check . --fix && ruff format .
```

Review formatting changes for unrelated edits before publishing. HTTP assertions,
not merely query mocks or status-code checks against empty fixtures, provide proof
that foreign log payloads are no longer exposed. These tests are planned, not run
or added by this documentation task.

## Security considerations and limits

- **Trust boundary:** all query identifiers are untrusted even after login and URL
  guild membership succeed. Never authorize by ID prefix, obscurity, worker `user_id`,
  browser selection, or the presence of rows in `task_logs`.
- **Data exposure:** both `line` and structured `data` may contain repository output,
  tool inputs/results, and task details. Authorization must happen before retrieving
  either, not by filtering the serialized response afterward.
- **Enumeration:** missing and foreign objects get the same status and detail within
  each branch. Do not disclose the owning guild or foreign object metadata. This does
  not promise identical database timing.
- **Fail closed:** deleted/missing owner rows cannot authorize retained taskless logs.
  Offline is different from deleted: retained owners remain readable to their guild.
- **Data-integrity assumption:** this narrowly scoped fix authorizes by the selected
  object's current guild and assumes stored log identifiers refer to that object.
  `TaskLog` has no durable guild attribution for taskless rows. It does not repair
  forged/inconsistent historical associations or independently prove write-path
  integrity. Audit log ingestion separately if that threat is in scope.
- **Concurrency assumption:** the lookup-then-read pattern matches `get_task_logs`.
  It assumes object IDs are not reassigned between guilds while retained logs exist.
  If transfer/reuse is introduced, bind authorization to the read with a scoped
  join/EXISTS and define historical log ownership; a join alone cannot recover a
  taskless row's original guild after ID reuse. No complete mutation-path audit was
  performed for this plan.
- **Operational handling:** this plan does not establish whether anyone exploited the
  bug. Any incident investigation should use restricted audit data and avoid copying
  real private log payloads into a public issue or regression fixture.

## Rollout, non-goals, and completion criteria

Ship the backend checks and regression tests together after review. Deploy normally;
there is no database migration or data rewrite. Verify one authorized local-object
request and one controlled foreign-object request per filter in a test environment.
Rolling back application code would reopen the disclosure, so prefer a forward fix
if a compatibility problem appears.

Non-goals: changing other log routes, adding pagination or redaction, redesigning
membership, adding `TaskLog.guild_id`, auditing every producer, changing multi-filter
precedence, or altering stable task-log links. Those require separate evidence and scope.

Implementation is complete when all three effective filters enforce object-to-URL-
guild ownership, the two-guild tests pass with nonempty foreign log fixtures, existing
same-guild/archived/offline behavior remains intact, and the affected endpoint plus
existing task-log suites pass. This document alone does not close the vulnerability.
