import Foundation

struct AgentCard: Decodable {
    let name: String
    let version: String
}

struct GuildEvent: Decodable {
    let type: String
    let taskId: String?
    let state: String?
}

struct PioneerClient {
    let origin: URL
    var session: URLSession = .shared

    func agentCard() async throws -> AgentCard {
        let url = origin.appending(path: ".well-known/agent-card.json")
        let (data, response) = try await session.data(from: url)
        guard (response as? HTTPURLResponse)?.statusCode == 200 else {
            throw URLError(.badServerResponse)
        }
        return try JSONDecoder().decode(AgentCard.self, from: data)
    }

    func guildSocket(guild: String, token: String) throws -> URLSessionWebSocketTask {
        guard !guild.isEmpty, guild.allSatisfy({ $0.isLetter || $0.isNumber || $0 == "-" }),
            !token.isEmpty, var parts = URLComponents(url: origin, resolvingAgainstBaseURL: false)
        else { throw URLError(.badURL) }
        parts.scheme = "wss"
        parts.path = "/ws/\(guild)"
        parts.queryItems = [URLQueryItem(name: "token", value: token)]
        guard let url = parts.url else { throw URLError(.badURL) }
        return session.webSocketTask(with: url)
    }
}
