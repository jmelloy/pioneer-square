# Database connection retention investigation

## Conclusion

The initial investigation reproduced connections held across external I/O and nested-session pool starvation. These paths eventually release connections; no permanent connection leak was established. Follow-up implementation removes the reproduced holds and several equivalent setup-transaction holds; see Remediation below.

After implementation, the user reported that a script held a table lock during the incident. That provides an immediate explanation for blocked database work and resulting pool pressure; it was not independently inspected here. These fixes reduce unrelated connection retention but do not release a script's lock or establish that retention caused the reported incident. Incident recovery requires the blocking transaction to end.

The local running backend was healthy in two snapshots: 7 `idle` connections, no `idle in transaction` connections, no open transactions. Local PostgreSQL allows 100 connections. `backend/database.py:9` configures each backend process for 10 pooled connections plus 20 overflow. Retaining up to 10 idle connections after use is normal, not evidence of leakage. Creating a session does not itself check out a connection; executing SQL does.

## Runtime-confirmed findings

### 1. Cache upserts reopen transactions after committing

`backend/db/github_cache.py:79-86` and `:131-138` execute the upsert, commit, then SELECT the row to return it. That final SELECT starts another transaction and checks out a connection. The helper returns with that transaction still open.

`backend/github_sync.py:42-68` alternates HTTP pagination and these upserts. After the first page, subsequent HTTP requests therefore run while a connection is held. The same helpers are used by foreman PR/issue polling and other cache callers. This is a new read transaction after a successful write commit, not necessarily one uncommitted write transaction across the whole sync.

A real asyncpg/SQLAlchemy probe with mocked GitHub responses observed:

| HTTP boundary | Checked out | PostgreSQL state |
| --- | ---: | --- |
| Issues page 1 | 0 | idle |
| Issues page 2 | 1 | idle in transaction |
| PRs page 1 | 1 | idle in transaction |
| PRs page 2 | 1 | idle in transaction |

A probe-only control that ends each helper's trailing read transaction changes every boundary to 0 checked out / `idle`.

**Fix direction:** avoid reopening a transaction merely to return the persisted row, for example by using the upsert's `RETURNING` result before commit. Preserve returned ORM fields and existing conversation-link semantics. Callers that execute their own SELECTs still need separate boundary fixes.

### 2. Repository sync holds a connection while credentials need another

`backend/github_sync.py:73-122` loads checkpoints, guilds, installation bindings and task links, then awaits `_guild_github_token` without ending the read transaction. The helper opens another session (`backend/foreman/tools.py:425`). The outer connection is also held when GitHub sync begins on the OAuth path.

With a one-connection pool and 250 ms checkout timeout, the real nested credential helper cannot obtain a connection and raises `TimeoutError`. Ending the outer read transaction before credential lookup makes the lookup succeed. This deliberately small pool demonstrates the dependency; it does not establish that the deployed 30-slot pool is currently exhausted. Under concurrency the same pattern can consume the available slots.

The outer context manager and the credential helper's `finally` both close their sessions. The problem is overlapping lifetimes, not absent cleanup.

## Other source-confirmed retention paths

These were traced in code, not separately runtime-reproduced:

- **Common tool dispatch:** `backend/foreman/tools.py:3510-3582` executes guild/conversation validation SELECTs, then awaits a nested credential session and the tool handler before closing. `review_pr_internal` performs GitHub calls and LLM inference during that lifetime (`:2925-3009`); `call_agent` also inherits the transaction despite not using the database. Shared guild lookup avoids one SELECT in batches, but conversation validation still opens a transaction. Preserve all authorization checks when shortening the lifetime.
- **Installation-cache lock convoy:** `backend/github_installations.py:23-109` acquires a transaction-scoped advisory lock before token retrieval and paginated GitHub HTTP. Other callers for that installation can hold their own connections waiting for the lock. Even a fresh cache acquires the lock until the caller ends its transaction. The lock protects cache consistency; do not simply remove it.
- **PR and project routes:** `backend/routes/pull_requests.py:119-149,263-308` retains task/token read transactions through GitHub requests. `backend/github_projects.py:208-245` retains guild/token reads while fetching up to 20 project pages. Request dependencies and background context managers eventually close these sessions.
- **WebSocket join replay:** `backend/ws_handlers.py:379-413` reads pending tasks, then awaits `get_guild_pre_agents_prompt`, which opens a separate session (`backend/guild_settings.py:18-25`). This repeats the nested-checkout pattern. The per-frame rollback in `backend/routes/websocket.py:138-144` prevents retention between completed frames, but cannot release a connection while a handler is still waiting.

