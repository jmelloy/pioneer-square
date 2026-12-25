# Reproduce the task-log rendering audit

These commands download read-only production fixtures and render them through the real
`LogList.vue` and `LogLine.vue`, with Pinia and the application's CSS. Commands contained
in task logs are **displayed, never executed**.

## Prerequisites

- Python 3.11+ and the frontend's supported Node version.
- `DEBUG_TOKEN` already set in your environment. Do not put it in command arguments,
  screenshots, or source files.
- Frontend dependencies installed with `cd frontend && npm ci`.
- Chromium installed for the existing Playwright dependency:
  `cd frontend && npx playwright install chromium` (once per machine).

## Download and replay

Run from the repository root:

```bash
FIXTURES=$(mktemp -d "${TMPDIR:-/tmp}/pioneer-task-fixtures.XXXXXX")
REPLAY=$(mktemp -d "${TMPDIR:-/tmp}/pioneer-log-replay.XXXXXX")

python scripts/export_task_log_fixtures.py "$FIXTURES"
(cd frontend && npm run logs:replay -- "$FIXTURES" "$REPLAY")

printf 'Private fixtures: %s\nPrivate screenshots/results: %s\n' "$FIXTURES" "$REPLAY"
```

The downloader selects the newest **10 Claude and 10 Pi tasks with logs**, ordered by task
creation time. It fixes each task's maximum log ID before paging in batches of 500, so new
output does not keep extending an active task's export. This is a bounded high-water-mark
capture, not a cross-query transaction snapshot; simultaneous deletion can affect it.
There can be fewer than ten tasks for a runner if the backend has fewer matching tasks.

Options:

```bash
# Small live smoke test: one task per runner.
python scripts/export_task_log_fixtures.py "$FIXTURES" --count 1

# Another backend; HTTPS is required except on localhost.
python scripts/export_task_log_fixtures.py "$FIXTURES" --backend-url http://localhost:8000
```

Use a **fresh empty directory** for every export or replay. Neither command overwrites an
existing capture. `PIONEER_BACKEND_URL` sets the downloader's default backend; otherwise
it uses `https://pioneer-square.melloy.life`. Redirects are rejected so the debug token is
not forwarded to another URL.

## What the replay checks

The replay starts a temporary Vite server on a loopback-only random port, opens headless
Chromium, and closes both on completion. It makes no production API calls. External browser
requests are blocked, so remote artifact images/previews are not part of this audit.

For each task it:

- Saves top and tail screenshots of the log pane.
- Opens tool/event groups and checks the rendered shell-call count.
- Checks that shell previews contain no raw script newlines and mark truncation.
- Opens every shell call and compares its complete COMMAND text with the stored input.
- Saves an expanded script screenshot when a multiline command is present.
- Checks for horizontal overflow at 760px and 430px.
- Fails on browser JavaScript errors and writes private diagnostics.

`results.json` records task IDs, runners, row counts and checked shell-call counts. A failed
run returns a nonzero exit code and saves `error.json`, and, when available, `failure.png`
and `browser-errors.json`. Assertion messages do not print full commands or log output.

To compare revisions, keep the same fixture directory and run the replay from each checkout
into a different empty output directory. Existing historical Pi records are not assigned
invented message/tool boundaries; new grouping can only use IDs that were actually stored.

## Privacy

Raw logs may contain credentials, authenticated URLs, user messages, commands and tool output.
**Do not commit or upload fixtures, screenshots, or diagnostic files without sanitizing them.**

Both commands reject output inside their checkout, use private output directories (0700),
and write files privately (0600, including screenshots through a restrictive umask).
The replay server briefly exposes the supplied fixtures to local processes while it runs.
Use these tools only on a trusted machine. Do not publish or tunnel that server.

Only synthetic/redacted samples belong in tests. The permanent shell regression fixtures
are under `frontend/src/components/log-pane/__tests__/fixtures/`.

## Regression tests

```bash
cd backend
python -m pytest tests/test_export_task_log_fixtures.py tests/test_terminal_output_ws_routing.py

cd ../worker
python -m pytest tests/test_pi_tool_logs.py tests/test_pi_message_logs.py

cd ../frontend
npm test -- src/components/log-pane/__tests__/LogLine.spec.ts src/components/log-pane/__tests__/LogList.spec.ts src/components/log-pane/__tests__/PiToolCard.spec.ts src/components/log-pane/__tests__/PiWidgets.spec.ts src/utils/__tests__/piWidgets.spec.ts
npm run type-check
npm run build
```

Identified Pi tool calls render as one card with current output, a bounded live tail, full-output
access, and a raw-event disclosure. Existing call input views still show the exact command/file/diff.
Final results override late progress; raw entries remain stored. Legacy records without call IDs
remain separate rather than being paired by adjacency.

Widget tests cover keyed replacement and clearing, including indentation, placement and unknown
future fields, through worker capture, database storage, WebSocket broadcast and frontend raw-JSON
rendering. Version 1 `pi-subagents.async-status-snapshot` payloads render as bounded native run/child
summaries with attention and omission indicators; unknown or invalid payloads fall back to safe
text. An omitted `widgetLines` field is Pi's documented clear operation, not a field to reconstruct.
Both widget and tool grouping reset at Pi subprocess start. Widget state reflects loaded logs only;
there is no durable reconnect snapshot yet. See Pi's installed `docs/rpc-extension-ui.md` for the
protocol and [the investigation](design/conversation-1958-stream-ui.md) for scope and evidence.
