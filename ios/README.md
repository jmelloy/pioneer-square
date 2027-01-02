# Pioneer Square for iPhone, iPad and Mac

Open `PioneerSquare/PioneerSquare.xcodeproj` in Xcode 16 or newer. Choose the shared
**PioneerSquare** scheme and **My Mac** or an installed iPhone or iPad simulator, then
press **⌘R**. One SwiftUI target supports iOS/iPadOS 18+ and native macOS 15+.
No Vue server, signing team or third-party packages are needed to build the shipping app.
The separate OpenAPI validation package below has pinned development dependencies.
Install simulator runtimes in Xcode → Settings → Components if the device list is empty.

## Connect and sign in

The app opens in Inbox. Each section has its own navigation stack. Open
**More → Server details**, switch sections, then return to check that navigation is preserved.
Choose **Check connection** to read the public agent card and display the server name
and version. This checks reachability, not authentication.

**More → Debug → Network diagnostics** shows the last 100 HTTP calls across the app,
newest first, including method, host/path, start time, elapsed seconds, HTTP status and
safe failure labels (including timeouts and cancellation). Pending calls update their
elapsed time once a second. The panel is available in Release/TestFlight too. **Clear**
removes the history, including pending rows; later completion does not restore them.
History stays in memory only and is not exported. Credentials, query strings, headers,
bodies and server error messages are not recorded. The ongoing WebSocket is not an
HTTP call in this panel.

Account and guild loading, notification task/membership lookups, and workspace snapshot
requests run concurrently where independent. Login exchange, membership checks before
opening a socket, and write-then-refresh flows retain their required ordering.

### Choose a backend

The shared scheme defaults to the hosted server. For a local server on your Mac:

1. In Xcode open **Product → Scheme → Edit Scheme → Run → Arguments**.
2. Under **Environment Variables**, enable `PIONEER_BACKEND_URL`. Use
   `http://localhost:8000` for `pioneer serve` or `http://localhost:8056` for Docker Compose.
3. Run again and check **More → Server details**. Uncheck the variable to switch back.

The override applies only to Debug launches from Xcode. It takes precedence over the
`PIONEER_BACKEND_URL` build setting in `App.xcconfig`. For a different deployment,
pass `PIONEER_BACKEND_URL=https://your-server.example` to `xcodebuild`. Use an origin
without credentials, path, query or fragment. Release accepts only HTTPS and uses WSS.
Debug also allows HTTP/WS on `localhost`, `127.0.0.1` or `[::1]`. In Simulator these
reach the Mac; on a physical device loopback means the device itself. Sessions are
separate per server. No certificate trust settings are changed.

### GitHub login

Changing the server address does not configure OAuth. Choose **More → Sign in with GitHub**.
The deployment must serve the native routes
below and configure GitHub OAuth with `GITHUB_REDIRECT_URI` pointing at the backend’s
HTTPS `/auth/github/callback`, not the SPA. The browser returns a one-time code via
`pioneersquare://oauth/callback`. The app trades it and its PKCE verifier for a
session. The five-minute login and 60-second handoff are process-local: all three
requests must reach the same backend process. Restart sign-in after a deploy.

On iPhone and iPad the system browser can reuse a GitHub login. If two-factor
verification lands on GitHub’s home page, close the sheet and tap **Sign in with
GitHub** again. If necessary, sign in to GitHub in Safari first on the same device.
Signing out of Pioneer Square does not sign you out of GitHub in the browser.
Mac sign-in still uses an ephemeral browser session.

Only the app session token goes in Keychain. Under More, select a guild, relaunch
and check that it is restored only if membership is still valid. Sign out, then
verify that a different account cannot see the previous guild. If offline, sign-out
clears local credentials but cannot revoke the server session.

## Workspace

