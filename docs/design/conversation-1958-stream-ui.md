# Conversation 1958: turn streams into stateful tool and extension views

## Scope and evidence

Read-only investigation against `https://pioneer-square.melloy.life/debug/query`, using the existing operator credential without recording it. Conversation 1958 is **Conversation Message Interpolation**, guild 2. Its linked tasks are `t-tk2tho` (Backend conversation user/avatar data) and `t-8id3u4` (Architecture review: conversation user/avatar data), both completed Pi tasks. Production observations below describe that capture, not all sessions. No application code changed.

Reproduce the counts with these bounded SELECT queries; page log rows by ascending `id` (the endpoint caps each response at 500 rows):

```sql
SELECT id, guild_id, name, status FROM conversations WHERE id = 1958
SELECT task_id FROM conversation_tasks WHERE conversation_id = 1958
SELECT task_id, count(*), sum(length(data)) FROM task_logs
WHERE task_id IN ('t-tk2tho', 't-8id3u4') GROUP BY task_id
SELECT id, task_id, timestamp, line, data, level FROM task_logs
WHERE task_id = 't-tk2tho' AND id > 0 ORDER BY id LIMIT 400
```

Raw logs were inspected in a private temporary directory and deleted after analysis, not checked into the repository. Do not copy full tool arguments into research notes: command lines and results can contain credentials or private source material.

| Stored event | Implementation task | Architecture task | Total |
|---|---:|---:|---:|
| All log rows | 913 | 263 | 1,176 |
| Tool calls | 73 | 37 | 110 |
| Tool results | 73 | 37 | 110 |
| Tool progress updates | 431 | 31 | 462 |
| Extension UI requests | 239 | 128 | 367 |
| `setWidget(subagent-async)` | 235 | 123 | 358 |

The two tasks contain 2,037,133 characters of serialized detail. Progress events account for 1,014,203 characters; extension requests account for another 451,489. These are stored character counts, not measured network traffic.

Two bash calls alone generate 170 and 147 updates. All 38 bash call IDs with progress events in this capture have prefix-growing output across consecutive updates: **cumulative snapshots, not chunks to append**. This is an observation about these bash events, not a contract for every extension tool.

There are 352 structured subagent snapshots inside the 358 async-widget requests; the remaining requests set or clear the widget without a structured snapshot. Removing only timestamp fields (`generatedAt`, `updatedAt`, `startedAt`, `lastActivityAt`, `currentToolStartedAt`) leaves 19 consecutive meaningful changes in the implementation task and 25 in the architecture task. Most widget traffic is therefore refresh traffic, not new events a reader needs to inspect. In the implementation task, 138 snapshots report the reviewer activity as `needs_attention`.

## What the current code already does

