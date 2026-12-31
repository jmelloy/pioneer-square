#if NOTIFICATION_NAVIGATION_CHECKS
    import Foundation
    import SwiftUI

    private final class AlertStorage: SessionStorage {
        func read() -> String? { "notification-check" }
        func save(_ token: String) {}
        func remove() {}
    }

    private struct AlertCheckDevice: AlertDevice {
        func authorized(prompt: Bool) async throws -> Bool { false }
        func register() {}
        func stop() {}
    }

    private final class AlertNavigationServer: URLProtocol, @unchecked Sendable {
        override class func canInit(with request: URLRequest) -> Bool { true }
        override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
        override func stopLoading() {}

        override func startLoading() {
            let json: String
            switch request.url!.path {
            case "/auth/me": json = #"{"github_user_id":"notification-check"}"#
            case "/guilds": json = #"[{"id":"abc123","created_at":"2026-01-01T00:00:00.123456Z","agent_count":0},{"id":"other","created_at":"2026-01-01T00:00:00Z","agent_count":0}]"#
            case "/guilds/abc123", "/guilds/other": json = #"{"agents":[],"workers":[]}"#
            case "/guilds/abc123/tasks/inbox", "/guilds/other/tasks/inbox": json = "[]"
            case "/api/guilds/abc123/conversations", "/api/guilds/other/conversations": json = "[]"
            case "/guilds/abc123/usage/summary", "/guilds/other/usage/summary":
                json = #"{"currency":"USD","input_tokens":0,"output_tokens":0,"cache_read_tokens":0,"cache_write_tokens":0,"estimated_cost":null,"known_cost":null,"pricing_complete":false,"usage_complete":false,"contributions":[]}"#
            case let path where path.hasSuffix("/alert"):
                let task = request.url!.deletingLastPathComponent().lastPathComponent
                json = "{\"id\":\"\(task)\",\"state\":\"done\",\"description\":\"Completed task\"}"
            case let path where path.hasSuffix("/actions"):
                json = #"{"state":"done","actions":[]}"#
            case let path where path.hasSuffix("/logs"):
                json = #"{"logs":[],"next_cursor":null}"#
            default:
                preconditionFailure("Unexpected notification-check request: \(request.url!.path)")
            }
            let response = HTTPURLResponse(
                url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: Data(json.utf8))
            client?.urlProtocolDidFinishLoading(self)
        }
    }

    // Unlike the offline model checks, this hosts the real tab and navigation stacks.
    @main
    struct NotificationNavigationChecks: App {
        @State private var session: WorkspaceSession

        init() {
            let config = URLSessionConfiguration.ephemeral
            config.protocolClasses = [AlertNavigationServer.self]
            let client = PioneerClient(
                origin: URL(string: "https://notification-check.invalid")!,
                session: URLSession(configuration: config))
            let session = WorkspaceSession(client: client, keychain: AlertStorage())
            session.alerts = TaskAlerts(client: client, device: AlertCheckDevice())
            _session = State(initialValue: session)
        }

        var body: some Scene {
            WindowGroup {
                WorkspaceView(session: session).task {
                    await session.restore()
                    await session.workspace?.refresh()
                    for (guild, task) in [
                        ("abc123", "t-example"), ("abc123", "t-example"),
                        ("abc123", "t-second"), ("other", "t-third"),
                    ] {
                        session.alerts?.pending = TaskAlert([
                            "version": 1, "kind": "task-result", "guild_id": guild,
                            "task_id": task,
                        ])
                        // Let SwiftUI finish the tab switch and destination transition.
                        try? await Task.sleep(for: .seconds(1))
                        precondition(session.alerts?.pending == nil, "Tap was not consumed")
                        precondition(session.guildID == guild, "Tap opened the wrong guild")
                        precondition(
                            session.workspace?.alertRun?.id == task,
                            "Navigation teardown dismissed the newly opened task")
                    }
                    print("Pioneer Square notification navigation checks passed")
                    exit(0)
                }
            }
        }
    }
#endif
