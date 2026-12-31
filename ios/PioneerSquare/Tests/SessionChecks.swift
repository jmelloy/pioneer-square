import AuthenticationServices
import Foundation
import Synchronization

private final class MemoryStorage: SessionStorage {
    var token: String?
    func read() -> String? { token }
    func save(_ token: String) { self.token = token }
    func remove() { token = nil }
}

private final class AuthServer: URLProtocol, @unchecked Sendable {
    static let alertRequests = Mutex<[String]>([])
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        let url = request.url!
        let auth = request.value(forHTTPHeaderField: "Authorization")
        var status = 200
        let json: String
        switch (request.httpMethod, url.path) {
        case ("GET", "/auth/github/native/login"):
            precondition(url.query?.hasPrefix("code_challenge=") == true && auth == nil)
            json = #"{"url":"https://github.com/login/oauth/authorize?state=test","state":"test"}"#
        case ("POST", "/auth/github/native/exchange"):
            precondition(url.query == nil && auth == nil)
            json = #"{"login_token":"one"}"#
        case ("GET", "/auth/me"):
            switch auth {
            case "Bearer one": json = #"{"github_user_id":"1","github_username":"first"}"#
            case "Bearer two": json = #"{"github_user_id":"2","github_username":"second"}"#
            default:
                status = 401
                json = "{}"
            }
        case ("GET", "/guilds"):
            json =
                auth == "Bearer one"
                ? #"[{"id":"a","name":"A","created_at":"2026-01-01T00:00:00.123456Z","agent_count":0},{"id":"b","name":null,"created_at":"2026-01-01T00:00:00Z","agent_count":0},{"id":"abc123","created_at":"2026-01-01T00:00:00Z","agent_count":0}]"#
                : #"[{"id":"c","name":"C","created_at":"2026-01-01T00:00:00Z","agent_count":0},{"id":"abc123","created_at":"2026-01-01T00:00:00Z","agent_count":0}]"#
        case ("GET", "/guilds/a"), ("GET", "/guilds/b"):
            json = #"{"agents":[]}"#
        case ("GET", "/guilds/a/tasks/inbox"):
            json = #"[{"id":"t-a","description":"Saved task","state":"working"}]"#
        case ("GET", "/api/guilds/a/conversations"):
            json = #"[{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":1,"name":"Saved conversation","status":"active"}]"#
        case ("GET", "/guilds/abc123/tasks/t-example/alert"):
            if auth == "Bearer one" {
                json =
                    #"{"id":"t-example","state":"done","description":"Current task","conversation_id":42}"#
            } else {
                status = 404
                json = "{}"
            }
        case ("GET", "/guilds/abc123/tasks/t-missing/alert"):
            status = 404
            json = "{}"
        case ("POST", "/api/push/register"), ("DELETE", "/api/push/register"):
            precondition(auth == "Bearer one")
            Self.alertRequests.withLock { $0.append(request.httpMethod!) }
            json = #"{"status":"ok"}"#
        case ("DELETE", "/auth/logout"):
            precondition(auth == "Bearer one")
            precondition(Self.alertRequests.withLock { $0 } == ["POST", "DELETE"])
            json = #"{"status":"logged_out"}"#
        default: fatalError("Unexpected request")
        }
        let response = HTTPURLResponse(
            url: url, statusCode: status, httpVersion: nil, headerFields: nil)!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data(json.utf8))
        client?.urlProtocolDidFinishLoading(self)
    }
}

