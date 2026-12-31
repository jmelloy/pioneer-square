import AppKit
import SwiftUI
import Synchronization

private final class ConversationCheckInServer: URLProtocol, @unchecked Sendable {
    struct State {
        var next: String?
        var owner: String? = "owner"
        var status = "active"
        var name = "Check-in thread"
        var reads: [String?] = []
        var lastHistoryRead = 0
        var cancelNextRead = false
        var patches: [String?] = []
        var patchStatus = 200
    }
    static let state = Mutex(State())

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        precondition(request.value(forHTTPHeaderField: "Authorization") == "Bearer fixture")
        let path = request.url!.path
        var status = 200
        let object: Any
        switch (request.httpMethod, path) {
        case ("PATCH", "/api/guilds/check-in/conversations/1/check-in"):
            let body = request.testBody(as: [String: String?].self)
            precondition(Set(body.keys) == ["next_check_at"], "Cancellation must encode explicit null")
            object = Self.state.withLock { state -> [String: Any] in
                state.patches.append(body["next_check_at"]!)
                status = state.patchStatus
                if status == 200 { state.next = body["next_check_at"]! }
                return Self.conversation(state)
            }
        case ("GET", "/api/guilds/check-in/conversations/1"):
            object = Self.state.withLock { state -> [String: Any] in
                state.reads.append(state.next)
                return Self.conversation(state)
            }
            let cancelled = Self.state.withLock { state in
                let cancelled = state.cancelNextRead
                state.cancelNextRead = false
                return cancelled
            }
            if cancelled {
                client?.urlProtocol(self, didFailWithError: URLError(.cancelled))
                return
            }
        case ("GET", "/api/guilds/check-in/conversations"):
            object = Self.state.withLock { state in
                state.status == "active" ? [Self.conversation(state)] : []
            }
        case ("GET", "/api/guilds/check-in/conversations/1/messages"):
            Self.state.withLock { $0.lastHistoryRead = $0.reads.count }
            object = ["messages": [], "has_previous": false] as [String: Any]
        case ("GET", "/guilds/check-in"):
            object = ["agents": []]
        case ("GET", "/guilds/check-in/tasks/inbox"):
            object = []
        case ("GET", "/guilds/check-in/usage/summary"):
            status = 404
            object = [:] as [String: String]
        default:
            fatalError("Check-in management must not send chat: \(request.httpMethod!) \(path)")
        }
        client?.urlProtocol(
            self,
            didReceive: HTTPURLResponse(
                url: request.url!, statusCode: status, httpVersion: nil,
                headerFields: ["Content-Type": "application/json"])!,
            cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: try! JSONSerialization.data(withJSONObject: object))
        client?.urlProtocolDidFinishLoading(self)
    }

    private static func conversation(_ state: State) -> [String: Any] {
        [
            "id": 1, "guild_id": 1, "name": state.name, "status": state.status,
            "created_at": "2026-01-01T00:00:00.123456Z",
            "updated_at": "2026-01-01T00:00:00.123456Z",
            "user_id": state.owner as Any? ?? NSNull(),
            "next_check_at": state.next as Any? ?? NSNull(),
        ]
    }
}

