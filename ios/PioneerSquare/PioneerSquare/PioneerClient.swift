import Foundation

struct AgentCard: Decodable {
    let name: String
    let version: String
}

struct GuildEvent: Decodable {
    let type: String
    let agentId: String?
    let taskId: String?
    let state: String?
    let conversationId: Int?
    let from: String?
    let role: String?
    let content: String?
    let userId: String?
    let line: String?
    let timestamp: String?
    let level: String?
    let detail: LogPage.Entry.Detail?
}

struct Account: Decodable {
    let githubUserId: String
    let githubUsername: String?
}

/// This device's registration, including which alerts the signed-in account wants.
struct PushRegistration: Encodable, Equatable {
    let token: String
    let questions: Bool
    let results: Bool
}

struct Guild: Identifiable, Decodable {
    let id: String
    let name: String?
}

// A redirected POST must not forward the verifier or credentials to another origin.
private final class NoRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(
        _ session: URLSession, task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest
    ) async -> URLRequest? { nil }
}

private struct Failure: Decodable { let detail: PioneerClient.Rejected }

struct PioneerClient {
    let origin: URL
    var session: URLSession = URLSession(configuration: .ephemeral)

    struct Unauthorized: Error {}

    struct Unavailable: Error {}
    struct HTMLResponse: Error {}
    /// A pull request failure the server explains, such as a rate limit or a moved head.
    struct Rejected: Error, Decodable {
        let code: String
        let message: String
    }

    func request<T: Decodable>(
        _ url: URL, method: String = "GET", token: String? = nil, body: (any Encodable)? = nil
    ) async throws -> T {
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData)
        request.httpMethod = method
        if let token {
            request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }
        if let body {
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try JSONEncoder().encode(body)
        }
        let diagnostics = await NetworkDiagnostics.shared
        let call = await diagnostics.begin(url, method: method)
        var status: Int?
        do {
            let (data, response) = try await session.data(for: request, delegate: NoRedirects())
            status = (response as? HTTPURLResponse)?.statusCode
            if status == 401 { throw Unauthorized() }
            if status == 403 || status == 404 { throw Unavailable() }
            guard let status, (200...299).contains(status) else {
                if let failure = try? JSONDecoder().decode(Failure.self, from: data),
                    failure.detail.code.hasPrefix("pull_")
                {
                    throw failure.detail
                }
                throw URLError(.badServerResponse)
            }
            if response.mimeType == "text/html" { throw HTMLResponse() }
            let decoder = JSONDecoder()
            decoder.keyDecodingStrategy = .convertFromSnakeCase
            let result = try decoder.decode(T.self, from: data)
            await diagnostics.finish(call, status: status)
            return result
        } catch {
            await diagnostics.finish(call, status: status, error: error)
            throw error
        }
    }

    func agentCard() async throws -> AgentCard {
        try await request(origin.appending(path: ".well-known/agent-card.json"))
    }

    func startLogin(verifier: String) async throws -> NativeLogin {
        let url = origin.appending(path: "auth/github/native/login").appending(queryItems: [
            URLQueryItem(name: "code_challenge", value: NativeLogin.challenge(for: verifier))
        ])
        let login: NativeLogin = try await request(url)
        guard login.url.scheme == "https", login.url.host == "github.com",
            login.url.path == "/login/oauth/authorize", !login.state.isEmpty
        else { throw URLError(.badServerResponse) }
        return login
    }

    func exchange(login: NativeLogin, callback: URL, verifier: String) async throws -> String {
        struct Session: Decodable { let loginToken: String }
        let result: Session = try await request(
            origin.appending(path: "auth/github/native/exchange"), method: "POST",
            body: [
                "code": try login.handoffCode(from: callback), "state": login.state,
                "code_verifier": verifier,
            ])
        guard !result.loginToken.isEmpty else { throw URLError(.badServerResponse) }
        return result.loginToken
    }

    func account(token: String) async throws -> Account {
        try await request(origin.appending(path: "auth/me"), token: token)
    }

    func guilds(token: String) async throws -> [Guild] {
        try await request(origin.appending(path: "guilds"), token: token)
    }

    func registerPush(_ registration: PushRegistration, token: String) async throws {
        try await updatePush(method: "POST", token: token, body: registration)
    }

    func unregisterPush(device: String, token: String) async throws {
        try await updatePush(method: "DELETE", token: token, body: ["token": device])
    }

    private func updatePush(method: String, token: String, body: any Encodable) async throws {
        let result: [String: String] = try await request(
            origin.appending(path: "api/push/register"), method: method, token: token, body: body)
        guard result["status"] == "ok" else { throw URLError(.badServerResponse) }
    }

    func logout(token: String) async throws {
        let _: [String: String] = try await request(
            origin.appending(path: "auth/logout"), method: "DELETE", token: token)
    }

    func guildSocket(guild: String, token: String) throws -> URLSessionWebSocketTask {
        guard !guild.isEmpty, guild.allSatisfy({ $0.isLetter || $0.isNumber || $0 == "-" }),
            !token.isEmpty, var parts = URLComponents(url: origin, resolvingAgainstBaseURL: false)
        else { throw URLError(.badURL) }
        parts.scheme = origin.scheme?.lowercased() == "http" ? "ws" : "wss"
        parts.path = "/ws/\(guild)"
        parts.queryItems = [URLQueryItem(name: "token", value: token)]
        guard let url = parts.url else { throw URLError(.badURL) }
        return session.webSocketTask(with: url)
    }
}
