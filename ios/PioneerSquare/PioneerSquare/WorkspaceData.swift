import Foundation
import GeneratedAPI

struct Run: Identifiable, Decodable {
    let id: String
    let name: String?
    let description: String
    let state: String
    let question: String?
    let issueRepo: String?
    let workerId: String?
    let tool: String?
    let model: String?
    let taskType: String?
    let conversationId: Int?
    let canStartConversation: Bool?
    let createdAt: String?
    let finishedAt: String?
    private let inboxKind: String?
    private let inboxAt: String?
    let notificationId: Int?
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
        case review = "Needs review"
        case notification = "Notifications"
    }

    var section: Inbox? {
        // Work is guild-wide. Only the server knows which events belong in my Inbox.
        switch inboxKind {
        case "needs-input": return .question
        case "needs-review": return .review
        case "notification": return .notification
        default: return question == nil ? nil : .question
        }
    }

    var isActive: Bool {
        finishedAt == nil && !["done", "failed", "error", "cancelled"].contains(state)
    }

    func timestamp(inbox: Bool) -> Date? {
        guard let value = (inbox ? inboxAt : nil) ?? finishedAt ?? createdAt else { return nil }
        let format = Date.ISO8601FormatStyle(includingFractionalSeconds: value.contains("."))
        return try? format.parse(value)
    }
}

typealias Conversation = Components.Schemas.ConversationOut

extension GeneratedAPI.Components.Schemas.ConversationOut: Swift.Identifiable {
    var title: String { name ?? "Conversation #\(id)" }

    var nextCheckDate: Date? {
        guard let nextCheckAt else { return nil }
        let format = Date.ISO8601FormatStyle(includingFractionalSeconds: nextCheckAt.contains("."))
        return try? format.parse(nextCheckAt)
    }

    func canEdit(user: String) -> Bool { userId == nil || userId == user }

    static func normalizedName(_ name: String) -> String {
        name.split(whereSeparator: \.isWhitespace).joined(separator: " ")
    }
}

struct ChatLine: Identifiable, Decodable {
    let id: String
    let content: String
    let authorName: String?
    let fromAgent: String?
    let role: String?
    let userId: String?
    let createdAt: String
    var source: String? = nil
    var level: String? = nil
    var detail: LogPage.Entry.Detail? = nil
    var taskId: String? = nil
    var isError: Bool? = nil

    var isLog: Bool { id.hasPrefix("log:") }

    var timestamp: Date {
        let format = Date.ISO8601FormatStyle(includingFractionalSeconds: createdAt.contains("."))
        return (try? format.parse(createdAt)) ?? .distantPast
    }

    static func merged(_ existing: [ChatLine], with page: [ChatLine]) -> [ChatLine] {
        var unique = Dictionary(uniqueKeysWithValues: existing.map { ($0.id, $0) })
        for line in page { unique[line.id] = line }
        return unique.values.map { (line: $0, timestamp: $0.timestamp) }.sorted {
            if $0.timestamp != $1.timestamp { return $0.timestamp < $1.timestamp }
            if $0.line.isLog != $1.line.isLog { return $0.line.isLog }
            return $0.line.id < $1.line.id
        }.map(\.line)
    }
}

struct ConversationPage: Decodable {
    let messages: [ChatLine]
    let hasPrevious: Bool

    // Pages count chat Messages, not the interleaved TaskLogs.
    var oldestMessage: ChatLine? { messages.first { !$0.isLog } }
}

struct LogPage: Decodable {
    struct Entry: Decodable, Equatable {
        struct Detail: Decodable, Equatable {
            let raw: LogJSON
            var toolType: String? { raw["toolType"].string }

            init(from decoder: any Decoder) throws {
                raw = try LogJSON(from: decoder)
            }
        }

        let line: String
        let timestamp: String?
        var level: String? = nil
        var detail: Detail? = nil
        var agentId: String? = nil

        // REST and WebSocket encoders may spell the same UTC offset differently.
        var key: String? {
            timestamp.map {
                $0.replacingOccurrences(of: "+00:00", with: "Z") + "\n" + line
                    + (agentId.map { "\n" + $0 } ?? "")
            }
        }
    }
    let logs: [Entry]
    let nextCursor: String?

