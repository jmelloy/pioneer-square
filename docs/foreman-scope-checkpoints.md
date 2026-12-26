# Foreman scope and checkpoint preparation (#1678)

Design reference: [source-backed plan](https://github.com/jmelloy/pioneer-square/issues/1678#issuecomment-7861411562).
Routing preparation and automatic compaction have independent delivery boundaries.
#1760 enables automatic compaction only; it does not enable or redesign routing,
execution scopes, permissions, credentials, reply delivery, or reset UX.
No repository specification index or artifact rules were found; this document records
implementation boundaries, not an accepted behavioral specification.

## Routing control (default off)

`FOREMAN_SCOPE_ROUTING_ENABLED=true` selects the preparatory routing path.
Do not enable in production until the gates below are resolved. Unset it to restore
legacy dispatch and locks. This control is independent of checkpoint reads.

- Resolve and validate conversation/task guild and explicit attachment **before**
  claiming a typed conversation/guild lock. Unbound work fails rather than selecting
  the actor's latest conversation. Task-only work selects the canonical primary binding.
- Lock/queue by scope, not actor. Two conversations for one actor can progress
  independently; authorized actors in a shared conversation serialize. Conversation
  messages retain membership and owned/shared access checks. Task follow-ups retain
  their existing guild-member access rule. Checks repeat when dequeued; dispatch
  rejects unresolved actors/scopes before reporting acceptance.
- Keep actor identity through tools, provider audit, history and attribution. Do not
  substitute the guild owner when a scoped request has no actor. Scope validation does
  not grant external principals local credentials or authorize automated delegation.
- New ordinary questions through the dispatcher create and pin a fresh conversation.
  Existing explicitly bound conversations remain pinned. Worker availability dispatches
  once to guild scope, not to all active conversations.
- Guild runs use fresh state and **no tools**, rejecting unsolicited tool calls.
  This is a fail-closed staging boundary pending a maintenance allowlist/delegation policy,
  not a replacement for the current autonomous maintenance service.
- Queue work signals while busy; periodic snapshots can still drop. Human input may
  coalesce reconstructible worker/observer notices, never action work signals. Otherwise
  a full scoped queue rejects the incoming request with feedback instead of evicting
  existing human input.
  Queued failures retain the original destination; guild replies never select the actor's
  latest Discord conversation. Existing resource locks and webhook action/observer routing
  remain unchanged.

## Automatic checkpoints (#1760)

`ConversationHistory()` defaults to `auto` for conversation-backed runs. Before the
legacy bounded prefetch could discard evidence, it reads the validated checkpoint and
all uncovered source. It reuses independent historical summaries plus verbatim recent turns.
The local hourly-window update is provisional implementation, not an accepted specification. Source turns, including historical state snapshots,
are never rewritten or deleted by compaction. The latest live state remains authoritative;
the summary is explicitly labeled untrusted historical context, not authorization.

The constructor's `off`, `shadow`, and `read` modes remain explicit inspection/test
entry points, independent of the routing flag. Debug reads show stored memory without
triggering paid generation. Null-conversation runs retain their legacy history window;
guild maintenance and periodic checks still start fresh.

### Independent hourly windows and request budget

Automatic history loads compact completed UTC hours, not a percentage of the token budget.
For example, a load at 02:15 can summarize activity from 01:00–02:00 while keeping newer
activity verbatim. This is load-driven: no new timer wakes idle conversations. Each summary
covers its own contiguous source-ID range and is published before the next window starts.
Earlier summaries are not sent back through the summarizer or replaced by a new window.
There are no daily rollups or summary-of-summary passes.

Hour boundaries are approximate. A tool exchange cannot be split, and the latest initiating
user message, its live-state snapshot, and its entire active tool tail remain verbatim even
when they are more than an hour old. Source-ID order remains authoritative; timestamps select
safe boundaries rather than reorder the conversation. Tiny historical windows can be combined
with later eligible activity when a useful summary would otherwise be larger than its source.

Reads replay all active summaries oldest-first, followed by the untouched suffix. Existing
version-1 cumulative memory remains a base; new version-2 independent windows append to it.
The existing checkpoint schema already stores predecessor links and source ranges, so this
change needs no database migration. Reads and publication validate every active segment,
its scope, source fingerprint, citations, and coverage without gaps or overlaps.

If a later window fails, earlier published windows remain usable. The failed window and all
subsequent activity stay as original messages for a later retry. A concurrent clear still
invalidates affected memory; failed generation cannot revive cached pre-clear context.
Debug reads show the complete active chain but never generate summaries.

The existing 120,000-token estimate remains a **whole-request ceiling**, distinct from the
summarizer's provider-enforced input limit. Each normal call deducts serialized system blocks,
allowed tools, 1,024 output tokens, and a 2,048-token framing/cache-marker safety margin before
calculating its message budget. The same accounting runs before every model call, including
later tool rounds and forced wrap-up. All summaries plus the exact suffix must still fit;
otherwise Foreman stops rather than silently discarding memory or source. Existing per-result
truncation still runs before journaling.

These are stable serialized-size estimates, not provider tokenizers or dynamically queried
model limits. Deployments must keep the normal-request ceiling below their configured model's
actual context limit. No live calibration or production savings is claimed.
See `backend/foreman/checkpoints.py`, `backend/foreman/history.py`, and their tests.

### History validation failures are not context limits

Foreman reports budget exhaustion separately from invalid saved history. Validation errors
include the reason; split tool batches identify the tool-call turn and the next unexpected
turn. Logs include the guild and conversation IDs. Neither path discards summary memory or
recommends clearing the conversation; a new conversation leaves the original available.

A backend shutdown can leave an assistant tool call committed without its result. The next
initiating user turn then makes that batch invalid. Conversation 1971 showed this on
2026-12-26: turn 299994 saved `get_pr_status` at 08:13:14 UTC, the backend shut down at
08:13:15–17, and turn 300003 started the next run at 08:13:38 without a matching result.
Unrecognized or malformed history still fails closed. Recognized missing-result exchanges
can recover as described below; external side effects may already have happened.

### Interrupted tool recovery and shutdown

Every conversation-backed production run holds a PostgreSQL session advisory lock on a
dedicated connection through recovery, input persistence, model/tool execution, and result
commit. Source turns and recovery records commit on that same pinned connection, so a stale
owner cannot reconnect through the shared pool and append results after ownership passes to
another run. All initiating actors use the same conversation key. Waiting runs serialize
rather than treating a live owner's tool calls as abandoned. A connection heartbeat cancels
the run if ownership is lost. The dedicated connection avoids exhausting the journal pool;
this adds one database connection per active or waiting conversation run and requires direct
PostgreSQL connections, not transaction-pooling middleware.

Recovery is disabled by default for the first rolling deployment. Deploy the new run-locking
code to **all** backend replicas first. Only then enable `FOREMAN_TOOL_RECOVERY_ENABLED=true`
(Terraform: `foreman_tool_recovery_enabled=true`; Compose passes the environment variable).
Old backends do not honor these locks and must not overlap with enabled recovery. Rollback
after recovery records exist also requires a version that understands those records.

When enabled, an exclusively owned new run records any structurally valid missing-result
batch before appending its new input. One append-only `system` audit turn references the
original assistant turn through `parent_id` and contains the versioned
`foreman-tool-interruption` marker with `outcome=unknown`. Original turns and existing
checkpoints are unchanged. Repeated recovery is idempotent. Partial, mismatched, conflicting,
or malformed results are not repaired, and calls already covered by summaries cannot be
recovered silently.

A shared source projection places a derived error result for every interrupted tool ID
immediately after its original assistant call, before later human messages. Results explicitly
say the outcome is unknown, not that the tool failed. LLM replay, the debug pane, and summary
generation use this projection; debug messages identify interrupted results. Ordinary system
audit prompts remain separate. Raw source IDs, order, fingerprints, and checkpoint coverage
remain authoritative. A checkpoint cannot split a call from its later recovery audit, and a
summary can cite the audit as evidence of the unknown outcome.

Recovery itself never executes tools. Read-only checks may be retried by the Foreman. Its
system instructions require inspecting current external state before repeating a side-effecting
action and asking the human if the prior outcome cannot be established. This is not an
exactly-once guarantee: an already-running external request cannot be fenced or undone by a
database lock, and model compliance with retry instructions is not a hard tool-execution gate.
The next normal trigger resumes the conversation; recovery does not add a background replay
or recreate a lost trigger.

On shutdown, new Foreman invocations are refused and volatile queued work is not started.
Active invocations get up to 90 seconds to finish, then cancellation cleanup gets 5 seconds.
The backend container has a 120-second stop budget in ECS and Compose; Compose uses `exec`
to deliver SIGTERM to the server. Forced termination can still interrupt a tool exchange,
which the next owned run can recover. In-memory queued triggers are still lost on restart.

### Source-backed summary generation (#1759 / #1763)

`foreman.compaction.generate_checkpoint(guild_id, conversation_id, cutoff_id=...)`
prepares the next independent source range and makes a tools-disabled model call. Automatic
history selection invokes it at an explicit safe cutoff. Its input contains only that window's
original turns, not prior summaries. There is no artificial 16,000-token input cap or
input-size chunk loop: the selected provider enforces its input limit. The summary output
allowance remains 4,096 tokens.

The `compaction-v3` prompt asks for material activity within the window, not a recap of
injected `<state>` snapshots. It retains actual requests, decisions and rationale, changed
constraints, work outcomes, and relevant unresolved failures. Reprinted task/issue/PR catalogs
and routine worker reconnects are background context, not fresh completions or instructions.
Next actions must be explicitly requested or agreed; facts belong in one section rather than
being repeated across sections. An uneventful window uses one cited `completed` item saying
`No material change.` and leaves the other sections empty. Original source is still sent
unchanged and remains authoritative; this policy does not strip snapshot text or rewrite
existing checkpoints. Prompt changes guide selection but do not prove semantic correctness.

Only complete text responses with all six sections and in-scope original-turn citations
are accepted. Each window allows at most two inference/validation attempts. Publication
revalidates source, generation, suffix, and size reduction, including the existing estimator.
Each published window is durable even if the next fails. Stale builds and lost publication
races are not retried inside the builder. Source turns are never changed or deleted by generation.

Calls reuse `RealLLM` audit logging with `trigger="compaction"`, a separate run ID and
conversation ID, retaining input/output and cache-read/write counts. Provider failures
use the existing error capture. Rejected generated output or publication marks the last
associated request as an error without removing its usage counts; earlier successful
windows retain their accounting. Checkpoint provenance records the effective model and
versioned prompt. Validation establishes citation membership and structure,
not factual entailment or completeness; semantic quality still needs operational review.

### Clear-context compatibility

Clear context still deletes only the requesting actor's turns in that guild and preserves
chat history. In the same transaction it invalidates every checkpoint for conversations
containing deleted fragments, including shared conversations. A source-table lock orders
clear against publication. Prepared builds also record all observed source IDs, including
the suffix, so a first build cannot publish after a suffix-only clear. A changed source or
lost generation race rejects publication without replacing valid memory.

## Remaining work (not prerequisites for #1760)

1. **Authority and maintenance:** approve the guild tool allowlist, automated delegation,
   work handoff/affected-conversation activity policy and operational narration policy.
   External sender identity must not become credential authority.
2. **Durability:** execution locks/FIFOs are process-local. Add a durable inbox, event/action
   idempotency and a multi-process execution strategy before removing legacy paths.
   Scope locks alone do not prevent duplicate actions on a shared task.
3. **Compatibility:** migrate A2A to durable exact request/result binding; review Discord's
   direct `send_followup` path, legacy context/debug callers and all delayed mutation
   authorization. Unresolved bindings need an approved repair/surfacing workflow.
4. **Summary quality and providers:** evaluate decision recall and prompt quality, calibrate
   provider conversion estimates, and collect baseline/net token, cache, cost and latency
   metrics. Separate compaction API logs retain the generation cost; reduced replay alone
   does not establish net savings or decision-recall equivalence.
5. **Source-scan cost:** checkpoint validation still pages through full source and uses
   short PostgreSQL source-table locks. Auto selection without a checkpoint also reads all
   source rather than losing evidence at the old prefetch ceiling. Measure contention and
   memory/latency on long conversations; no performance claim is made.

Disabling checkpoint reads restores existing source replay, which may again trim large
histories. Disabling routing restores legacy actor locks/fallback. Neither rollback deletes
source history. Do not silently pool null-conversation or per-user histories into guild memory.

## Verification

- Local hourly-window implementation (provisional): **443 passed** across
  `tests/test_foreman*.py`, `tests/test_provider_audit.py`,
  `tests/test_provider_metadata.py`, and `tests/test_conversation_history.py` on a fresh,
  disposable PostgreSQL database. Coverage includes independent windows, durable partial
  progress, sparse-window extension, UTC/tool boundaries, legacy replay, source corruption,
  clear races, and read-only debug inspection.
- Offline comparison generator: **9 passed** with
  `python -m unittest discover -s scripts -p 'test_render_compaction_diff.py'`.
  A synthetic two-window report passed browser citation-navigation and clear-highlight checks,
  with no console errors or warnings. Private production exports are not checked into Git.
- Root `ruff check . --fix && ruff format .` and `git diff --check` passed. Independent
  implementation review found no issues. No production deployment or live-provider calls.
- Rollback caveat: older builds cannot read version-2 windows. A rollback must clear/rebuild
  derived checkpoints; all original conversation turns remain available.

Historical verification before the hourly-window update:

- #1759 generation: **400 passed** across `tests/test_foreman*.py`,
  `tests/test_provider_audit.py`, `tests/test_provider_metadata.py` and
  `tests/test_conversation_history.py`, including 31 checkpoint tests. Calls are mocked
  at the provider boundary; request logs and checkpoints use the test PostgreSQL DB.
- Relevant Foreman/conversation/worker/credential/Discord/A2A suites on an isolated
  PostgreSQL database: **821 passed, 1 deselected**. The deselected test is
  `test_real_dnsid_sdk_signature_is_accepted`; it fails identically on the unchanged
  base (`2862bfe5`) with the installed DNSid SDK (`IdentityResolver` requirement).
- Ruff lint, formatting and `git diff --check` pass.
- Independent checkpoint review found no issues. Independent routing review found
  pre-dispatch rejection and human-priority gaps; both were fixed and re-reviewed
  with no remaining findings for default-off preparation (routing code `0982c1bf`).
- #1760: **422 passed** across `tests/test_foreman*.py`, `tests/test_provider_audit.py`,
  `tests/test_provider_metadata.py`, and `tests/test_conversation_history.py` on an isolated
  PostgreSQL database. Coverage includes automatic selection/reuse/failure, full-request
  bounds, normal/forced-round growth, oversized results, pinned live state, and clear/stale
  publication. Independent review found a missing active-state pin; it was fixed, tested,
  and re-reviewed with no remaining findings. Provider calls are mocked.
- No live model calls, provider-limit calibration, performance measurements or semantic
  summary-quality acceptance were performed. The routing rollout remains independently gated.
