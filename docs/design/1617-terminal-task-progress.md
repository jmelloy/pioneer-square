# Plan: preserve terminal task states against late worker progress (#1617)

Status: proposed design only; no implementation or test execution.

Issue: https://github.com/jmelloy/pioneer-square/issues/1617  
Related lifecycle consolidation: https://github.com/jmelloy/pioneer-square/issues/1234  
Source revision: `5ce48f1e27248ac21e368010c18f66a19a142d6c`.

## Goal and scope

Once a task reaches `done`, `failed`, `cancelled`, or `error`, ordinary worker progress must not change that outcome. Late branch, worktree, and PR metadata must still be accepted. Only the existing explicit follow-up/reopening operation may reopen a terminal task.

This is a correction to the invariant stated in #1617, not a new task-state framework. No designated specification index or SCEN/SPEC/TEST catalog was found in this checkout; this document is a proposed implementation handoff, not an accepted specification.

Affected actors are workers reporting progress, humans viewing task status, the foreman, and GitHub webhook handlers finalizing tasks. Observable surfaces are persisted task status, REST task lists, WebSocket task patches, and the task UI.

## Current behavior and evidence

Paths and line ranges below refer to the source revision above, not future line numbers.

| Area | Current behavior | Source |
| --- | --- | --- |
| Terminal vocabulary | `TERMINAL_STATES` includes `done`, `failed`, `cancelled`, and `error`. | `backend/task_lifecycle.py:32–35` |
| Finalization | Conditional SQL update excludes already-terminal rows; the winning transition releases the task lock, removes queued follow-ups, applies descendant cleanup, commits, and broadcasts. | `backend/task_lifecycle.py:111–197` |
| Progress handler | Persists `state`, `branch`, `worktree_path`, and PR fields. Terminal states go through `finalize_task`; non-terminal states are written with only a task-ID predicate. | `backend/ws_handlers.py:867–925` |
| Outbound patch | Broadcasts the incoming `TaskUpdateMsg` after persistence, including a non-terminal state even if a future database guard rejected it. | `backend/ws_handlers.py:924–928` |
| Worker producer | `_task_update` adds worker/task/agent identity and sends the supplied fields. Actual messages include startup `working`, interactive-turn `working`, redirect-loop `working`, terminal failures, and metadata-only patches. | `worker/pioneer_worker/worker.py:1048–1062, 1910, 2105, 2368–2378, 2457, 2600–2609` |
| Transport | Sending retries after socket failures and reconnects; transport ordering is not lifecycle authority. | `worker/pioneer_worker/ws_client.py:124–160` |
| Finalize reception | A worker can receive finalization while its runner still owns the checkout. The finalize handler handles cleanup, not a guarantee that all in-flight progress has stopped. | `worker/pioneer_worker/worker.py:1448–1471` |
| Other completion paths | `task-complete` only changes `working` rows; `task-followup-done` excludes terminal rows and separately preserves PR metadata. | `backend/ws_handlers.py:1013–1140` |
| Frontend | `task-update` applies any truthy state. Completion/follow-up message handlers already avoid replacing terminal states. | `frontend/src/stores/tasks.ts:165–187` |
| Supported reopening | Foreman follow-up acquires a task lock, explicitly sets `working`, and clears `finished_at` when reopening a terminal task. | `backend/foreman/tools.py:2255–2314` |

### State machine relevant to this fix

The main flow is `pending → working → awaiting-review / awaiting-foreman-review → terminal outcome`. Follow-ups resume `working`. Terminal worker reports already use the central finalizer; ordinary progress is not a supported reopening command.

State and archival status are distinct. A successful non-issue-root task linked to a still-open issue can be `done` with `finished_at = NULL`, so it remains visible until issue closure. It is nevertheless terminal. The guard must use `TERMINAL_STATES`, not `finished_at IS NOT NULL` (`backend/models.py:79–96`).

The finalizer's state predicate protects it from another finalizer. It does not protect its completed row from an unrelated unconditional progress update.

## Race conditions

### 1. Finalize commits before a delayed progress update

1. A worker produces `state=working` during startup, an interactive turn, or a redirect.
2. A webhook or human finalizes the task as, for example, `cancelled`.
3. Finalization commits the outcome and finish timestamp, releases the lock, and purges queued follow-ups.
4. The delayed worker message reaches `handle_task_update`.
5. Its unconditional update replaces `cancelled` with `working` but leaves the finish timestamp and cleanup unchanged.

The task now appears running in one surface but archived or unlocked in another. The same defect applies to any non-terminal string the handler accepts, not only `working`.

No socket-level reordering is required: webhook/REST requests and worker processing execute independently. Reconnect retries widen the window and can repeat a send whose delivery was uncertain.