- **Inbox** is personal to the signed-in user and selected guild. **Needs input** shows
  unanswered task questions. **Needs review** shows pending PRs, blocked work and unread
  failures. **Notifications** shows unread completions. Newest items come first in each
  section. The badge counts unread results, including failures. Use **Mark as read** to
  clear a result across devices. It does not change the task. Unanswered questions and
  pending reviews stay until resolved. Old results are not backfilled as unread.
  Use **Show** to list one section only; this filters the view and changes no tasks.
  On iPhone and iPad you can also swipe a result to mark it read. Its row button and
  context menu (touch and hold, or right-click) do the same on iPad and Mac.
  **Mark all as read** clears only the unread results currently listed. Questions,
  pending reviews and results that arrive afterwards stay.
  Open a task and choose **Open conversation** to reply in context. When there is no
  linked thread, the task owner can start one. Replies from the task include its ID:
  an unrelated chat in the same thread must not dismiss a pending question.
- Choose **Start conversation** above the Inbox or use compose in Conversations. Check the
  guild, enter a first message and optionally name the thread (up to 48 characters).
  Cancel creates nothing. Send opens the new thread. If delivery cannot be confirmed,
  check history before resending the retained draft.
- Conversation threads initially load the latest 50 chat messages, with interleaved worker
  logs. **Show more** loads up to 100 older chat messages at a time until history is exhausted.
  Older pages use the oldest chat message’s timestamp and ID, not an interleaved log’s ID.
  Refresh resumes from the last fetched timestamp without rounding its fractional seconds;
  bounded refresh pages are fetched back to that timestamp before merging, so reconnects
  do not hide gaps or discard previously loaded history.
  See [timeline API semantics](../docs/conversation-timeline.md).
- **Conversations** loads active threads first. Archived and closed conversations load when
  you select **All** or search, without blocking workspace startup or refresh. Search includes
  archived and closed conversations even from **Active**; clearing it restores your browsing filter.
  Search matches words in names and messages across server history,
  returning up to 200 results. Use the row menu to pin a thread locally for this account
  and guild. Pins respect the current filter. Owners can rename, archive or reopen their
  threads, and members can manage shared threads. These actions send no chat messages.
- Open a thread and choose **Conversation context** in the toolbar for its name, ID,
  status, owner, reported token usage and estimated cost. Usage opens expanded and keeps
  the existing input/output/cache counts, model contributions and incomplete-data warnings.
  It is conversation-scoped reported usage, not context-window size or remaining capacity.
  Loading and unavailable data are labelled; retry or pull to refresh the pane. **Done**
  returns to the thread without losing the message draft. New, unsent conversations have
  no context pane until a conversation exists.
- In **Conversation context**, see the next **Foreman check-in** in local time with a countdown,
  or **None scheduled**. Owners and members of shared active conversations can choose **Manage Foreman check-in**
  to schedule any future date, replace it or cancel it without sending chat. The server runs
  check-ins even when the app is closed. Replacing or cancelling before the server claims
  the timer prevents the old delivery; once claimed, that check-in may still run, separately
  from a new schedule. Delivery is advisory and at-most-once, with no extra retry.
  Refresh, reconnect and conversation updates reload the schedule, including tool changes
  and a timer being claimed. Archived/closed and other users’ private threads are read-only
  for scheduling. This requires the check-in API on the server.
- **Work** lists online workers, active tasks and recent history. Open a task to see its PR,
  latest output and available actions. **Stream output** shows current tool/subagent state
  and the 50 newest saved and live lines. Pause freezes both displays, not the worker.
  Resume jumps to current output. **Task logs** still pages through the complete saved
  history, 100 lines at a time.
- Identified tool calls in conversations and task output share one expandable card per
  call, with original input, latest output and final success/failure. Long output starts
  with a bounded tail; **Show full output** reveals the captured text. **Raw events** shows
  loaded history; live state keeps the latest 50 events per call and labels omitted
  earlier events. Saved log pages remain available; the database history is not rewritten.
- Subagent widgets show runs, children, lifecycle, activity, current tool, progress and
  attention status. Unknown widget formats remain plain text with a raw-event disclosure.
  Clears and worker restarts reset only that worker stream. Live state is retained before
  the raw line buffer is trimmed, with up to 50 tool cards and 32 widget keys per task.
  Reconnect rebuilds from fetched logs: a snapshot outside the fetched window is not
  available until the producer sends another update. Task logs show state from the loaded
  page plus live events; **Show more** progressively loads conversations’ saved context.
