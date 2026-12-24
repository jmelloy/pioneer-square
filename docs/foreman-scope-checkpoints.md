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
all uncovered source. It reuses the same rendered summary plus verbatim recent turns
until another compaction is needed. Source turns, including historical state snapshots,
are never rewritten or deleted by compaction. The latest live state remains authoritative;
the summary is explicitly labeled untrusted historical context, not authorization.

The constructor's `off`, `shadow`, and `read` modes remain explicit inspection/test
entry points, independent of the routing flag. Debug reads show stored memory without
triggering paid generation. Null-conversation runs retain their legacy history window;
guild maintenance and periodic checks still start fresh.

### Threshold, target and request budget

The existing 120,000-token estimate is now a **whole-request ceiling**. Each call deducts
serialized system blocks and the actual allowed tools, 1,024 output tokens, and a
2,048-token framing/cache-marker safety margin before calculating its message budget.
Automatic compaction starts above **65% of that remaining budget**, selecting an intact
recent suffix toward **30%**. The summary is additional (the builder allows 4,096 output
tokens), not part of that 30% suffix target. At a typical roughly 110k available message
budget this triggers around 72k, retains roughly 33k of recent exchanges plus memory,
and leaves substantial room for tool results and subsequent calls. The target is not a
promise that one oversized indivisible exchange will fit. The latest initiating user
message (including its live-state snapshot) and every subsequent tool exchange stay
verbatim even when this exceeds the 30% target. If that mandatory tail cannot fit, stop
rather than summarizing the current instruction or treating old state as authoritative.

The same accounting runs before every model call, including after persisted tool results
and the forced tool-free wrap-up. Later growth reloads through automatic history selection.
If generation fails, a revalidated previous summary plus its entire suffix, or complete
raw source for a failed first build, may be used **only if it fits**. Otherwise a visible
stop message replaces the model call. Summary memory is never silently trimmed. Existing
per-result truncation still runs before journaling; even one truncated result can be too
large for a smaller remaining budget and must stop safely.

These are stable serialized-size estimates, not provider tokenizers or dynamically queried
model limits. Deployments must keep the ceiling below their configured model's actual
context limit and measure non-English/provider conversion overhead. No live calibration
or production savings is claimed.

Checkpoint preparation reads the full covered range with keyset paging, not the bounded
history tail. Publication validates structured cited memory and tool-exchange boundaries,
checks source integrity and compares the prior generation. Reads validate source and
assemble a deterministic summary followed by the untouched suffix. Invalid or oversized
checkpoint contexts fail closed rather than silently trimming away covered decisions.
See `backend/foreman/checkpoints.py` and `backend/tests/test_foreman_checkpoints.py`.

### Source-backed summary generation (#1759 / #1763)

`foreman.compaction.generate_checkpoint(guild_id, conversation_id, cutoff_id=...)`
prepares a full-source snapshot and makes tools-disabled model calls. Automatic history
selection now invokes it at an explicit safe cutoff. It rolls the prior cited summary through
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