### 2. A read-before-write guard still loses

A handler can read `working`, then a concurrent finalizer can commit, then the handler can issue an unconditional `UPDATE`. A Python `if task.state not in TERMINAL_STATES` is insufficient. The predicate must be part of the SQL write. The finalizer's own documentation explains why relying on `SELECT FOR UPDATE` alone is not portable to SQLite.

### 3. Rejecting persistence but echoing the stale state

Adding only a SQL predicate leaves the existing broadcast unsafe: the database remains terminal, but clients can receive the original `working` patch. This is especially visible for terminal `done` tasks retained for an open issue, which remain in the frontend's active list. The rejected state must not be echoed as accepted.

### Adjacent risks, not the root fix

- `handle_task_rejected` reads a pending/working task and then resets it to `pending` in a separate update without repeating the state/worker predicates (`backend/ws_handlers.py:800–847`). Finalization between those statements could also revive a terminal row. Track a focused follow-up to repeat eligibility predicates on that write; do not claim #1617 makes every state writer safe.
- After explicit reopening, a late message from an older execution can still update a now-non-terminal row. Preventing that needs an execution/assignment generation token, not just a terminal guard.
- Independent transactions can commit in one order and broadcast in another. Normalizing a rejected update fixes its echo, but does not totally order all already-accepted progress against finalization. Global ordering/versioned patches are separate work.

## Proposed implementation

### 1. Separate lifecycle state from permitted metadata

Keep existing explicit-field semantics (`model_fields_set`): omitted fields remain unchanged; explicitly supplied null metadata keeps its current meaning. Preserve PR URL parsing, derived `pr_number`/`pr_repo`, and `link_task_context` behavior.

Build the existing metadata patch without `state`. Apply metadata even when the task is terminal. Do not put the terminal predicate on the combined metadata/state write: that would lose legitimate late PR and worktree information.

Use `task_id` **and** `ctx.guild_pk` on reads and writes. Reject an absent guild context or a task outside that guild before metadata linking, broadcasts, or lifecycle side effects. This closes the handler's current task-ID-only scope gap without inventing a new authentication system.

### 2. Make ordinary state writes conditional in SQL

For an explicitly supplied, valid non-terminal state, issue the equivalent of:

```sql
UPDATE tasks
SET state = :reported_state
WHERE id = :task_id
  AND guild_id = :guild_pk
  AND state NOT IN (:terminal_states);
```

Use the already-imported `task_lifecycle.TERMINAL_STATES`; do not duplicate the vocabulary. Execute the metadata and guarded state writes in the same transaction, retaining current commit/error handling. Distinguish an omitted state from an explicitly null state: reject/drop null as a state transition rather than writing NULL to the non-null database column. Do not introduce a broader state enum migration in this fix.

For terminal reports, continue calling `finalize_task`, preserving first-terminal-outcome-wins and existing timestamp, lock, follow-up, descendant, and notification behavior. Do not route ordinary progress through `finalize_task`, clear `finished_at`, reacquire locks, or recreate events.

A split metadata update plus guarded state update is sufficient. If finalization wins first, the state write matches no row; if progress wins first, finalization can still make the terminal transition. Both orders preserve the terminal outcome. Avoid broad ORM row saves that could flush a stale state later.

### 3. Broadcast an authoritative result, not a rejected request

When a state write matches no row, read fresh scalar `state` and `finished_at` values under the same guild/task scope. Do not trust a previously loaded ORM instance in the long-lived WebSocket session.

- For an existing terminal task, replace the outgoing state/timestamp with the persisted outcome and exact persisted timestamp, while retaining permitted metadata fields.
- For an absent/out-of-guild task, emit no task patch and run no task-specific side effects.
- Metadata-only reports remain metadata-only patches; ignore worker-supplied lifecycle timestamps rather than broadcasting them as authoritative.
- Keep terminal-report normalization based on the finalizer result. An incoming terminal outcome must not overwrite an already-committed different outcome.

This can stay local to `handle_task_update`; no new lifecycle abstraction or wire message is required. Existing clients understand the corrected `TaskUpdateMsg`. No frontend production change is required for the rejected-progress case. Do not add a blanket frontend “terminal states never reopen” guard: it would block supported explicit follow-up reopening unless that protocol also distinguishes intent.

The independent commit/broadcast ordering limitation above remains explicit; reading a row again is not a global event-ordering guarantee.

## Planned file changes

