import Foundation

struct Run: Identifiable, Decodable {
    let id: String
    let name: String?
    let description: String
    let state: String
    let question: String?
    let issueRepo: String?
    let workerId: String?
    let conversationId: Int?
    let canStartConversation: Bool?
    let finishedAt: String?
    let latestOutput: String?
    private let prUrl: String?

    var title: String {
        if let name, !name.isEmpty { return name }
        return description
    }
    var pullRequest: URL? {
        guard let prUrl, let url = URL(string: prUrl), url.scheme == "https",
            url.host == "github.com", url.user == nil, url.password == nil
        else { return nil }
        return url
    }

    enum Inbox: String, CaseIterable {
        case question = "Needs input"
        case failure = "Failed"
        case review = "Ready for review"
        case completed = "Completed"
    }

    var section: Inbox? {
        if question != nil { return .question }
        switch state {
        case "failed", "error": return .failure
        case "awaiting-review" where pullRequest != nil: return .review
        case "done": return .completed
        default: return nil
        }
    }
}

struct Conversation: Identifiable, Decodable {
    let id: Int
    let userId: String?
    let name: String?
    let preview: String?
    let status: String?
    var title: String { name ?? "Conversation #\(id)" }
}

struct ChatLine: Identifiable, Decodable {
    let id: Int
    let content: String
    let authorName: String?
    let fromAgent: String?
    let role: String?
    let userId: String?
    let createdAt: String
}

struct LogPage: Decodable {
    struct Entry: Decodable {
        let line: String
        let timestamp: String?

        // REST and WebSocket encoders may spell the same UTC offset differently.
        var key: String? {
            timestamp.map { $0.replacingOccurrences(of: "+00:00", with: "Z") + "\n" + line }
        }
    }
    let logs: [Entry]
    let nextCursor: Int?

    func unsaved(_ live: [Entry]) -> [Entry] {
        let saved = Set(logs.compactMap(\.key))
        return live.filter { $0.key.map(saved.contains) != true }
    }
}

struct GuildRoster: Decodable {
    struct Agent: Decodable {
        let workerId: String?
        let workerName: String?
        let state: String
    }
    let agents: [Agent]
    var workers: [String: String] {
        var names: [String: String] = [:]
        for agent in agents where agent.state != "offline" {
            if let id = agent.workerId { names[id] = agent.workerName ?? names[id] ?? id }
        }
        return names
    }
}

struct WorkspaceAPI {
    let client: PioneerClient
    let guild: String
    let token: String

    private var base: URL { client.origin.appending(path: "guilds").appending(component: guild) }
    private var threads: URL {
        client.origin.appending(path: "api/guilds").appending(component: guild)
            .appending(path: "conversations")
    }

    func roster() async throws -> GuildRoster {
        try await client.request(base, token: token)
    }

    func runs() async throws -> (items: [Run], supportsInbox: Bool) {
        do {
            return (
                try await client.request(base.appending(path: "tasks/inbox"), token: token), true
            )
        } catch is PioneerClient.HTMLResponse {
            // Before the Inbox route rolls out, the SPA serves its index for this path.
            return (try await client.request(base.appending(path: "tasks"), token: token), false)
        }
    }

    func logs(taskID: String, cursor: Int) async throws -> LogPage {
        let url = base.appending(path: "tasks").appending(component: taskID).appending(path: "logs")
            .appending(queryItems: [
                URLQueryItem(name: "cursor", value: String(cursor)),
                URLQueryItem(name: "limit", value: "100"),
            ])
        return try await client.request(url, token: token)
    }

    func conversations() async throws -> [Conversation] {
        try await client.request(threads, token: token)
    }

    func conversation(_ id: Int) async throws -> Conversation {
        try await client.request(threads.appending(component: String(id)), token: token)
    }

    func history(_ id: Int, before: Int? = nil) async throws -> [ChatLine] {
        var url = threads.appending(path: "\(id)/messages")
        if let before {
            url = url.appending(queryItems: [URLQueryItem(name: "before_id", value: String(before))]
            )
        }
        return try await client.request(url, token: token)
    }

    func post(_ content: String, to id: Int?, taskID: String?) async throws -> Int {
        struct Receipt: Decodable { let conversationId: Int }
        let url = id.map { threads.appending(path: "\($0)/messages") } ?? threads
        var body = ["content": content]
        body["task_id"] = taskID
        let receipt: Receipt = try await client.request(
            url, method: "POST", token: token, body: body)
        return receipt.conversationId
    }
}
