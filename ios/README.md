# Pioneer Square for iPhone, iPad and Mac

Open `PioneerSquare/PioneerSquare.xcodeproj` in Xcode 16 or newer. Choose the shared
**PioneerSquare** scheme and **My Mac** or an installed iPhone or iPad simulator, then
press **⌘R**. One SwiftUI target supports iOS/iPadOS 18+ and native macOS 15+.
No Vue server, signing team or third-party packages are needed for local development.
Install simulator runtimes in Xcode → Settings → Components if the device list is empty.

## Connect and sign in

The app opens in Inbox. Each section has its own navigation stack. Open
**More → Server details**, switch sections, then return to check that navigation is preserved.
Choose **Check connection** to read the public agent card and display the server name
and version. This checks reachability, not authentication. Set `PIONEER_BACKEND_URL`
in `PioneerSquare/Info.plist` to an HTTPS origin without credentials, path or query.

Choose **More → Sign in with GitHub**. The deployment must serve the native routes
below and configure GitHub OAuth with `GITHUB_REDIRECT_URI` pointing at the backend’s
HTTPS `/auth/github/callback`, not the SPA. The browser returns a one-time code via
`pioneersquare://oauth/callback`. The app trades it and its PKCE verifier for a
session. The five-minute login and 60-second handoff are process-local: all three
requests must reach the same backend process. Restart sign-in after a deploy.

Only the app session token goes in Keychain. Under More, select a guild, relaunch
and check that it is restored only if membership is still valid. Sign out, then
verify that a different account cannot see the previous guild. If offline, sign-out
clears local credentials but cannot revoke the server session.

Inbox, Conversations and Work are placeholders. No guild socket opens at launch
and the app does not request notification permission.

## Build and check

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
swiftc -swift-version 6 PioneerSquare/{AppConfig,NativeLogin,PioneerClient,SessionKeychain,WorkspaceSession}.swift \
  Tests/*.swift -o build/client-checks && build/client-checks
```

## Backend integration map

| Work | Existing backend routes | Remaining work |
| --- | --- | --- |
| Server details | `GET /.well-known/agent-card.json` | Available now. |
| Session (#1703) | `GET /auth/github/native/login`, `POST /auth/github/native/exchange`, `GET /auth/me`, `GET /guilds`, `DELETE /auth/logout` | Requires the HTTPS callback above. |
| Conversations (#1704) | `GET /api/guilds/{guild}/conversations`, `GET/POST /api/guilds/{guild}/conversations/{id}/messages` | Load history and send directives in the selected thread. |
| Work (#1704) | `GET /guilds/{guild}/tasks`, `GET /guilds/{guild}/tasks/{task}/logs`, `GET /api/task/{task}/log` | The default task list excludes finished tasks. Check history coverage before building Inbox. |
| Live state (#1705) | `WSS /ws/{guild}?token=…` | `guildSocket` returns a suspended task. Verify membership, resume it, reconcile events with REST after sleep. Never log the URL. |
| Alerts (#1706–1708) | `POST/DELETE /api/push/register` | Add native registration, dispatch and tap routing. Keep signing credentials local. |

Use the public guild slug in paths. The backend, not the app, runs the Foreman and workers.

## Signed-device smoke test after #1703–1708

1. Sign in, select a guild and allow task alerts.
2. Send a directive in Conversations and inspect its run in Work.
3. Lock the device and trigger a worker question.
4. Tap the alert. Verify the correct guild and task appear with current state.
5. Reply in the linked conversation and confirm one message arrives on desktop.