@MainActor
func checkConversationCheckIns() async throws {
    let decoder = JSONDecoder()
    func conversation(_ json: String) throws -> Conversation {
        try decoder.decode(Conversation.self, from: Data(json.utf8))
    }
    let withoutSchedule = try conversation(#"{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":1,"status":"active"}"#)
    let unscheduled = try conversation(#"{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":1,"status":"active","next_check_at":null}"#)
    precondition(withoutSchedule.nextCheckDate == nil && unscheduled.nextCheckDate == nil)
    let instant = try Date.ISO8601FormatStyle(includingFractionalSeconds: true)
        .parse("2099-06-01T00:30:00.123456Z")
    for timestamp in [
        "2099-06-01T00:30:00.123456Z", "2099-06-01T06:15:00.123456+05:45",
        "2099-05-31T17:30:00.123456-07:00",
    ] {
        let parsed = try conversation("{\"guild_id\":1,\"created_at\":\"2026-01-01T00:00:00.123456Z\",\"updated_at\":\"2026-01-01T00:00:00.123456Z\",\"id\":1,\"status\":\"active\",\"next_check_at\":\"\(timestamp)\"}")
        precondition(parsed.nextCheckDate == instant, "Offsets must identify the same instant")
        var local = Calendar(identifier: .gregorian)
        local.timeZone = TimeZone(identifier: "America/Los_Angeles")!
        let parts = local.dateComponents([.month, .day, .hour, .minute], from: parsed.nextCheckDate!)
        precondition(parts.month == 5 && parts.day == 31 && parts.hour == 17 && parts.minute == 30)
    }
    let wholeSeconds = try conversation(#"{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":1,"status":"active","next_check_at":"2099-06-01T06:15:00+05:45"}"#)
    precondition(abs(wholeSeconds.nextCheckDate!.timeIntervalSince(instant) + 0.123456) < 0.00001)

    let configuration = URLSessionConfiguration.ephemeral
    configuration.protocolClasses = [ConversationCheckInServer.self]
    let session = URLSession(configuration: configuration)
    defer { session.invalidateAndCancel() }
    let api = WorkspaceAPI(
        client: PioneerClient(origin: URL(string: "https://example.invalid")!, session: session),
        guild: "check-in", token: "fixture")
    let workspace = GuildWorkspace(api: api, userID: "owner") { fatalError("Unexpected expiry") }
    defer { workspace.stop() }
    await workspace.refresh()
    let thread = ThreadModel(workspace: workspace, conversationID: 1, task: nil)
    await thread.load()
    thread.draft = "Keep my draft"
    let active = thread.conversation!
    let revision = workspace.conversationsRevision
    try await workspace.change(active, to: .checkIn(instant))
    precondition(workspace.conversationsRevision > revision)
    precondition(abs(workspace.conversations[0].nextCheckDate!.timeIntervalSince(instant)) < 0.001)
    await thread.load()
    precondition(abs(thread.conversation!.nextCheckDate!.timeIntervalSince(instant)) < 0.001)

    let replacement = instant.addingTimeInterval(90 * 24 * 3600)
    try await workspace.change(thread.conversation!, to: .checkIn(replacement))
    await thread.load()
    precondition(abs(thread.conversation!.nextCheckDate!.timeIntervalSince(replacement)) < 0.001)
    try await workspace.change(thread.conversation!, to: .checkIn(nil))
    await thread.load()
    precondition(thread.conversation?.nextCheckAt == nil && thread.messages.isEmpty)
    precondition(thread.draft == "Keep my draft", "Scheduling must not send or clear the draft")
    let patches = ConversationCheckInServer.state.withLock { $0.patches }
    precondition(patches.count == 3 && patches[0]!.hasSuffix("Z") && patches[2] == nil)

    // Shared threads are editable; another owner's and inactive threads are not.
    let shared = try conversation(#"{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":1,"user_id":null,"status":"active"}"#)
    try await workspace.change(shared, to: .checkIn(instant))
    let denied = [
        try conversation(#"{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":1,"user_id":"other","status":"active"}"#),
        try conversation(#"{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":1,"user_id":"owner","status":"archived"}"#),
        try conversation(#"{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":1,"user_id":null,"status":"closed"}"#),
    ]
    let patchCount = ConversationCheckInServer.state.withLock { $0.patches.count }
    for thread in denied {
        do {
            try await workspace.change(thread, to: .checkIn(nil))
            fatalError("Expected check-in permission failure")
        } catch is PioneerClient.Unavailable {}
    }
    precondition(ConversationCheckInServer.state.withLock { $0.patches.count } == patchCount)
    ConversationCheckInServer.state.withLock { $0.patchStatus = 403 }
    do {
        try await workspace.change(active, to: .checkIn(nil))
        fatalError("Expected server-side access failure")
    } catch is PioneerClient.Unavailable {}
    precondition(workspace.conversations[0].nextCheckDate != nil, "Failed writes must retain state")
    ConversationCheckInServer.state.withLock { $0.patchStatus = 200 }

    ConversationCheckInServer.state.withLock {
        $0.name = "Updated title"
        $0.status = "archived"
        $0.next = nil
    }
    await thread.load()
    precondition(thread.conversation?.name == "Updated title")
    precondition(thread.conversation?.status == "archived" && thread.conversation?.nextCheckAt == nil)
    precondition(thread.draft == "Keep my draft")
    ConversationCheckInServer.state.withLock { $0.status = "active" }
    await workspace.refresh()

    let historyBeforeCancellation = ConversationCheckInServer.state.withLock { state in
        state.cancelNextRead = true
        return state.lastHistoryRead
    }
    await thread.load()
    precondition(thread.loadError != nil)
    precondition(ConversationCheckInServer.state.withLock {
        $0.lastHistoryRead == historyBeforeCancellation
    }, "Cancelled metadata reads must not require a history request")
    await thread.load()
    precondition(thread.loadError == nil)

    // Exercise the real SwiftUI task identity, including broadcasts without a conversation ID.
    _ = NSApplication.shared
    let host = NSHostingController(
        rootView: NavigationStack {
            ThreadView(workspace: workspace, conversationID: 1, task: nil)
        })
    let window = NSWindow(contentViewController: host)
    window.setContentSize(NSSize(width: 700, height: 700))
    let initialReads = ConversationCheckInServer.state.withLock { $0.reads.count }
    window.makeKeyAndOrderFront(nil)
    defer { window.close() }
    try await until { ConversationCheckInServer.state.withLock { $0.reads.count > initialReads } }
    for timestamp: String? in ["2099-06-01T06:15:00+05:45", "2099-06-02T01:00:00Z", nil] {
        let before = ConversationCheckInServer.state.withLock { state in
            state.next = timestamp
            return state.reads.count
        }
        workspace.receive(try JSONDecoder().decode(
            GuildEvent.self, from: Data(#"{"type":"conversation-updated"}"#.utf8)))
        try await until {
            ConversationCheckInServer.state.withLock {
                $0.reads.count > before && $0.reads.last! == timestamp
            }
        }
    }
    let beforeRefresh = ConversationCheckInServer.state.withLock { state in
        state.next = "2099-06-03T01:00:00Z"
        return state.reads.count
    }
    await workspace.refresh()
    try await until {
        ConversationCheckInServer.state.withLock {
            $0.reads.count > beforeRefresh && $0.reads.last! == "2099-06-03T01:00:00Z"
        }
    }
    // Cancelled reads may skip history; wait for the latest read, not equal request totals.
    try await until {
        ConversationCheckInServer.state.withLock { $0.lastHistoryRead == $0.reads.count }
    }
    workspace.stop()
    window.close()
}