- **Review pull request** appears on tasks with a linked PR. It shows state, base and head
  branches, checks for the current head and changed files. Open a file for its diff and review
  comments. Binary, truncated and oversized diffs and unreadable checks are labelled. The
  review is read-only; use **Open in GitHub** for review actions. It reads GitHub with your
  own authorization, so you need access to the repository. A failed refresh hides the previous
  content. If the head moves while you are reading a file, go back to reload the file list.
- **Start interactive task** lets a guild owner or member pick a free agent, tool and optional
  model (and provider for Pi). Enter a prompt and choose Start. In **Interactive session**,
  messages go to the worker, not the Foreman. To resume a paused session, reconnect its
  original worker and send instructions. On iPhone and iPad, tasks are labelled
  **Interactive session** in the list. Choose **Task controls** in the session stream
  to open a sheet that shares the task detail’s draft and action handling:
  **Send message** while working, **Resume session**
  with instructions when paused, and **Close session** with confirmation. Available
  controls come from the server; a disconnected worker cannot receive messages or
  resume instructions. Viewers and finished sessions show no available controls.
  **Refresh task controls** retries a failed availability lookup without losing your draft.
- **Retry task** and **Send follow-up** ask the Foreman to schedule work; acceptance is not
  confirmation that a worker started. **Redirect** interrupts a running task. **Mark done**
  ends review without closing the GitHub issue. Cancellation requires confirmation and
  does not undo changes. Viewers can read output but cannot operate tasks.

Foreman replies, GitHub activity, task descriptions and assistant output render Markdown:
bold, emphasis, code, links, headings, lists, task lists, quotes, code blocks and tables,
with line breaks preserved and text selectable within each block. Wide tables scroll sideways.
Human/system messages, tool details and worker/auth status stay plain text, as in Vue.
The native view does not render raw HTML (other than hiding comment blocks), inline
images or artifact previews. The Inbox's `latest_output` snapshot has no log metadata,
so it uses Vue's legacy prefix rules; saved and live logs use their supplied types.

SwiftUI and Vue use the same action IDs. The server checks the guild role, task state and
worker connection again on submission. After an unconfirmed send, check the output first.
Retrying the same submission in the open form reuses its request ID. The server rejects
ambiguous deliveries rather than sending them again. Changing the instructions or reopening
this form creates a new request.

All windows share one guild connection. Actual backgrounding closes the socket and cancels
pending list refreshes; brief inactive transitions do not reconnect it. On foreground or a
network change, the app rechecks membership, opens a fresh socket and accepts one workspace
snapshot (one Inbox request and one active conversation-list request). Repeated reports of the
same connectivity do not start another connection. Open conversation history resumes from its
last fetched `since` timestamp, paging through a larger gap before advancing that timestamp;
open logs and archive/search results also refresh after reconnect. There is no guild-wide
WebSocket replay cursor or incremental Inbox API, so wake recovery needs that list snapshot.
Ordinary live chat updates its own history and plain Foreman preview, not both workspace lists.
History loads finish even when SwiftUI replaces the requesting task. Updates arriving during a
load share one queued catch-up; updates during that catch-up can queue the next one. Conversation
metadata events and changed or removed snapshot rows reload only their matching open thread;
legacy events without an ID reload all open threads. Unrelated list changes do not restart
history. Guild access loss invalidates open threads even before the first socket resync.
Task/lifecycle events and the owner's task-scoped answers can still invalidate the snapshot.
A failed REST snapshot shows a refresh error without closing a healthy WebSocket. A later event
or manual refresh can recover the snapshot on the same channel.
On socket errors, the app retries with backoff (up to 30 seconds). **Retry** starts another
attempt immediately when online. Drafts stay in memory during reconnects; the app never
resends a directive for you.
Previously visited guilds retain their workspace snapshots in memory for the signed-in
session. Switching back shows that guild's last snapshot while membership and fresh data
load; a guild not yet visited still shows initial loading. Sign-out discards these snapshots.
Archive/search results stay visible during refreshes of the same filter, including transient
failures, and update when fresh results arrive. Changing the query or filter starts a new
lookup; access-denied responses still remove unavailable content.

## Conversation appearance