| File | Proposed change |
| --- | --- |
| `backend/ws_handlers.py` | Split metadata/state writes; add guild-scoped validation/predicates; condition non-terminal state writes on the canonical terminal set; normalize rejected progress broadcasts from fresh persisted fields. |
| `backend/tests/test_task_lifecycle.py` | Extend existing worker-update fixtures and regression coverage for finalization followed by late progress, all terminal outcomes, metadata retention, timestamp/lock/event invariants, broadcast normalization, and concurrent write ordering. |
| `backend/tests/test_agent_state_ws_persistence.py` | Add a real WebSocket flow test proving finalization followed by late worker progress does not revive the task and yields a terminal patch. Cover missing/out-of-guild task reports if these fit existing fixtures. |
| `frontend/src/stores/__tests__/tasks.spec.ts` | If needed, add a consumer regression showing normalized terminal patches retain terminal state for issue-linked tasks and metadata still applies. No protocol or production store change planned. |

No changes planned to `TERMINAL_STATES`, finalization policy, worker runners, configuration, schema, dependencies, or exports. Reuse `finalize_task` and existing PostgreSQL test helpers. Worker suppression can reduce noise but cannot enforce this backend invariant and is not necessary here.

## Acceptance and verification plan

1. Parameterize final outcome over **every member of `TERMINAL_STATES`**. Seed a working task with a held task lock and a queued follow-up, finalize through the real lifecycle function, then deliver a late `TaskUpdateMsg(state='working')` through the handler. Assert the exact outcome and timestamp remain unchanged, lock/event counts stay zero, and emitted progress patches do not report `working`.
2. Repeat for non-terminal review states and a `done` issue-linked task with `finished_at = NULL`. Terminal protection must not depend on archival status.
3. Send late progress containing branch/worktree/PR metadata. Verify all permitted fields and derived PR linkage persist while lifecycle fields remain unchanged. Cover metadata-only messages and existing explicit-null/omission semantics.
4. Verify ordinary working-task progress still updates, and terminal worker failures still use finalization cleanup. Repeat a terminal report with a conflicting outcome to ensure the first outcome/timestamp wins.
5. Exercise both concurrent orderings with separate database sessions and deterministic barriers around the writes, not timing sleeps: progress-before-finalize and finalize-before-progress. Assert the final database invariant. Include stale-read coverage so a read-only guard cannot pass the tests.
6. Confirm missing/out-of-guild task IDs cause no writes, linking, task broadcasts, or task-specific notifications. Cover explicit null state and untrusted `finishedAt` without destroying metadata behavior.
7. Verify supported foreman follow-up still reopens a terminal task with its existing lock acquisition and timestamp reset. Do not change this authority path.

After implementation, run from `backend/` with the PostgreSQL test service available:

```sh
python -m pytest tests/test_task_lifecycle.py tests/test_agent_state_ws_persistence.py
```

Run existing foreman follow-up tests and the broader backend suite before merging. From repository root run `ruff check . --fix && ruff format .`; inspect the resulting diff for unrelated edits. If frontend tests change, run the task-store Vitest tests and `npm run type-check` from `frontend/`.

This design was checked against source and issue text only. No regression is claimed reproduced by an executed test.

## Security, data integrity, and rollout

- Treat inbound state, worker/agent identity, timestamps, paths, and PR URLs as untrusted. Pydantic parsing is not authorization. The current WebSocket endpoint accepts connections and uses an optional browser token for identity; workers do not provide that token (`backend/routes/websocket.py:75–136`). Do not claim the proposed state guard authenticates workers.
- The current progress handler updates by globally unique task ID without a guild predicate. Add guild scope to this handler's lookup and every write, and check it before ID-only helpers such as context linking. A forged or mistaken ID must not alter another guild or echo its task data into the sender's guild.
- Binding task updates to an authenticated worker and execution generation is a broader security/protocol change. Do not trust payload `workerId` alone as proof of ownership, or add a naive ownership check that breaks legitimate late metadata after reassignment. Record this as residual risk for separate work.
- Keep metadata restricted to the existing allowlist. Do not allow worker patches to set `finished_at`, lock ownership, issue state, phase, or other lifecycle fields. Do not log full last-output text, tokens, or local paths merely to diagnose ignored state changes.
- Make failures rollback the transaction; do not silently report success after a database error. Existing finalization side effects must not be triggered by an ignored non-terminal patch.
- No migration or bulk repair is needed to prevent future corruption. Existing inconsistent rows cannot be safely repaired by guessing an outcome from `finished_at`; any historical repair needs separate evidence and approval.
- Deploy the backend change first; existing workers remain compatible. Rollback restores the vulnerability, so keep regression tests and monitor task status consistency. No production data changes or deployment are part of this planning task.

## Decision summary

Use a conditional database state write plus independent permitted metadata updates, and correct the outgoing patch when progress loses to finalization. Keep the fix in the backend handler and its tests. Preserve explicit reopening. Track stale assignment rejection, execution-generation checks, WebSocket authentication, and global event ordering separately rather than expanding this into a state-machine rewrite.
