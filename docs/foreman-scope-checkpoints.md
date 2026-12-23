# Foreman scope and checkpoint preparation (#1678)

Design reference: [source-backed plan](https://github.com/jmelloy/pioneer-square/issues/1678#issuecomment-7861411562).
This is a gated implementation, **not approval to enable either rollout**.
The issue and complete plan were read before implementation; current source still has
actor-keyed execution, latest-user fallback, worker fanout and bounded history prefetch.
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

## Checkpoints (default off)

`ConversationHistory()` remains unchanged in production. Its explicit constructor
modes `shadow` and `read` are infrastructure/test entry points, not deployment settings.
They are independent of the routing control. No automatic summarizer or paid model call
is enabled. Original source turns are retained, including uncertain historical snapshots.

Checkpoint preparation reads the full covered range with keyset paging, not the bounded
history tail. Publication validates structured cited memory and tool-exchange boundaries,
checks source integrity and compares the prior generation. Reads validate source and
assemble a deterministic summary followed by the untouched suffix. Invalid or oversized
checkpoint contexts fail closed rather than silently trimming away covered decisions.
See `backend/foreman/checkpoints.py` and `backend/tests/test_foreman_checkpoints.py`.

### Explicit summary generation (#1759)

`foreman.compaction.generate_checkpoint(guild_id, conversation_id, cutoff_id=...)`
prepares a full-source snapshot and makes tools-disabled model calls. No scheduler,
route or production history caller invokes it. It rolls the prior cited summary through
all newly covered turns, preserving complete tool batches and results within each chunk.
The default estimated input budget is 16,000 tokens (including the prompt and rolling
summary), with 4,096 output tokens. An indivisible oversized exchange fails closed.
These are explicit builder limits, not calibrated production provider limits.

Only complete text responses with all six sections and in-scope original-turn citations
are accepted. Each chunk allows at most two attempts. Intermediate summaries are never
published; the final publication revalidates source, generation, suffix and size reduction
(including the existing token estimator). Stale builds and lost publication races are not
retried. Source turns are never changed or deleted by generation.

Calls reuse `RealLLM` audit logging with `trigger="compaction"`, a separate run ID and
conversation ID, retaining input/output and cache-read/write counts. Provider failures
use the existing error capture. Rejected generated output or publication marks the last
associated request as an error without removing its usage counts; earlier successful
chunks retain their accounting. Checkpoint provenance records the effective final-call
model and `compaction-v1` prompt. Validation establishes citation membership and structure,
not factual entailment or completeness; semantic quality review remains an activation gate.

## Blockers before activation / remaining work

1. **Authority and maintenance:** approve the guild tool allowlist, automated delegation,
   work handoff/affected-conversation activity policy and operational narration policy.
   External sender identity must not become credential authority.
2. **Durability:** execution locks/FIFOs are process-local. Add a durable inbox, event/action
   idempotency and a multi-process execution strategy before removing legacy paths.
   Scope locks alone do not prevent duplicate actions on a shared task.
3. **Compatibility:** migrate A2A to durable exact request/result binding; review Discord's
   direct `send_followup` path, legacy context/debug callers and all delayed mutation
   authorization. Unresolved bindings need an approved repair/surfacing workflow.
4. **Destructive reset:** keep existing clear-context behavior unchanged. It deletes actor
   fragments across conversations; approve a scope-specific reset before checkpoint
   activation. Integrity validation detects changed/deleted sources but is not new reset UX.
5. **Summary quality and scheduling:** approve the explicit generator's model/prompt,
   chunk composition and decision-recall quality before activation. The storage API still
   accepts supplied structured summaries; neither it nor the generator claims semantic
   accuracy, infers authority or strips uncertain snapshots. No provider context limits/
   headroom thresholds have been calibrated or automatic compaction schedule approved.
6. **Round budgets and providers:** before wiring checkpoint reads into the production
   round loop, prevent later tool-result growth from silently trimming a summary; enforce
   full provider limits/reserves and explicit oversized-context behavior. Extend real
   provider-conversion coverage to all configured adapters.
7. **Rollout:** collect baseline input/cache/trim/latency/outcome metrics; independent
   design/security and summary-quality review; shadow replay; bounded checkpoint canary;
   then a separate routing canary. No production savings or decision-recall equivalence
   is claimed. Checkpoint source validation currently scans full covered source and uses
   short PostgreSQL source-table locks; measure contention before any activation.

Disabling checkpoint reads restores existing source replay, which may again trim large
histories. Disabling routing restores legacy actor locks/fallback. Neither rollback deletes
source history. Do not silently pool null-conversation or per-user histories into guild memory.

## Verification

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
- No live model calls, production activation, provider-limit calibration, performance
  measurements or summary-quality acceptance were performed. Full rollout remains blocked.