@MainActor
func checkSession() async {
    // RFC 7636, Appendix B.
    let verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    precondition(
        NativeLogin.challenge(for: verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")
    precondition(NativeLogin.newVerifier().count == 43)

    let config = URLSessionConfiguration.ephemeral
    config.protocolClasses = [AuthServer.self]
    let client = PioneerClient(
        origin: URL(string: "https://test.invalid")!, session: URLSession(configuration: config))
    let storage = MemoryStorage()
    let session = WorkspaceSession(client: client, keychain: storage)
    await session.restore()
    await session.signIn { _ in throw ASWebAuthenticationSessionError(.canceledLogin) }
    precondition(!session.busy && session.account == nil && storage.token == nil)
    precondition(
        session.message != nil, "Closing GitHub without a callback must explain how to retry")
    for invalid in [
        "pioneersquare://oauth/callback?state=wrong&code=abc",
        "pioneersquare://oauth/callback?state=test&error=access_denied",
        "pioneersquare://wrong/callback?state=test&code=abc",
        "pioneersquare://oauth/callback?state=test&code=abc&code=def",
    ] {
        await session.signIn { _ in URL(string: invalid)! }
        precondition(session.account == nil && storage.token == nil && session.message != nil)
    }
    await session.signIn { _ in URL(string: "pioneersquare://oauth/callback?state=test&code=abc")! }
    precondition(session.account?.githubUsername == "first" && session.guildID == "a")
    precondition(session.message == nil)
    let firstWorkspace = session.workspace!
    await firstWorkspace.refresh()
    precondition(!firstWorkspace.loading && firstWorkspace.runs.count == 1)
    session.selectGuild("b")
    precondition(session.workspace?.runs.isEmpty == true, "Never show another guild's content")
    session.selectGuild("a")
    precondition(session.workspace === firstWorkspace, "Returning to a guild must retain its snapshot")
    precondition(session.workspace?.runs.first?.id == "t-a" && session.workspace?.loading == false)
    session.selectGuild("b")
    session.selectGuild("unknown")
    let restored = WorkspaceSession(client: client, keychain: storage)
    let device = TestDevice()
    device.allowed = true
    let suite = UUID().uuidString
    let defaults = UserDefaults(suiteName: suite)!
    defer { defaults.removePersistentDomain(forName: suite) }
    let alerts = TaskAlerts(client: client, device: device, defaults: defaults)
    restored.alerts = alerts
    let fixture = URL(fileURLWithPath: "../Fixtures/task-alert.apns")
    let payload =
        try! JSONSerialization.jsonObject(with: Data(contentsOf: fixture)) as! [String: Any]
    for (key, value) in [
        ("kind", "unexpected" as Any), ("version", 2), ("version", true), ("version", "1"),
        ("guild_id", "../other"), ("task_id", "https://example.org"), ("task_id", "t-a?x"),
    ] {
        var invalid = payload
        invalid[key] = value
        precondition(TaskAlert(invalid) == nil)
    }
    alerts.pending = TaskAlert(payload)
    let signedOut = await restored.openAlert()
    precondition(signedOut == .ignored && alerts.pending != nil)
    await restored.restore()
    precondition(restored.guildID == "b")
    let coldLaunch = await restored.openAlert()
    precondition(coldLaunch == .opened && restored.guildID == "abc123")
    precondition(restored.workspace?.alertRun?.conversationId == 42)
    precondition(restored.workspace?.alertRun?.state == "done" && alerts.pending == nil)
    let duplicate = await restored.openAlert()
    precondition(duplicate == .ignored)
    var result = payload
    result["kind"] = "task-result"
    result["url"] = "https://example.org/ignored"
    alerts.pending = TaskAlert(result)
    let active = await restored.openAlert()
    precondition(active == .opened)
    result["task_id"] = "t-missing"
    alerts.pending = TaskAlert(result)
    let missing = await restored.openAlert()
    precondition(missing == .unavailable && restored.workspace?.alertRun == nil)
    alerts.setEnabled(true)
    alerts.received(Data([1]))
    await alerts.waitForUpdate()
    precondition(alerts.status == .enabled)
    await restored.signOut()
    precondition(alerts.status == .off && device.stopped)
    precondition(restored.guilds.isEmpty && restored.account == nil && storage.token == nil)
    await session.signOut()
    await session.signIn { _ in URL(string: "pioneersquare://oauth/callback?state=test&code=abc")! }
    precondition(session.workspace !== firstWorkspace && session.workspace?.runs.isEmpty == true,
        "Signing out must discard cached guild content")
    storage.token = "two"
    let second = WorkspaceSession(client: client, keychain: storage)
    second.alerts = alerts
    await second.restore()
    alerts.pending = TaskAlert(payload)
    let wrongAccount = await second.openAlert()
    precondition(wrongAccount == .unavailable && second.workspace?.alertRun == nil)
    precondition(second.guildID == "c" && second.account?.githubUsername == "second")
    storage.token = "expired"
    let expired = WorkspaceSession(client: client, keychain: storage)
    await expired.restore()
    precondition(expired.account == nil && expired.guildID == nil && storage.token == nil)
}