The native app borrows Vue’s brass controls, warm canvas, teal Foreman/worker accents,
blue GitHub accents and bordered activity panels. It keeps system fonts, native controls,
light/dark appearances and Dynamic Type instead of copying the web app’s pixel fonts.
Conversation bubbles label task activity (assistant, thinking, tool call/result/failure,
worker status, authentication and subagents) with text and symbols as well as color.
Unknown activity uses a neutral style; original text and disclosures remain available.
Increased Contrast strengthens borders, and Reduce Transparency removes tinted fills.
Message bodies keep the system’s primary text color for readability.

## Workshop artwork

The Apple asset catalog uses the same Boilerplate Robot as the web favicon. The app icon
and Foreman portrait are crops of `*1779516448.jpg` and `*1779516013.jpg` in
`mage-output/Steampunk_Factory_Workers_—_16-bit_Pixel_Art_Reference/1 - Mango/`.
The small worker is the first idle frame in `frontend/src/components/factory-floor/assets/robots-atlas.png`.
Keep the iOS icon opaque and square; the Mac sizes include the rounded corners and margin.

## Generated REST client (#1871)

[`openapi.json`](openapi.json) is the full server-owned FastAPI contract, not a
hand-maintained mobile spec. `PioneerAPI/openapi-generator-config.yaml` selects
22 schema-backed operations with `generate: [types, client]`: account, guild list,
native login/exchange/logout, push registration/removal, usage summary, interactive
start, conversation list/get/start/post/rename/status/check-in, PR summary/file,
task-action options/submission, and single/bulk notification acknowledgement.

The app imports the local `PioneerAPI` package’s `GeneratedAPI` library product. Generated DTOs
replace account, guild, native login, conversation, push registration, usage summary
and contribution, interactive request/receipt, conversation receipts/bodies, PRs and
nested files/checks/comments, task-action options/requests/receipts, and notifications.
Typealiases and extensions keep existing app names and UI behavior without copying
their wire fields. `PioneerClient` and `WorkspaceAPI` stay the app-facing entry points;
selected methods delegate path/query/body serialization and decoding to the generated
client. All JSON string-value enums include `.unknown(String)` and round-trip the
unrecognized value; a server adding a status, source or currency does not break decoding.
`PioneerTransport` is the shared execution path for generated calls and remaining
handwritten GETs. It bridges to the same injected URLSession and retains bearer
authentication, redirect refusal, HTTP/HTML error mapping and diagnostics through
response decoding. Writes are generated and never automatically retried. The remaining
handwritten path is GET-only: roster, Inbox/task lists, logs/history, alert lookup and
the small discovery-card projection. WebSockets and UI/domain behavior stay handwritten.
Alamofire and another transport dependency are not needed.

`ios/Package.swift` pins Apple's generator **1.14.4** and runtime **1.13.4**; the lockfile
also pins transitive dependencies. `GeneratedAPI` is a dynamic library embedded by the
Xcode app and linked by the raw Swift checks. Tools require Swift 6.2+, iOS 18/macOS 15;
app fixture tests require a Mac. JSON input avoids adding a YAML serializer dependency.
The offline exporter never enters app lifespan or connects to a database; it controls
`.env`, debug routes, Vite and Sentry. Schema-producing Python versions are pinned in
`scripts/openapi-constraints.txt`. CI checks both exported contract and generated code.

From the repository root:

```sh
# Install schema-export dependencies in your development virtualenv:
uv pip install -e 'cli[test]' -c scripts/openapi-constraints.txt
# On a Mac, update the schema and Swift client/types, then run integration tests:
python scripts/export_openapi.py --swift

# Python-only export remains available on any platform:
python scripts/export_openapi.py

# Non-mutating drift checks (also run by CI):
python scripts/export_openapi.py --check
bash ios/check-openapi.sh --check
# On a Mac, run both checks with one command:
python scripts/export_openapi.py --check --swift
```

`--check` regenerates into a temporary directory and diffs every generated file,
then runs Swift integration tests and Python preparation tests. Both modes enforce
resolved Swift versions; the first run needs network access. `bash ios/test.sh
--checks-only` also runs the existing Debug/Release fixture checks against the
same generated module; without the option it runs the simulator UI suite too.