- The worker preserves `toolCallId` on starts and results, and preserves the complete event on progress updates. All 110 starts and 110 results in the capture have IDs. This is enough to associate output without guessing. [worker/pioneer_worker/pi_runner.py:350–383](../../worker/pioneer_worker/pi_runner.py#L350)
- The frontend already groups these events by tool call and resets that grouping at a Pi subprocess start. Do not build another independent tool-correlation system. [frontend/src/utils/compactPiToolUpdates.ts:11–59](../../frontend/src/utils/compactPiToolUpdates.ts#L11)
- However, a grouped call expands into **every underlying log entry**. A 170-update test command becomes a long list of intermediate output snapshots rather than one output view. The group title settles at “running” until the result arrives; it does not expose a distinct live-output panel. [frontend/src/components/log-pane/LogList.vue:35–58](../../frontend/src/components/log-pane/LogList.vue#L35), [compactPiToolUpdates.ts:48–59](../../frontend/src/utils/compactPiToolUpdates.ts#L48)
- `setStatus` already has latest-value-per-key behavior, including clearing and process-start reset. `setWidget` does not: it becomes another “Widget (…) · updated” line. [LogList.vue:132–150](../../frontend/src/components/log-pane/LogList.vue#L132), [frontend/src/utils/piEventSummary.ts:22–30](../../frontend/src/utils/piEventSummary.ts#L22)
- Select/confirm/input/editor already have a request/reply path. Reuse it; extension presentation should not introduce another interaction transport. [frontend/src/utils/piExtensionUi.ts:3–32](../../frontend/src/utils/piExtensionUi.ts#L3), [LogList.vue:115–129](../../frontend/src/components/log-pane/LogList.vue#L115)
- Tool-end parsing flattens `result.content` into text and drops the original `result.details` and other content blocks. Partial updates retain their original `partialResult`. A renderer cannot recover structured final data once the worker has discarded it. [pi_runner.py:364–383](../../worker/pioneer_worker/pi_runner.py#L364)

## Recommended presentation

**Keep the raw stream as evidence; derive stateful views from it. Do not make every transport event a timeline item.**

### 1. One card per tool call

Use the existing correlation, scoped to task/agent/subprocess and call ID.

- Header: tool, concise command/path, running/completed/failed, elapsed time where start/end timestamps are available.
- Expanded body: arguments plus one current output view, not a list of progress snapshots.
- For the observed bash protocol, replace the current output with the latest snapshot. On completion, the final result wins. Do not append cumulative output or infer success from silence.
- Default to a bounded tail for long live bash output; expose full output and raw events on demand. Failures need an obvious visible state even while collapsed.
- Do not render terminal control sequences as HTML. Preserve readable text and handle carriage-return progress deliberately; do not introduce a terminal emulator just to display captured output.
- Do not apply bash's observed cumulative behavior indiscriminately to unknown extension tools. Unknown tools retain safe text/JSON presentation until their payload semantics are known.

### 2. Extension widgets are keyed state, not chat messages

Reduce `setWidget` by widget key using the same broad pattern as `setStatus`. Honor clears and reset on process start. Default unknown widgets to sanitized text lines, with raw JSON available separately.

For `subagent-async`, the captured widget line already contains:

```text
PI_SUBAGENT_ASYNC_JSON:{"kind":"pi-subagents.async-status-snapshot","version":1,...}
```

The JSON contains runs, children, labels, lifecycle state, current tool, activity state, model, and omission/cap metadata. Use a bounded, validated adapter for this **versioned payload**, rather than scraping the human-readable terminal display.

Show one fleet panel: reviewer/worker names, run state, current activity, child progress, and a prominent “needs attention” indicator. Refresh the panel in place. Use client-side elapsed time rather than persisting a new visible event for each clock tick. Respect truncation/omission indicators instead of suggesting the list is complete.

A clear removes the live widget. A historical completed-run view must come from tool results or an explicitly retained terminal snapshot; retaining arbitrary last widget content would contradict clear semantics. Log-window truncation also means “not in the loaded logs” cannot safely imply “no active widgets.”

### 3. Use ordinary timeline entries only for meaningful events

Assistant messages, tool calls, errors, and attention requests belong in the timeline. Progress snapshots and widget refreshes generally do not. Keep an opt-in raw-event view for diagnostics.

Start with display changes. Do not delete historical rows or coalesce storage in the first pass. After replay parity is established, consider coalescing redundant runtime progress before persistence/broadcast, while guaranteeing final output, errors, clears, and interaction requests are never lost. That is a separate change with separate tests.

## Semi-dynamic extension GUI

See [Pi and pi-web source research](pi-extension-ui-research.md) for the primary-source comparison and transport limits.

The smallest useful design is a local renderer registry with a safe fallback:

1. Known built-in tool names select existing command/file/diff views.
2. Known structured payload `kind` + `version` select a vetted web renderer, starting with the subagent snapshot above.
3. Unknown widgets display sanitized text; unknown tools display their text/content and inspectable details.

This is dynamic selection of **trusted installed renderers**, not automatic conversion of arbitrary terminal UI or execution of extension-supplied browser code. A generic registry is only useful once a second real adapter needs it; a small dispatch function is sufficient initially.

Preserve full structured tool results first (`content`, `details`, tool name, call ID, error state), alongside existing text fields for compatibility. Then a future extension can supply an agreed, versioned declarative view payload. Such a contract is a proposal, not something this investigation establishes as a universal Pi extension API. Do not dynamically load extension HTML/JavaScript from worker output.

## Smallest delivery sequence

1. **Stateful display, existing logs:** current-output tool cards; keyed widget text; subagent snapshot adapter; raw-event escape hatch. Touch existing grouping, `LogList`, a small output/widget component, and their unit tests.
2. **Lossless result transport:** preserve structured Pi tool-end payloads and verify worker parsing, frontend typing, WebSocket persistence, and replay compatibility. Keep old text-only records readable.
3. **Only if measured necessary:** rate-limit/coalesce progress and introduce server-side widget snapshots so reconnects and truncated histories restore state correctly.

Proof should cover: the same call ID reused in different subprocesses; interleaved calls; empty/no-output progress; cumulative bash replacement; final error overriding progress; unknown result formats; widget replacement and clear; malformed/unsupported snapshot versions; omitted children; visible attention state; read-only replay versus live interactive dialogs; and existing Claude/Codex rendering. Use small sanitized fixtures, not production log dumps.

## Implementation follow-up

The user authorized the first implementation pass after this investigation. The changes are limited to display projection and additive result preservation:

- `compactPiToolUpdates.ts` now produces a typed Pi-tool view with current output; `PiToolCard.vue` provides one output panel, a bounded tail/full-output switch, follow-at-bottom behavior, final/error precedence, existing native input views, elapsed completion time and lazy raw-event access. `LogList.vue` also retains a lazy raw-widget history across replacements, clears and subprocess resets, without keeping stale live widgets.
- `piWidgets.ts` reduces keyed widgets, validates the extension-specific v1 snapshot against host-owned limits, and retains safe fallback text and the latest raw event. `PiWidgets.vue` renders run/child state, current tool, attention and omission indicators. Clears and subprocess starts remove live widget state; no historical state is invented.
- `pi_runner.py` retains the original tool-end `result` alongside its existing text/identity/error fields. Backend persistence and broadcasts remain unchanged; tests verify nested structured content survives them.
- No storage coalescing, remote renderer loading, new dependencies, dynamic browser modules or new interaction authority were added. No designated specification root/rules were found; this is user-authorized implementation, not specification promotion or a formal coherence claim.

Validation of the first pass:

- Frontend: 723 passing tests, 16 pre-existing skips; type-check, production build and touched-file ESLint passed. V8 coverage over the five changed implementation files: 98.95% lines and 94.57% branches. Both new components and both utilities have 100% line coverage.
- Worker: 72 focused tests passed, including fake-Pi subprocess capture of structured tool results. Python coverage tools are not installed; no dependency was added for coverage.
- Backend: 15 routing/task-log API tests passed using a new isolated PostgreSQL test database, subsequently dropped. The shared test database had an unrelated migration revision mismatch and was left untouched.
- Browser: replayed both actual conversation-1958 tasks (1,176 rows), checked all 37 shell commands for exact expansion and desktop/mobile overflow. A separate synthetic 403-row replay checked 170 progress updates, 232 widget refreshes, one card/panel, attention, tail/full output, final failure precedence, preserved expansion, clear and subprocess-ID reuse. No browser errors were observed. After the raw-history review fix, both actual tasks were replayed again; browser checks verified that cleared live panels stay absent while earlier snapshots remain inspectable through lazy raw history. A final synthetic native-browser check verified disclosure open → scope reset → reopen after binding the native open state. Synthetic screenshots were captured outside the checkout; production fixtures and screenshots were deleted after validation.
- Repository-wide Ruff check/format check and diff whitespace check passed.
- Independent implementation review (`c460c3e2-f37d-49b3-8355-5b5b2f5fa01c`) and validation review (`bf986e7a-2000-474e-9899-698ff86413ba`) both returned OK with no remaining findings after three bounded rounds. Reviews cover the user-authorized working-tree implementation based on `1ab5f901`, not specification acceptance. Reviewers inspected code/tests; execution evidence was supplied by the parent and not independently rerun. The two resolved findings were missing historical widget diagnostics and uncontrolled native disclosure state on scope reset.

PR preparation used an isolated worktree based on `origin/main` at `89fbdeee`, excluding the unrelated database-connection branch. Revalidation on that base passed 740 frontend tests (16 existing skips), type-check/build, 72 focused worker tests and 15 isolated-database backend tests. Root Ruff autofix/format made no changes. A native-browser smoke check passed and produced [this synthetic-only preview](images/pi-stream-ui.png); no production data is included in the image.

## Limits

The capture describes one conversation, not every extension. No performance benchmark or production deployment was performed. Widget state still depends on loaded logs; completed or cleared widgets are not retained as a historical fleet view. Preserving full results increases payload size and applies to new captures; previously discarded structured results cannot be reconstructed. Unknown extensions use sanitized text/JSON rather than arbitrary executable GUI code. Avoid claiming a performance win without measurement.
