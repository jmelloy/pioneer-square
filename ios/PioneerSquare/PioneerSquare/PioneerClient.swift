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
        _ url: URL, token: String? = nil
    ) async throws -> T {
        let request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData)
        return try await perform(token: token) { transport in
            let (data, _) = try await transport.send(request)
            let decoder = JSONDecoder()
            decoder.keyDecodingStrategy = .convertFromSnakeCase
            return try decoder.decode(T.self, from: data)
        }
    }

    func generated<T>(
        token: String? = nil, _ operation: (GeneratedAPI.Client) async throws -> T
    ) async throws -> T {
        try await perform(token: token) {
            try await operation(GeneratedAPI.Client(serverURL: origin, transport: $0))
        }
    }

    private func perform<T>(
        token: String?, _ operation: (PioneerTransport) async throws -> T
    ) async throws -> T {
        let transport = PioneerTransport(client: self, token: token)
        do {
            let result = try await operation(transport)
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
