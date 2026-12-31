import Foundation
import GeneratedAPI
import OpenAPIRuntime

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

typealias Account = Components.Schemas.AuthMeOut
typealias PushRegistration = Components.Schemas.RegisterRequest
typealias Guild = Components.Schemas.GuildListItemOut

extension GeneratedAPI.Components.Schemas.GuildListItemOut: Swift.Identifiable {}

// A redirected POST must not forward the verifier or credentials to another origin.
private final class NoRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(
        _ session: URLSession, task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest
    ) async -> URLRequest? { nil }
}

private struct Failure: Decodable { let detail: PioneerClient.Rejected }

struct PioneerClient: Sendable {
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
            let (data, response) = try await send(request)
            status = response.statusCode
            try validate(data, response: response)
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

    func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let (data, response) = try await session.data(for: request, delegate: NoRedirects())
        guard let response = response as? HTTPURLResponse else {
            throw URLError(.badServerResponse)
        }
        return (data, response)
    }

    func validate(_ data: Data, response: HTTPURLResponse) throws {
        if response.statusCode == 401 { throw Unauthorized() }
        if response.statusCode == 403 || response.statusCode == 404 { throw Unavailable() }
        guard (200...299).contains(response.statusCode) else {
            if let failure = try? JSONDecoder().decode(Failure.self, from: data),
                failure.detail.code.hasPrefix("pull_")
            {
                throw failure.detail
            }
            throw URLError(.badServerResponse)
        }
        if response.mimeType == "text/html" { throw HTMLResponse() }
    }

    func generated<T>(
        token: String? = nil, _ operation: (GeneratedAPI.Client) async throws -> T
    ) async throws -> T {
        let transport = PioneerTransport(client: self, token: token)
        do {
            let result = try await operation(GeneratedAPI.Client(serverURL: origin, transport: transport))
            await transport.finish()
            return result
        } catch {
            let underlying = (error as? ClientError)?.underlyingError ?? error
            await transport.finish(error: underlying)
            throw underlying
        }
    }

    func agentCard() async throws -> AgentCard {
        try await request(origin.appending(path: ".well-known/agent-card.json"))
    }

    func startLogin(verifier: String) async throws -> NativeLogin {
        let login = try await generated {
            try await $0.nativeLogin(query: .init(codeChallenge: NativeLogin.challenge(for: verifier)))
                .ok.body.json
        }
        _ = try login.authorizationURL
        return login
    }

    func exchange(login: NativeLogin, callback: URL, verifier: String) async throws -> String {
        let code = try login.handoffCode(from: callback)
        let result = try await generated {
            try await $0.nativeExchange(body: .json(.init(
                code: code, codeVerifier: verifier, state: login.state
            ))).ok.body.json
        }
        guard !result.loginToken.isEmpty else { throw URLError(.badServerResponse) }
        return result.loginToken
    }

    func account(token: String) async throws -> Account {
        try await generated(token: token) { try await $0.getAccount().ok.body.json }
    }

    func guilds(token: String) async throws -> [Guild] {
        try await generated(token: token) { try await $0.listGuilds().ok.body.json }
    }

    func registerPush(_ registration: PushRegistration, token: String) async throws {
        let result = try await generated(token: token) {
            try await $0.registerPush(body: .json(registration)).ok.body.json
        }
        guard result.status == "ok" else { throw URLError(.badServerResponse) }
    }

    func unregisterPush(device: String, token: String) async throws {
        let result = try await generated(token: token) {
            try await $0.unregisterPush(body: .json(.init(token: device))).ok.body.json
        }
        guard result.status == "ok" else { throw URLError(.badServerResponse) }
    }

    func logout(token: String) async throws {
        _ = try await generated(token: token) { try await $0.logout().ok.body.json }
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