### Decoder, dates and compatibility

- Generated CodingKeys spell the actual wire names; the generated client uses its
  default decoder. The remaining handwritten REST DTOs retain their existing
  `.convertFromSnakeCase` decoder. Do not feed generated types into that decoder.
- Date-time values remain **exact strings**, including fractional seconds and UTC
  offsets. Temporary generator input removes the date-time format annotation on
  selected schemas so the generator emits `String`, not `Date`. The canonical server
  contract is unchanged. Existing UI helpers parse those strings for display and
  comparisons; history pagination sends the original timestamp and ID without a
  Date round-trip. Tests include nanoseconds and non-UTC offsets. Wire decoding does
  not validate date syntax; existing display helpers retain their invalid-date fallback.
- FastAPI's primitive/null `anyOf` form loses fields with the pinned generator.
  `prepare_openapi.py` converts only equivalent two-branch primitive/null unions
  in selected operations and their referenced schemas, retaining required keys and
  scalar bounds. Unsupported constraints are left intact. Remove this workaround
  when the upstream generator supports the original form.
- Synthesized optional encoding omits null keys even when the schema requires them.
  `Support/RequiredCheckInUpdate.swift` is the one explicit type override: cancelling
  a timer must send `{"next_check_at":null}`. Tests exercise it through the generated
  client and the real transport. No generated source is edited by hand.
- The pinned generator emits closed JSON string enums. The deterministic
  `extend_enums.py` generation step replaces their synthesized decoding with
  known cases plus `.unknown(String)`, preserving raw values on encoding. It does
  not change the canonical schema or UI-only enums. Known-case iteration excludes
  the unbounded unknown values. New usage sources get an explicit unknown label,
  not a misleading worker/foreman label. Unknown status values still must pass
  existing semantic success checks before the app treats a write as confirmed.
- Required non-null response fields now follow the server contract. Guilds need their
  creation timestamp/count; conversations need guild ID, timestamps and status;
  write/start receipts need their full documented fields. Tests use complete server
  fixtures rather than accepting only IDs. Servers omitting required fields now fail
  decoding rather than constructing partial models. Nullable values can still collapse
  missing and null, so generated Codable is not a full schema validator.
- Usage `models` defaults to an empty list in the backend schema. The server keeps
  emitting the list; generated clients can also read older summaries that omit it
  and preserve the singular-model display fallback.
- 31 of 132 operations still have empty 200 JSON schemas. Extend generation only
  when the response schema and compatibility tests exist; do not substitute a worker
  response model for an Inbox or UI/domain model.

## Build and check

Run `bash ios/test.sh` from the repository root on a Mac with Xcode 27 and an
installed iPhone simulator. It first checks OpenAPI generation and the production
Swift package, then runs the existing Swift unit and fixture checks with and
without `DEBUG`, followed by XCUITest on an available iPhone. The UI tests use a
separate backend origin to check signed-out navigation and invalid configuration
without a GitHub account or a running server. To run just the UI tests in Xcode,
select an iPhone simulator and press ⌘U.

Run `bash ios/test-interactive-controls.sh` for authenticated task-control fixtures on
an iPhone simulator, without a backend or GitHub login. It copies the project into a
temporary directory and replaces only that copy’s entry point with a stub-backed
fixture app. No fixture login path ships in the app. It runs the interactive model
checks on iOS, then tests list identification, shared drafts, messaging, paused-display
controls, resume/state changes, cancellation confirmation, disconnected workers,
read-only availability and failed-lookup recovery through the real views. It also checks
conversation context presentation and dismissal, retained drafts, token counts, loading,
unavailable-data retries, read-only check-in controls and unsent conversations.
Pass `-resultBundlePath /tmp/interactive-controls.xcresult` to retain test results
and screenshot attachments. The fixture app uses the normal simulator bundle ID;
reinstall the normal app afterwards if needed.

From `ios/PioneerSquare/`:

