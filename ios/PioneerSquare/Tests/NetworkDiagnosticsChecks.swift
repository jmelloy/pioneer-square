import Foundation
import Synchronization

private final class DiagnosticsServer: URLProtocol, @unchecked Sendable {
    static let pending = Mutex<[DiagnosticsServer]>([])
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() { Self.pending.withLock { $0.append(self) } }
    override func stopLoading() {
        let id = ObjectIdentifier(self)
        Self.pending.withLock { calls in
            if let index = calls.firstIndex(where: { ObjectIdentifier($0) == id }) {
                calls.remove(at: index)
            }
        }
    }

    static var paths: Set<String> {
        pending.withLock { Set($0.map { $0.request.url!.path }) }
    }

    static func complete(
        _ path: String, status: Int = 200, json: String = "{}",
        mime: String = "application/json", error: URLError? = nil
    ) {
        let call = pending.withLock { calls in
            let index = calls.firstIndex { $0.request.url!.path == path }!
            return calls.remove(at: index)
        }
        if let error {
            call.client?.urlProtocol(call, didFailWithError: error)
            return
        }
        let response = HTTPURLResponse(
            url: call.request.url!, statusCode: status, httpVersion: nil,
            headerFields: ["Content-Type": mime])!
        call.client?.urlProtocol(call, didReceive: response, cacheStoragePolicy: .notAllowed)
        call.client?.urlProtocol(call, didLoad: Data(json.utf8))
        call.client?.urlProtocolDidFinishLoading(call)
    }
}

private final class DiagnosticsStorage: SessionStorage {
    func read() -> String? { "secret-session" }
    func save(_ token: String) {}
    func remove() {}
}