The ordinary foreman context-loading session closes before the main LLM work (`backend/foreman/runner.py:1804-1869`). Do not characterize all inference or all open WebSockets as connection leaks.

## Reproduction

The diagnostic script is outside the repository at `/tmp/pioneer-db-retention-debug/probe.py`. It uses an isolated, randomly named schema in the local `postgres-test` database on port 5433, creates only fixture tables, mocks external I/O, and drops the schema in `finally`. No production data is changed. Temporary files are not durable regression tests.

Run with the repository's Python environment:

```bash
# Failed before the fix; now succeeds without a control patch.
python /tmp/pioneer-db-retention-debug/probe.py --pages

# Control: end the trailing read transaction; expected success.
python /tmp/pioneer-db-retention-debug/probe.py --pages --release

# Failed before the fix with a nested checkout timeout; now succeeds.
python /tmp/pioneer-db-retention-debug/probe.py --nested

# Control: end the outer read transaction; expected success.
python /tmp/pioneer-db-retention-debug/probe.py --nested --release
```

Both failing cases and both successful controls were run. Separate discovery-boundary checks also showed 1 connection during credential/GitHub waits and 0 after the function returns; ending the initial read transaction changed both waits to 0. Cleanup verification found no remaining probe schemas.

## Remediation

Implemented on `fix/db-connection-retention`:

- Cache upserts use PostgreSQL `RETURNING` before commit, with `populate_existing` so an already-loaded ORM row reflects the update. No post-commit SELECT reopens a transaction; conversation ownership remains first-writer-wins.
- Repository sync ends discovery reads before nested credential lookup, and commits installation resolution before token/repository I/O.
- Tool dispatch ends guild/conversation validation reads before nested credentials and handlers. Validation remains in place; the dispatcher does not commit a handler's writes.
- PR routes release task/token reads before pagination. Project routes release reads before nested credential lookup; shared project sync releases setup reads before fetching pages.
- WebSocket join replay releases its pending-task query before nested prompt lookup and socket sends.

Pool capacity, API contracts, authorization, schema and dependencies are unchanged. Installation-cache advisory-lock refresh behavior is intentionally unchanged; redesigning that consistency mechanism needs separate work.

### Verification

- Six real single-connection-pool regressions in `backend/tests/test_connection_retention.py` failed before their respective fixes and pass afterward: both cache upserts, HTTP pagination, OAuth/App repository sync, and WebSocket join replay.
- 92 tests pass across the connection regressions, dispatch setup/authorization checks, PR/project API routes, cache conversation semantics, remote-agent tools, Sentry tool tracing, token preference and WebSocket PR replay.
- The same 92 tests pass under standard-library `trace` instrumentation. All 14 added executable implementation lines were hit; aggregate executable-line coverage of the seven changed implementation modules is 35.0%, reflecting the large untouched tool/route/handler modules. This is not branch coverage or full-suite coverage.
- Original diagnostic probes (`--pages`, `--nested`, and default) now pass without `--release`: zero checked-out connections at the observed credential/HTTP boundaries; PostgreSQL shows `idle`, not `idle in transaction`.
- Repository-wide `ruff check . --fix`, `ruff format .`, and `git diff --check` pass.

Tests used a separate, newly created local database because the pre-existing `pioneer_test` database records a migration revision absent from this checkout. Three pre-existing `test_github_sync.py` database tests showed local NullPool timeouts during investigation, including a timeout with the original cache helpers substituted. The latest broader run passed 97 tests with one remaining timeout in `test_reconcile_repairs_counts_and_discovers_unlinked_items`; the new constrained-pool sync regressions pass. This baseline test-environment gap remains separate from the fix. The new sync regressions verify persisted checkpoints and remove their own checkpoint rows afterward to avoid affecting existing tests' global checkpoint assertions.

## Remaining work and scope

Deploy and monitor pool checkout timeouts, `pg_stat_activity` state counts, oldest transaction ages, wait events and `pg_blocking_pids(pid)`. Distinguish ordinary `idle` pooling from `idle in transaction` and SQL lock waits. Avoid token-bearing query parameters/full SQL logs. Increasing pool capacity alone does not correct transaction lifetimes and can move exhaustion to PostgreSQL.

No deployment, full test-suite run, production tracing, exhaustive cancellation audit, or browser walkthrough was performed. The tests exercise frontend-facing HTTP/WebSocket boundaries, not the rendered frontend. Local fixes do not by themselves prove the deployed incident is resolved.