```sh
xcodebuild -project PioneerSquare.xcodeproj -scheme PioneerSquare \
  -destination 'platform=macOS' -derivedDataPath build build
open build/Build/Products/Debug/PioneerSquare.app

xcodebuild -project PioneerSquare.xcodeproj -scheme PioneerSquare \
  -destination 'generic/platform=iOS Simulator' -derivedDataPath build build

# With an iPhone or iPad simulator already booted:
xcrun simctl install booted build/Build/Products/Debug-iphonesimulator/PioneerSquare.app
xcrun simctl launch booted com.jmelloy.PioneerSquare

# Offline checks with a stub server and in-memory credentials (bash or zsh):
mkdir -p build
swiftc -swift-version 6 $(find PioneerSquare -name '*.swift' ! -name PioneerSquareApp.swift) \
  Tests/*.swift -o build/client-checks && build/client-checks

# SwiftUI notification routing check on Mac (opens a test window, then exits):
swiftc -swift-version 6 -D NOTIFICATION_NAVIGATION_CHECKS PioneerSquare/*.swift \
  Tests/NotificationNavigationChecks.swift -o build/notification-navigation-checks
build/notification-navigation-checks
```

The notification routing check uses a stub server and in-memory credentials. It covers
initial, repeated, different-task and cross-guild completion alerts through the real
SwiftUI stacks. It does not verify APNs delivery or the system notification callback.

### Notification callback crash regression (iPhone/iPad)

1. Install the Release/TestFlight build, sign in and enable task alerts.
2. Background the app, finish a task from another client, then tap its notification.
3. Confirm the task opens and the app remains running. Background and reopen it again
   to exercise UIKit's snapshot/state restoration.
4. Repeat with the app terminated, then with the app already open. Repeat a tap for
   the same task and one for a different task.
5. Sign out before opening a remaining notification. Confirm there is no crash and
   no task details are shown without authentication.

The notification response uses an explicit completion handler on the main queue.
The async delegate bridge can call UIKit's snapshot completion on a background
executor, causing the `UIApplication` assertion seen in TestFlight build 0.1 (3.1).
The offline Mac checks cannot exercise that iOS system callback.

## Backend integration map