    func unsaved(_ live: [Entry]) -> [Entry] {
        let saved = Set(logs.compactMap(\.key))
        return live.filter { $0.key.map(saved.contains) != true }
    }
}

struct GuildRoster: Decodable {
    struct Agent: Decodable {
        let id: String?
        let name: String?
        let type: String?
        let workerId: String?
        let workerName: String?
        let state: String
        let currentTaskId: String?

        var isLiveWorker: Bool { state != "offline" && (type == nil || type == "worker") }
    }
    struct Slot: Identifiable, Hashable {
        let id: String
        let workerID: String
        let label: String
    }
    struct Worker: Decodable {
        let id: String
        let name: String?
        let state: String
    }
    struct DashboardWorker: Identifiable {
        let id: String
        let name: String
        let state: String
        let agents: [Agent]

        var occupied: Int {
            agents.count { $0.currentTaskId != nil || !["idle", "error"].contains($0.state) }
        }
        var capacity: String {
            "\(occupied)/\(agents.count) live slots occupied"
        }
    }
    let agents: [Agent]
    let canStartInteractive: Bool?
    var registeredWorkers: [Worker]? = nil

    enum CodingKeys: String, CodingKey {
        case agents, canStartInteractive
        case registeredWorkers = "workers"
    }

    var dashboard: [DashboardWorker] {
        var live: [String: Agent] = [:]
        for agent in agents where agent.isLiveWorker {
            guard let id = agent.id, !id.isEmpty, let workerID = agent.workerId,
                !workerID.isEmpty
            else { continue }
            live[id] = agent
        }
        let grouped = Dictionary(grouping: live.values, by: { $0.workerId! })
        // Registrations outlive worker processes. Only live slots establish presence.
        return grouped.keys.sorted().map { id in
            let worker = registeredWorkers?.first { $0.id == id }
            let slots = (grouped[id] ?? []).sorted { $0.id! < $1.id! }
            let state: String
            if slots.contains(where: { $0.state == "error" }) {
                state = "Error"
            } else if slots.contains(where: {
                $0.currentTaskId != nil || ["working", "busy", "thinking"].contains($0.state)
            }) {
                state = "Busy"
            } else {
                state = slots.allSatisfy { $0.state == "idle" } ? "Idle" : "Unknown"
            }
            return DashboardWorker(
                id: id, name: worker?.name ?? slots.first?.workerName ?? id,
                state: state, agents: slots)
        }
    }

    func workerName(_ id: String) -> String {
        registeredWorkers?.first { $0.id == id }?.name ?? workers[id] ?? id
    }

    var freeSlots: [Slot] {
        guard canStartInteractive == true else { return [] }
        return agents.compactMap { agent in
            guard let id = agent.id, !id.isEmpty, let workerID = agent.workerId, !workerID.isEmpty,
                agent.type == nil || agent.type == "worker", agent.currentTaskId == nil,
                agent.state == "idle" || agent.state == "error"
            else { return nil }
            return Slot(
                id: id, workerID: workerID,
                label: "\(agent.workerName ?? workerID) · \(agent.name ?? id)")
        }.sorted { $0.label < $1.label }
    }
    var workers: [String: String] {
        var names = Dictionary(uniqueKeysWithValues: dashboard.map { ($0.id, $0.name) })
        // Older servers can omit live agent IDs but still supply worker names.
        for agent in agents where agent.isLiveWorker {
            if let id = agent.workerId { names[id] = agent.workerName ?? names[id] ?? id }
        }
        return names
    }
}

struct WorkspaceAPI {
    let client: PioneerClient
    let guild: String
    let token: String

    var base: URL { client.origin.appending(path: "guilds").appending(component: guild) }
    private var threads: URL {
        client.origin.appending(path: "api/guilds").appending(component: guild)
            .appending(path: "conversations")
    }

