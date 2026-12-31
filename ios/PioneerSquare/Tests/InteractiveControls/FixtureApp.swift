import SwiftUI
import Synchronization

@MainActor
func until(_ condition: () -> Bool) async throws {
    let deadline = ContinuousClock.now + .seconds(5)
    while !condition() {
        guard ContinuousClock.now < deadline else { throw URLError(.timedOut) }
        await Task.yield()
    }
}

private final class ControlsFixture: URLProtocol, @unchecked Sendable {
    static let scenario = ProcessInfo.processInfo.environment["CONTROLS_SCENARIO"] ?? "working"
    static let state = Mutex(
        scenario == "paused" || scenario == "disconnected" ? "awaiting-review" : "working")
    static let refreshes = Mutex(0)
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}
    override func startLoading() {
        let state = Self.state.withLock { $0 }
        var status = 200
        var json = "{}"
        switch (request.httpMethod!, request.url!.path) {
        case ("GET", "/guilds/fixture"):
            json = #"{"agents":[]}"#
        case ("GET", "/api/guilds/fixture/conversations"):
            json = "[]"
        case ("GET", "/guilds/fixture/tasks/inbox"):
            json =
                state == "cancelled"
                ? "[]"
                : #"[{"id":"t-ui","name":"Interactive fixture","description":"Fixture session","state":"\#(state)","task_type":"interactive"}]"#
        case ("GET", "/guilds/fixture/tasks/t-ui/actions"):
            let count = Self.refreshes.withLock {
                $0 += 1
                return $0
            }
            if Self.scenario == "failure" && count <= 2 { status = 503 }
            let actions: [String]
            if Self.scenario == "viewer" || state == "done" {
                actions = []
            } else if state == "awaiting-review" {
                actions =
                    Self.scenario == "disconnected"
                    ? ["cancel", "finalize"] : ["redirect", "cancel", "finalize"]
            } else {
                actions = ["message", "cancel"]
            }
            let data = try! JSONSerialization.data(withJSONObject: [
                "state": state, "actions": actions,
            ])
            json = String(decoding: data, as: UTF8.self)
        case ("POST", "/guilds/fixture/tasks/t-ui/actions"):
            let body = request.testBody()
            precondition(UUID(uuidString: body["request_id"] ?? "") != nil)
            precondition(body["state"] == state)
            if body["action"] == "redirect" || body["action"] == "message" {
                precondition(body["instructions"] == "Fixture instructions")
            }
            if body["action"] == "cancel" { Self.state.withLock { $0 = "cancelled" } }
            if body["action"] == "finalize" { Self.state.withLock { $0 = "done" } }
            if body["action"] == "redirect" { Self.state.withLock { $0 = "working" } }
            json = #"{"taskId":"t-ui","status":"accepted"}"#
        case ("GET", "/guilds/fixture/tasks/t-ui/logs"):
            json =
                #"{"logs":[{"line":"Fixture worker output","timestamp":null}],"next_cursor":null}"#
        case ("GET", "/guilds/fixture/usage/summary"):
            json =
                #"{"currency":"USD","input_tokens":0,"output_tokens":0,"cache_read_tokens":0,"cache_write_tokens":0,"estimated_cost":null,"known_cost":null,"pricing_complete":false,"usage_complete":false,"contributions":[]}"#
        default: fatalError("Unexpected fixture request: \(request.httpMethod!) \(request.url!)")
        }
        client?.urlProtocol(
            self,
            didReceive: HTTPURLResponse(
                url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!,
            cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data(json.utf8))
        client?.urlProtocolDidFinishLoading(self)
    }
}

@main
struct ControlsFixtureApp: App {
    var body: some Scene { WindowGroup { ControlsFixtureRoot() } }
}

private struct ControlsFixtureRoot: View {
    @State private var workspace: GuildWorkspace?
    var body: some View {
        Group {
            if let workspace {
                NavigationStack {
                    RunsView(workspace: workspace, inbox: false).navigationTitle("Work")
                }
            } else {
                ProgressView("Running iOS model checks")
            }
        }
        .task {
            do { try await checkInteractiveTask() } catch {
                fatalError("iOS checks failed: \(error)")
            }
            let config = URLSessionConfiguration.ephemeral
            config.protocolClasses = [ControlsFixture.self]
            let workspace = GuildWorkspace(
                api: WorkspaceAPI(
                    client: PioneerClient(
                        origin: URL(string: "https://fixture.invalid")!,
                        session: URLSession(configuration: config)), guild: "fixture",
                    token: "fixture"), userID: "fixture",
                expired: { fatalError("Unexpected expiry") })
            await workspace.refresh()
            self.workspace = workspace
        }
    }
}