@MainActor
func checkNetworkDiagnostics() async throws {
    let diagnostics = NetworkDiagnostics.shared
    diagnostics.clear()
    let config = URLSessionConfiguration.ephemeral
    config.protocolClasses = [DiagnosticsServer.self]
    let client = PioneerClient(
        origin: URL(string: "https://diagnostics.invalid")!, session: URLSession(configuration: config))

    let success = Task {
        var request = URLRequest(url:
            URL(string: "https://user:password@test.invalid:8443/test?code=secret#private")!)
        request.httpMethod = "POST"
        request.httpBody = try JSONEncoder().encode(["code_verifier": "private"])
        let transport = PioneerTransport(client: client, token: "secret")
        let (data, _) = try await transport.send(request)
        let result = try JSONDecoder().decode([String: String].self, from: data)
        await transport.finish()
        return result
    }
    try await until { DiagnosticsServer.paths == ["/test"] }
    let pending = diagnostics.calls.first!
    precondition(pending.method == "POST" && pending.endpoint == "test.invalid:8443/test")
    precondition(pending.label == "Pending" && pending.duration == nil && pending.elapsed >= 0)
    DiagnosticsServer.complete("/test", status: 201, json: #"{"status":"ok"}"#)
    let result = try await success.value
    precondition(result["status"] == "ok")
    let completed = diagnostics.calls.first!
    precondition(completed.id == pending.id && completed.status == 201)
    precondition(completed.duration! >= 0 && completed.failure == nil)
    let elapsed = completed.elapsed
    await Task.yield()
    precondition(completed.elapsed == elapsed, "Completed durations must stop increasing")

    for (path, status, json, mime, error, label) in [
        ("/unauthorized", 401, "{}", "application/json", nil, "Unauthorized"),
        ("/unavailable", 404, "{}", "application/json", nil, "Unavailable"),
        ("/server", 503, "{}", "application/json", nil, "Network error (-1011)"),
        ("/decode", 200, "invalid", "application/json", nil, "Invalid response"),
        ("/html", 200, "{}", "text/html", nil, "Unexpected HTML"),
        ("/rejected", 429, #"{"detail":{"code":"pull_rate_limit","message":"secret"}}"#,
            "application/json", nil, "Request rejected"),
        ("/timeout", 200, "{}", "application/json", URLError(.timedOut), "Timed out"),
    ] as [(String, Int, String, String, URLError?, String)] {
        let task = Task {
            let _: [String: String] = try await client.request(client.origin.appending(path: path))
        }
        try await until { DiagnosticsServer.paths == [path] }
        DiagnosticsServer.complete(path, status: status, json: json, mime: mime, error: error)
        do {
            try await task.value
            fatalError("Expected request failure")
        } catch {
            if path == "/unauthorized" { precondition(error is PioneerClient.Unauthorized) }
            if path == "/timeout" { precondition((error as? URLError)?.code == .timedOut) }
        }
        let call = diagnostics.calls.first!
        precondition(call.failure == label && call.duration != nil)
        precondition(call.status == (error == nil ? status : nil))
    }

    let cancelled = Task {
        let _: [String: String] = try await client.request(client.origin.appending(path: "cancel"))
    }
    try await until { DiagnosticsServer.paths == ["/cancel"] }
    cancelled.cancel()
    _ = await cancelled.result
    precondition(diagnostics.calls.first?.failure == "Cancelled")

    let cleared = diagnostics.begin(client.origin, method: "GET")
    diagnostics.clear()
    diagnostics.finish(cleared, status: 200)
    precondition(diagnostics.calls.isEmpty, "Finishing cleared requests must not restore them")
    var first: UUID?
    for index in 0...NetworkDiagnostics.capacity {
        let id = diagnostics.begin(client.origin.appending(path: "\(index)"), method: "GET")
        if index == 0 { first = id }
    }
    precondition(diagnostics.calls.count == NetworkDiagnostics.capacity)
    precondition(!diagnostics.calls.contains { $0.id == first })
    diagnostics.finish(first!, status: 200)
    diagnostics.clear()

    // The server withholds every response: all independent paths must start before any finish.
    let selectionKey = "guild.\(client.origin.absoluteString).1"
    UserDefaults.standard.removeObject(forKey: selectionKey)
    defer { UserDefaults.standard.removeObject(forKey: selectionKey) }
    let session = WorkspaceSession(client: client, keychain: DiagnosticsStorage())
    let restore = Task { await session.restore() }
    try await until { DiagnosticsServer.paths == ["/auth/me", "/guilds"] }
    DiagnosticsServer.complete("/auth/me", json: #"{"github_user_id":"1"}"#)
    DiagnosticsServer.complete("/guilds", json: "[]")
    await restore.value
    precondition(session.account?.githubUserId == "1" && !session.needsRestore)

    let suite = UUID().uuidString
    let defaults = UserDefaults(suiteName: suite)!
    defer { defaults.removePersistentDomain(forName: suite) }
    let alerts = TaskAlerts(client: client, device: TestDevice(), defaults: defaults)
    session.alerts = alerts
    let payload = try JSONSerialization.jsonObject(
        with: Data(contentsOf: URL(fileURLWithPath: "../Fixtures/task-alert.apns"))) as! [String: Any]
    alerts.pending = TaskAlert(payload)
    let open = Task { await session.openAlert() }
    let alertPath = "/guilds/abc123/tasks/t-example/alert"
    try await until { DiagnosticsServer.paths == [alertPath, "/guilds"] }
    DiagnosticsServer.complete(alertPath, json: #"{"id":"t-example","state":"done","description":"Test"}"#)
    DiagnosticsServer.complete("/guilds", json: #"[{"id":"abc123","created_at":"2026-01-01T00:00:00.123456Z","agent_count":0}]"#)
    let opened = await open.value
    precondition(opened == .opened && session.guildID == "abc123")
    session.workspace?.dismissAlert()

    let refresh = Task { await session.workspace!.refresh() }
    let roster = "/guilds/abc123"
    let inbox = "/guilds/abc123/tasks/inbox"
    let threads = "/api/guilds/abc123/conversations"
    try await until { DiagnosticsServer.paths == [roster, inbox, threads] }
    DiagnosticsServer.complete(roster, json: #"{"workers":[],"agents":[]}"#)
    DiagnosticsServer.complete(inbox, json: "[]")
    DiagnosticsServer.complete(threads, json: "[]")
    await refresh.value
    precondition(session.workspace?.error == nil)
    diagnostics.clear()
}
