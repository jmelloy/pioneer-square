# Foreman thread summary-context audit — #1840

Issue: https://github.com/jmelloy/pioneer-square/issues/1840

Source revision inspected: `8d51103a`.

## Result

**No confirmed cause for the reported premature stop. No runtime change is justified yet.**
The issue contains a goal and audit scope, but no failing conversation ID, input,
summary, response, timestamp, provider/model, or request trace. Existing code already
supplies summary context and supports continuation on the same conversation/task.
No failed production turn was available for replay. Passing scripted tests establish
mechanical behavior, not whether a live model correctly interprets a particular summary.

No repository specification index/artifact rules were located; this is an investigation
report, not a new behavior contract. See also `docs/foreman-scope-checkpoints.md`.

## Trace and existing behavior

### Routing and task ownership

- `backend/routes/conversations.py::post_conversation_message` persists a reply and
  explicitly passes its conversation ID to `trigger_foreman`.
- `backend/ws_handlers.py::handle_chat` also passes the conversation it resolved.
- `backend/discord/router.py::_persist_inbound_message` looks up an existing Discord
  thread's `Conversation.discord_thread_id`, reactivates that conversation if needed,
  and returns its ID. `_forward_to_foreman` pins that ID through dispatch. A top-level
  Discord message outside an existing binding can intentionally start a new conversation.
- Task-bound Discord replies have an existing direct route:
  `_auto_route_task_reply` uses `redirect_task` for working tasks and `send_followup`
  for awaiting-review/done/parked tasks. A successful direct route bypasses the Foreman
  LLM. A failed direct route falls back with a warning to inspect potentially partial effects.
- `backend/foreman/triggers.py::trigger_foreman` forwards the explicit ID. In legacy
  resolution, `conversation_service.resolve_conversation_id` prefers the task's binding,
  then the user's conversation. `runner._run_foreman_ai` does not re-resolve an explicit ID.
- `FOREMAN_SCOPE_ROUTING_ENABLED` selects a separate, default-off scoped routing path.
  Do not assume it is enabled or enable it as a speculative fix.

### Context assembly and summary replay

- `backend/foreman/runner.py::_run_foreman_ai` assembles live workers/tasks and
  `_load_conversation_context` adds attached tasks (including terminal tasks), cached
  issues/PRs, and GitHub events. `prompt.build_state_preamble` renders these as `<state>`.
- `backend/foreman/run.py::ForemanRun._execute` journals the current instruction **with
  its state block before loading history**. The state is therefore retained on later loads.
- `backend/foreman/history.py::ConversationHistory` defaults to automatic compaction for
  conversation-backed runs. It validates/replays all active checkpoints, oldest first,
  then appends the untouched recent suffix. It does not use the legacy human-turn window
  or bounded prefetch for that path. Null-conversation legacy runs differ; guild maintenance
  and periodic checks intentionally start fresh.
- `_closed_hour_cutoffs` selects completed UTC hours while keeping the latest initiating
  user message, its state, and the entire active tool tail intact. This is load-driven,
  not a timer that independently wakes an idle thread.
- `backend/foreman/compaction.py::SYSTEM_PROMPT` (`compaction-v3`) already asks to retain
  actual requests, decisions, constraints, outcomes, unresolved questions, identifiers,
  and technical details needed to continue. It forbids deriving new work from unchanged
  state catalogs and requires next actions to be explicitly requested/agreed in source.
- `backend/foreman/checkpoints.py::summary_message` labels summaries as derived historical
  context, not instructions or authorization; latest live state wins. This is an authority
  boundary, **not proof** that the model ignores prior goals. Removing it would be unsafe.
- `backend/foreman/prompt.py::FOREMAN_SYSTEM` already directs existing-task corrections to
  `send_followup`, working-task redirection to `redirect_task`, and Discord task replies to
  the supplied task ID. It also explicitly tells Foreman to wait if no workers are online.

### Actual stop and wake-up behavior

| Condition | Existing behavior / evidence |
| --- | --- |
| Model returns no tool calls | `_execute` ends the invocation. Summary next actions do not themselves schedule another turn. `test_end_turn_with_no_tool_use_stops_after_one_round` covers this. |
| Tool calls returned | Execute tools, journal results, call the model again. `test_tool_use_round_dispatches_tools_and_continues` covers this. |
| Round cap reached | A tool-free wrap-up and an explicit safety-cap note. Default is 10 rounds; guild config can override it. |
| Summaries plus intact suffix exceed budget, or checkpoint validation fails | `CheckpointError` produces “Foreman stopped: valid conversation context could not fit safely.” No memory is silently dropped. |
| Compaction generation fails | Keep original uncovered source and earlier valid summaries; continue if the result fits, otherwise stop safely. |
| Busy legacy actor lock | Humans and selected events queue; some automated events, including task-review escalations, can be dropped. Scoped routing changes this policy. |
| Waiting for future activity | Human/worker/GitHub events can wake Foreman; optional `schedule_check_in` is one-shot. Routine conversation-status polling is opt-in, not an unconditional continuation loop. |