| Work | Existing backend routes | Remaining work |
| --- | --- | --- |
| Server details | `GET /.well-known/agent-card.json` | Available now. |
| Session (#1703) | `GET /auth/github/native/login`, `POST /auth/github/native/exchange`, `GET /auth/me`, `GET /guilds`, `DELETE /auth/logout` | Requires the HTTPS callback above. |
| Conversations (#1704, #1861) | `GET/POST /api/guilds/{guild}/conversations`, `GET/POST /api/guilds/{guild}/conversations/{id}/messages` | History requires `{messages, has_previous}` pages (default 50, older pages 100) with exclusive `since`/`before` timezone dates and a bare Message `before_id` paired with `before`. Optional `task_id` on posts binds a new thread or identifies an already linked task. |
| Foreman check-ins (#1740) | `PATCH /api/guilds/{guild}/conversations/{id}/check-in` | Body: `next_check_at` as a future timezone-aware ISO timestamp, or explicit `null` to cancel. Conversation responses include nullable `next_check_at`; active threads only, owner/shared authorization. `conversation-updated` invalidates the thread metadata and list snapshot. |
| Inbox and Work | `GET /guilds/{guild}?include_messages=false`, `GET /guilds/{guild}/tasks/inbox`, `GET /guilds/{guild}/tasks/{task}/logs` | Guild work and the last 100 non-cancelled results, plus older unread results for the owner. Roster `workers` exposes only ID, name and state, including offline workers; `agents` supplies live slots. Task rows report `tool` and nullable `model`. |
| Pull request review (#1738) | `GET /guilds/{guild}/tasks/{task}/pull-request`, `GET …/pull-request/file?path=…&head_sha=…` | Guild members only, using the caller's stored GitHub token; nothing is cached. 424 means GitHub access or authorization failed, 429 rate limited, 409 the head or file moved. |
| Task controls (#1737) | `GET/POST /guilds/{guild}/tasks/{task}/actions` | GET returns `state` and allowed `actions`. POST includes `action`, observed `state`, UUID `request_id` and optional `instructions`. Unknown actions are ignored by clients. |
| Interactive and streaming | `POST /guilds/{guild}/agents/{agent}/run`, `GET /guilds/{guild}/tasks/{task}/logs?tail=true&limit=50` | Roster `can_start_interactive` gates launch. The client sends a UUID `request_id`. Merge recent logs with task-scoped `terminal-output` events; reload after reconnect. |
| Read receipts | `POST /guilds/{guild}/tasks/{task}/notifications/{notification_id}/read`, `POST /guilds/{guild}/tasks/notifications/read` | Only the owner can clear a result. The bulk route takes up to 500 `notification_ids` and skips stale ones. No Apple push registration is required. |
| Live state (#1705) | `WSS /ws/{guild}?token=…` | Subscribe before refreshing REST snapshots to catch events during recovery. Never log the URL. |
| Alerts (#1706–1708) | `POST/DELETE /api/push/register`, `GET /guilds/{guild_id}/tasks/{task_id}/alert` | The server checks current membership and task ownership before opening a tapped task. |

Use the public guild slug in paths. The backend, not the app, runs the Foreman and workers.
The native roster opts out of unused guild message history with `include_messages=false`
(#1817). Other clients retain the default history response. Older servers ignore this
parameter and remain compatible. The roster is still re-read after subscribing to the
socket so slot changes during connection setup are not missed.

## Worker dashboard

Work groups workers by stable worker ID and slots by live agent ID, not display names.
Occupied/total counts describe **live slots**, not configured capacity (the server does not
report a configured maximum). Only workers with a live slot appear. After disconnect,
assigned tasks stay in the task list and their details retain the worker name.
Missing tool/model values show **Unknown**;
reported values belong to the linked task, not the worker's default configuration.

The connection checks cover concurrent assignments, identical worker/slot names, duplicate
and offline agent records, idle/error/unknown workers, disconnect during an assignment,
worker restart with a new agent ID, worker-only spawn failures, and an empty guild after switching.

## Reconnect smoke test

1. Open a task conversation and type a draft without sending it.
2. Lock the device. Finish the task or send a reply from another client.
3. Unlock. Check the conversation, draft, task result and latest output. Confirm no duplicate reply.
4. Switch from Wi-Fi to cellular, then enable and disable airplane mode. Check that the offline notice clears and live updates resume.
5. Switch guilds during a refresh. Confirm the previous guild's messages and logs do not appear.

## Internal TestFlight builds

`.github/workflows/testflight.yml` runs the tests on the `xcode-27` runner for
PRs and pushes to `main` that change `ios/**` or the workflow, and for manual runs.
CI starts an iPhone 17 simulator and runs `ios/test.sh --checks-only` while the
phone boots. It waits for the phone before building and running UI tests.
Logs record runner resources and elapsed, user and system time for OpenAPI
preparation, generation and package tests, standalone release/debug compilation
and execution, and simulator build/UI execution. CI caches only the built OpenAPI
generator executable, keyed by architecture, Xcode build and package manifest/lockfile.
A miss builds the pinned tool; a hit executes it directly without `swift run`.
`OPENAPI_GENERATOR` selects that executable; without it, `check-openapi.sh` builds
the tool locally before execution. Regenerate committed Swift types with the
schema export command above when the backend schema or generation inputs change.
CI still verifies generated-code drift and runs all API integration tests.
The full SwiftPM `.build` and Xcode simulator caches remain disabled: their restore
cost exceeded their measured savings in PR #1891. Neither covers the standalone
raw-`swiftc` builds or simulator state.
Keep the Xcode and simulator versions aligned when updating the image.
Only `main` runs the distribution job. After the tests pass, it archives the
Release app for iPhone and iPad and uploads an internal-only build.
The archive starts with the workflow run number and attempt; Xcode can increase the
build number during upload. This does not publish to the App Store or build for Mac.

### One-time setup

1. In App Store Connect, create or select the iOS app for `life.melloy.PioneerSquare`.
   This is the TestFlight bundle ID. The local simulator default is different.
2. In Xcode's account settings, create or select an **Apple Distribution** certificate.
   In Keychain Access, export that identity including its private key as a password-protected
   `.p12`. In the Apple Developer portal, download an **App Store Connect** distribution
   profile for that certificate and app ID with Push Notifications enabled.
3. In **App Store Connect → Users and Access → Integrations**, create a dedicated team
   API key with the Developer role for uploads. Save the key securely; Apple allows only
   one download. **Do not use the APNs key.**
4. In GitHub, restrict the `testflight` environment to the `main` branch only. Configure
   these environment values, not repository-wide secrets. Never commit signing files.

| Type | Name | Value |
| --- | --- | --- |
| Secret | `DISTRIBUTION_P12` | Base64 of the exported `.p12` |
| Secret | `DISTRIBUTION_PASSWORD` | Password for that export |
| Secret | `APP_STORE_PROFILE` | Base64 of the `.mobileprovision` file |
| Secret | `ASC_PRIVATE_KEY` | Raw App Store Connect `.p8` contents, including PEM lines |
| Variable | `ASC_KEY_ID`, `ASC_ISSUER_ID` | Key ID and issuer UUID from App Store Connect |
| Variable | `EXPORT_COMPLIANCE` | Set `exempt` only after verifying the app uses no non-exempt encryption. Otherwise complete compliance in App Store Connect. |

5. In the app's **TestFlight → Internal Testing**, create a group with automatic
   distribution enabled and invite your App Store Connect user. After processing,
   accept the invite on your iPhone, install the first build in TestFlight, and turn on
   **Automatic Updates** for Pioneer Square. Check for missing compliance information
   if a build is not available. Apple controls processing and update timing.

TestFlight replaces a local install with the same bundle ID. It uses production APNs,
not the development sandbox. Uploading does not configure push delivery on the server.
Renew the distribution identity and profile before expiration.

## Task alerts on iPhone and iPad

Enable Push Notifications on the app identifier and use a matching provisioning profile.
`Push.entitlements` requests the development environment; distribution signing uses the
profile’s APNs environment. Keep signing keys local. A simulator build does not prove delivery.

1. Sign in and open **More → Task alerts**. Confirm there is no system prompt until you enable alerts.
2. Deny permission, open Settings from More, allow notifications and return. Confirm **Alerts enabled**.
3. Relaunch. Check `GET /api/push/tokens` as the same account for one matching token suffix.
4. Disable alerts and check removal. Enable again, sign out offline and verify delivered alerts disappear.
5. Sign in as a different user. Alerts should be off. A failed removal is retried when the original account signs back in; the backend only deletes tokens still owned by that account.

**Worker questions** and **Task results** can be turned off separately once alerts are
allowed. Each device registration keeps its own choices, and the server applies them at
delivery. They do not hide Inbox items. A new account on the device starts with both on.
Deploy migration `20261224_000000` and the API before this client: an older server
ignores the choices and keeps sending both kinds.

Alerts show the status, a one-line task summary (up to 120 characters) and the linked
PR or issue. This text is visible on the lock screen unless notification previews are
hidden in iOS Settings. Questions and worker output are not included.

## Simulate an alert without an Apple Developer membership

Run the app in Simulator and allow notifications under More. Simulator injection does not
need a registered device token. In a local copy of `ios/Fixtures/task-alert.apns`, replace
`guild_id` and `task_id` with a public guild slug and a task owned by the signed-in account.
The server must have the alert lookup route. From the repository root:

```sh
xcrun simctl push booted com.jmelloy.PioneerSquare /tmp/task-alert.apns
```

If multiple simulators are running, replace `booted` with a device UDID. Tap the notification
while the app is active, backgrounded and terminated. Confirm Work opens the latest task,
not the text of the notification. Open the conversation and verify no reply was sent. Repeat
with an unknown task or a different account: expect **Task unavailable** and Inbox. When
signed out, sign in first; only the new account’s access counts. Simulator injection does
not verify APNs credentials, device registration or delivery.

## Signed-device smoke test after #1703–1708

1. Sign in, select a guild and allow task alerts.
2. Send a directive in Conversations and inspect its run in Work.
3. Lock the device and trigger a worker question.
4. Tap the alert. Verify the correct guild and task appear with current state.
5. Reply in the linked conversation and confirm one message arrives on desktop.
