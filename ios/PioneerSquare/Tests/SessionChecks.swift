import AuthenticationServices
import Foundation

private final class MemoryStorage: SessionStorage {
    var token: String?
    func read() -> String? { token }
    func save(_ token: String) { self.token = token }
    func remove() { token = nil }
}

private final class AuthServer: URLProtocol, @unchecked Sendable {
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
                ? #"[{"id":"a","name":"A"},{"id":"b","name":null}]"#
                : #"[{"id":"c","name":"C"}]"#
        case ("DELETE", "/auth/logout"):
            precondition(auth == "Bearer one")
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
    session.selectGuild("b")
    session.selectGuild("unknown")
    let restored = WorkspaceSession(client: client, keychain: storage)
    await restored.restore()
    precondition(restored.guildID == "b")
    await restored.signOut()
    precondition(restored.guilds.isEmpty && restored.account == nil && storage.token == nil)
    storage.token = "two"
    let second = WorkspaceSession(client: client, keychain: storage)
    await second.restore()
    precondition(second.guildID == "c" && second.account?.githubUsername == "second")
    storage.token = "expired"
    let expired = WorkspaceSession(client: client, keychain: storage)
    await expired.restore()
    precondition(expired.account == nil && expired.guildID == nil && storage.token == nil)
}