The request budget is 120,000 estimated tokens **less** serialized system/tools,
1,024 output tokens, and 2,048 framing tokens. Same-hour source and the active tool tail
cannot simply be summarized to bypass that guard (`test_foreman_round_budget.py` and
`test_foreman_live_state_compaction.py`). Retrying immediately without smaller context
or newly eligible history need not help; clearing context is destructive and is not an
audit recommendation.

One concrete limitation: `_one_round` receives `LLMResult.stop_reason` but decides whether
to continue from tool-block presence, not that stop reason. A text-only `max_tokens`
response would end the invocation just like `end_turn`. Provider adapters normalize
output-limit reasons to `max_tokens`, and `RealLLM` records the reason. **No evidence
connects an output-limit response to #1840.** Increasing tokens or auto-continuing every
text response would be speculative and could repeat actions or create unwanted work.

## Verification

Initial targeted run: **33 passed, 26 setup errors**. The pre-existing configured test
DB failed migrations with `DuplicateTableError: worker_enrollments already exists`.
This is a test-environment failure, not a reproduced Foreman bug; no shared tables were
removed or migration state patched.

Retry on a newly created disposable PostgreSQL database: **159 passed**, two dependency
deprecation warnings. Command (from `backend/`, with `TEST_DATABASE_URL` pointing only at
the disposable DB):

```sh
python -m pytest -q --tb=short \
  tests/test_foreman_run.py tests/test_foreman_round_budget.py \
  tests/test_foreman_live_state_compaction.py tests/test_foreman_auto_compaction.py \
  tests/test_conversation_routing_regressions.py tests/test_conversation_scoped_trigger.py \
  tests/test_foreman_scope_routing.py tests/test_foreman_child_context.py \
  tests/test_foreman_full_history.py tests/test_foreman_checkpoints.py \
  tests/test_foreman_guild_lock.py
```

These cover summary replay, independent windows, partial compaction failure, pinned live
state, context-budget stops, forced wrap-up, task attachment, explicit conversation routing,
and queuing. They do not reproduce the issue's unspecified production symptom.

A supplemental run of `test_discord_router.py`, `test_conversation_message_route.py`,
`test_ws_chat_conversation_id.py`, `test_worker_conversation_triggers.py`,
`test_foreman_context_api.py`, and `test_foreman_checkins.py` did **not** complete:
several 30-second test timeouts preceded the 120-second command timeout. One timeout
stack showed DNS resolution in a background thread. This run has no final pass count
and is not claimed as successful verification; its timeout cause was not investigated.
No runtime or test code was changed. A read-only independent review checked the report's
code claims and found no implementation-fact corrections.

## Next steps — distinguish the cause before changing behavior

1. Obtain one affected conversation/thread ID, UTC failure time, exact latest user message,
   expected next action, actual response/stop note, task ID, provider/model, guild prompt
   suffix/max-rounds, and the routing flag value. Use a redacted export; do not share keys
   or authorization headers. Distinguish a conversation thread from a task-bound Discord reply.
2. For that exact conversation, inspect stored turns/checkpoints and the actual provider
   request/response audit entries. Confirm that the latest instruction and relevant summary
   reached the model, and inspect `stop_reason` and tool blocks. The generic
   `/guilds/{guild_id}/foreman/context` endpoint resolves by user and can select another
   conversation; it is not authoritative evidence for an older explicitly bound thread.
3. If no request exists, correlate Discord `stage=` logs, dispatch/queue/drop logs, task
   auto-routing results, and bindings. If there is a context error, inspect validation logs
   and full-request size. If there is a normal text-only response, compare the actual prompt,
   current task/worker state, and summary semantics against the requested action.
4. Turn that captured failure into a deterministic replay at its real seam before editing.
   A transport/routing failure needs a routing test; a proven output-limit stop needs an
   explicit bounded continuation policy and stop-reason test; semantic summary loss needs
   the original source and generated summary plus model evaluation, not just a string assertion.
5. Leave #1840 open as requested. This audit is complete as a report-only result;
   continue investigation when failure evidence is available. No auto-resume loop,
   new summary pipeline, routing rollout, or trust-boundary relaxation is proposed here.