    func roster() async throws -> GuildRoster {
        // Native history loads per conversation; the guild's recent messages are unused.
        let url = base.appending(queryItems: [URLQueryItem(name: "include_messages", value: "false")])
        return try await client.request(url, token: token)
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

    func markRead(taskID: String, notificationID: Int) async throws {
        let result = try await client.generated(token: token) {
            try await $0.readNotification(path: .init(
                guildId: guild, taskId: taskID, notificationId: notificationID
            )).ok.body.json
        }
        guard result.status == .ok else { throw URLError(.badServerResponse) }
    }

    func markRead(notificationIDs: [Int]) async throws {
        // The server accepts at most 500 IDs per request.
        for start in stride(from: 0, to: notificationIDs.count, by: 500) {
            let batch = Array(notificationIDs.dropFirst(start).prefix(500))
            let result = try await client.generated(token: token) {
                try await $0.readNotifications(
                    path: .init(guildId: guild), body: .json(.init(notificationIds: batch))
                ).ok.body.json
            }
            guard result.status == .ok else { throw URLError(.badServerResponse) }
        }
    }

    func logs(taskID: String, cursor: String? = nil, tail: Bool = false) async throws -> LogPage {
        let query =
            cursor.map { URLQueryItem(name: "cursor", value: $0) }
            ?? URLQueryItem(name: "tail", value: String(tail))
        let url = base.appending(path: "tasks").appending(component: taskID).appending(path: "logs")
            .appending(queryItems: [
                query, URLQueryItem(name: "limit", value: tail ? "50" : "100"),
            ])
        return try await client.request(url, token: token)
    }

    func conversations(query: String = "", activeOnly: Bool = false) async throws -> [Conversation]
    {
        try await client.generated(token: token) {
            try await $0.listConversations(
                path: .init(guildId: guild),
                query: .init(status: activeOnly ? "active" : nil, q: query.isEmpty ? nil : query)
            ).ok.body.json
        }
    }

    enum ConversationChange: Equatable {
        case rename(String)
        case archive, reopen
        case checkIn(Date?)
    }

    func updateConversation(_ id: Int, change: ConversationChange) async throws {
        let _: Conversation = try await client.generated(token: token) { api in
            switch change {
            case .rename(let name):
                return try await api.renameConversation(
                    path: .init(guildId: guild, conversationId: id),
                    body: .json(.init(name: Conversation.normalizedName(name)))
                ).ok.body.json
            case .archive, .reopen:
                return try await api.setConversationStatus(
                    path: .init(guildId: guild, conversationId: id),
                    body: .json(.init(status: change == .archive ? .archived : .active))
                ).ok.body.json
            case .checkIn(let date):
                return try await api.setConversationCheckIn(
                    path: .init(guildId: guild, conversationId: id),
                    body: .json(.init(nextCheckAt: date?.ISO8601Format(
                        Date.ISO8601FormatStyle(includingFractionalSeconds: true))))
                ).ok.body.json
            }
        }
    }

    func conversation(_ id: Int) async throws -> Conversation {
        try await client.generated(token: token) {
            try await $0.getConversation(path: .init(guildId: guild, conversationId: id)).ok.body.json
        }
    }

    // Preserve the server's timestamp string: Date round-trips can lose cursor precision.
    func history(
        _ id: Int, since: String? = nil, before: String? = nil, beforeID: String? = nil,
        limit: Int? = nil
    ) async throws -> ConversationPage {
        let query = [
            URLQueryItem(name: "since", value: since),
            URLQueryItem(name: "before", value: before),
            URLQueryItem(name: "before_id", value: beforeID),
            URLQueryItem(name: "limit", value: limit.map(String.init)),
        ].filter { $0.value != nil }
        let url = threads.appending(path: "\(id)/messages")
        return try await client.request(
            query.isEmpty ? url : url.appending(queryItems: query), token: token)
    }

    func post(_ content: String, to id: Int?, taskID: String?, name: String = "") async throws
        -> Int
    {
        try await client.generated(token: token) { api in
            if let id {
                return try await api.postConversationMessage(
                    path: .init(guildId: guild, conversationId: id),
                    body: .json(.init(content: content, taskId: taskID))
                ).ok.body.json.conversationId
            }
            return try await api.startConversation(
                path: .init(guildId: guild),
                body: .json(.init(content: content, name: name.isEmpty ? nil : name, taskId: taskID))
            ).ok.body.json.conversationId
        }
    }
}
