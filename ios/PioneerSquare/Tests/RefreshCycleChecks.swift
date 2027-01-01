import Foundation
import Synchronization

private final class RefreshCycleServer: URLProtocol, @unchecked Sendable {
    static let requests = Mutex<[String]>([])
    static let held = Mutex<[@Sendable () -> Void]>([])
    static let hold = Mutex(false)
    static let fail = Mutex(false)
    static let unavailable = Mutex(false)
    static let inbox = Mutex("[]")
    static let conversations = Mutex("[]")

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        let path = request.url!.path
        let json: String
        switch path {
        case "/guilds/cycles": json = #"{"agents":[]}"#
        case "/guilds/cycles/tasks/inbox": json = Self.inbox.withLock { $0 }
        default: json = Self.conversations.withLock { $0 }
        }
        let reply: @Sendable () -> Void = {
            self.client?.urlProtocol(
                self,
                didReceive: HTTPURLResponse(
                    url: self.request.url!,
                    statusCode: Self.unavailable.withLock { $0 }
                        ? 403 : (Self.fail.withLock { $0 } ? 503 : 200),
                    httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"])!,
                cacheStoragePolicy: .notAllowed)
            self.client?.urlProtocol(self, didLoad: Data(json.utf8))
            self.client?.urlProtocolDidFinishLoading(self)
        }
        let holding = Self.hold.withLock { $0 }
        if holding { Self.held.withLock { $0.append(reply) } }
        Self.requests.withLock { $0.append(path) }
        if !holding { reply() }
    }

    static func finish() {
        let replies = held.withLock { replies in
            defer { replies = [] }
            return replies
        }
        for reply in replies { reply() }
    }
}

@MainActor
func checkRefreshCycles() async throws {
    let config = URLSessionConfiguration.ephemeral
    config.protocolClasses = [RefreshCycleServer.self]
    let workspace = GuildWorkspace(
        api: WorkspaceAPI(
            client: PioneerClient(
                origin: URL(string: "https://example.invalid")!,
                session: URLSession(configuration: config)),
            guild: "cycles", token: "session"),
        userID: "user", expired: { fatalError("Unexpected expiry") })
    await workspace.refresh()
    RefreshCycleServer.requests.withLock { $0 = [] }
    for type in ["pong", "terminal-output", "claude-usage", "foreman-poll-status"] {
        workspace.receive(
            try JSONDecoder().decode(
                GuildEvent.self, from: Data("{\"type\":\"\(type)\"}".utf8)))
    }
    try await Task.sleep(for: .milliseconds(1200))
    precondition(
        RefreshCycleServer.requests.withLock { $0.isEmpty },
        "An idle workspace and non-snapshot events must not poll the list endpoints")

    let revision = workspace.conversationsRevision
    for role in ["tool_use", "tool_result", "thinking", "null"] {
        let roleValue = role == "null" ? "null" : "\"\(role)\""
        workspace.receive(
            try JSONDecoder().decode(
                GuildEvent.self,
                from: Data(
                    "{\"type\":\"chat\",\"from\":\"foreman\",\"conversationId\":7,\"role\":\(roleValue),\"content\":\"Reply\"}"
                        .utf8)))
        try await Task.sleep(for: .milliseconds(650))
    }
    precondition(
        RefreshCycleServer.requests.withLock { $0.isEmpty },
        "Chat must update its thread without refetching the Inbox or conversation lists")
    precondition(
        workspace.conversationsRevision == revision && workspace.historyRevision == [7: 4],
        "Chat must invalidate only the matching history, not archive/search or other threads")

    precondition(workspace.livePreviews == [7: "Reply"])
    for json in [
        #"{"type":"chat","from":"user","conversationId":8,"content":"Question"}"#,
        #"{"type":"chat","from":"github","conversationId":7,"content":"Issue update"}"#,
        #"{"type":"chat","from":"foreman","role":"tool_result","conversationId":7,"content":"Tool output"}"#,
        #"{"type":"chat","from":"foreman","content":"Guild message"}"#,
    ] {
        workspace.receive(try JSONDecoder().decode(GuildEvent.self, from: Data(json.utf8)))
    }
    try await Task.sleep(for: .milliseconds(650))
    precondition(RefreshCycleServer.requests.withLock { $0.isEmpty })
    precondition(workspace.livePreviews == [7: "Reply"])
    precondition(workspace.historyRevision == [7: 6, 8: 1])

    RefreshCycleServer.inbox.withLock {
        $0 =
            #"[{"id":"question","description":"Task","state":"working","question":"Which branch?","inbox_kind":"needs-input"},{"id":"result","description":"Done","state":"done","notification_id":42,"inbox_kind":"notification"}]"#
    }
    RefreshCycleServer.conversations.withLock {
        $0 = #"[{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":7,"status":"active","preview":"Snapshot reply"}]"#
    }
    await workspace.refresh(includeRoster: false)
    precondition(workspace.livePreviews[7] == nil, "Snapshots must replace older live previews")
    precondition(workspace.unreadCount == 1)
    RefreshCycleServer.requests.withLock { $0 = [] }
    for json in [
        #"{"type":"chat","from":"user","userId":"other","taskId":"question"}"#,
        #"{"type":"chat","from":"user","userId":"user","conversationId":7}"#,
    ] {
        workspace.receive(try JSONDecoder().decode(GuildEvent.self, from: Data(json.utf8)))
    }
    try await Task.sleep(for: .milliseconds(650))
    precondition(RefreshCycleServer.requests.withLock { $0.isEmpty })
    RefreshCycleServer.inbox.withLock { $0 = "[]" }
    workspace.receive(
        try JSONDecoder().decode(
            GuildEvent.self,
            from: Data(#"{"type":"chat","from":"user","userId":"user","taskId":"question"}"#.utf8)))
    try await until { workspace.runs.isEmpty }
    precondition(
        RefreshCycleServer.requests.withLock { $0.count } == 2,
        "The owner's task reply must refresh the Inbox to dismiss its question")

    // An answer can arrive before the snapshot containing its question has been applied.
    RefreshCycleServer.requests.withLock { $0 = [] }
    RefreshCycleServer.inbox.withLock {
        $0 =
            #"[{"id":"question","description":"Task","state":"working","question":"Which branch?","inbox_kind":"needs-input"}]"#
    }
    RefreshCycleServer.hold.withLock { $0 = true }
    let staleQuestion = Task { await workspace.refresh(includeRoster: false) }
    try await until { RefreshCycleServer.requests.withLock { $0.count == 2 } }
    RefreshCycleServer.inbox.withLock { $0 = "[]" }
    workspace.receive(
        try JSONDecoder().decode(
            GuildEvent.self,
            from: Data(#"{"type":"chat","from":"user","userId":"user","taskId":"question"}"#.utf8)))
    RefreshCycleServer.finish()
    try await until { RefreshCycleServer.requests.withLock { $0.count == 4 } }
    RefreshCycleServer.hold.withLock { $0 = false }
    RefreshCycleServer.finish()
    await staleQuestion.value
    try await until { workspace.runs.isEmpty }

    for type in ["conversation-created", "conversation-updated", "needs-input", "task-update"] {
        RefreshCycleServer.requests.withLock { $0 = [] }
        let before = workspace.conversationsRevision
        RefreshCycleServer.inbox.withLock {
            $0 =
                #"[{"id":"result","description":"Done","state":"done","notification_id":42,"inbox_kind":"notification"}]"#
        }
        workspace.receive(
            try JSONDecoder().decode(
                GuildEvent.self, from: Data("{\"type\":\"\(type)\"}".utf8)))
        try await until { RefreshCycleServer.requests.withLock { $0.count == 2 } }
        try await until { workspace.unreadCount == 1 }
        if type.hasPrefix("conversation-") {
            precondition(
                workspace.conversationsRevision > before,
                "Lifecycle events must still invalidate archive/search membership and metadata")
        }
        try await Task.sleep(for: .milliseconds(100))
    }

    RefreshCycleServer.requests.withLock { $0 = [] }
    RefreshCycleServer.hold.withLock { $0 = true }
    let update = try JSONDecoder().decode(
        GuildEvent.self, from: Data(#"{"type":"task-update","taskId":"t1"}"#.utf8))
    let reply = String(repeating: "é", count: 201)
    let repeatedReply = try JSONDecoder().decode(
        GuildEvent.self,
        from: Data(
            "{\"type\":\"chat\",\"from\":\"foreman\",\"conversationId\":7,\"content\":\"\(reply)\"}"
                .utf8))
    workspace.receive(repeatedReply)
    workspace.receive(update)
    try await until { RefreshCycleServer.requests.withLock { $0.count == 2 } }
    workspace.receive(repeatedReply)
    for _ in 0..<20 { workspace.receive(update) }
    try await Task.sleep(for: .milliseconds(650))
    precondition(
        RefreshCycleServer.requests.withLock { $0.count } == 2,
        "Events during a slow snapshot must not start overlapping API requests")
    RefreshCycleServer.finish()
    // Changes during the first snapshot need one trailing fetch, not a lost update.
    try await until { RefreshCycleServer.requests.withLock { $0.count == 4 } }
    precondition(
        workspace.livePreviews[7] == String(reply.prefix(200)),
        "A slow snapshot must preserve newer replies even when their preview text repeats")
    RefreshCycleServer.hold.withLock { $0 = false }
    RefreshCycleServer.finish()
    try await Task.sleep(for: .milliseconds(650))
    precondition(
        RefreshCycleServer.requests.withLock { $0.count } == 4,
        "Accepting a snapshot must not schedule another refresh")
    await workspace.refresh()
    precondition(
        RefreshCycleServer.requests.withLock { $0.count } == 7,
        "An explicit refresh must still fetch the snapshot and roster")

    // Sustained guild activity must not keep a successful caller waiting for the drain to end.
    RefreshCycleServer.requests.withLock { $0 = [] }
    RefreshCycleServer.hold.withLock { $0 = true }
    var originalCompleted = false
    var queuedStarted = false
    var queuedCompleted = false
    let original = Task {
        await workspace.refresh(includeRoster: false)
        originalCompleted = true
    }
    try await until { RefreshCycleServer.requests.withLock { $0.count == 2 } }
    let queued = Task {
        queuedStarted = true
        await workspace.refresh()
        queuedCompleted = true
    }
    try await until { queuedStarted }
    workspace.receive(update)
    RefreshCycleServer.finish()
    try await until { RefreshCycleServer.requests.withLock { $0.count == 5 } }
    try await until { originalCompleted }
    precondition(!queuedCompleted, "A queued caller must wait for its own fresh roster snapshot")
    workspace.receive(update)
    RefreshCycleServer.finish()
    try await until { RefreshCycleServer.requests.withLock { $0.count == 8 } }
    try await until { queuedCompleted }
    precondition(
        RefreshCycleServer.requests.withLock { $0.filter { $0 == "/guilds/cycles" }.count } == 2,
        "Queued roster requirements must finish while later event snapshots remain pending")
    workspace.receive(update)
    RefreshCycleServer.finish()
    try await until { RefreshCycleServer.requests.withLock { $0.count == 11 } }
    RefreshCycleServer.hold.withLock { $0 = false }
    RefreshCycleServer.finish()
    await original.value
    await queued.value
    try await Task.sleep(for: .milliseconds(650))
    precondition(
        RefreshCycleServer.requests.withLock { $0.count } == 11,
        "Independent trailing refreshes must stop when invalidations stop")

    // A manual refresh during an event snapshot must wait for a fresh snapshot, with a roster.
    RefreshCycleServer.requests.withLock { $0 = [] }
    RefreshCycleServer.hold.withLock { $0 = true }
    let first = Task { await workspace.refresh(includeRoster: false) }
    try await until { RefreshCycleServer.requests.withLock { $0.count == 2 } }
    let manual = Task { await workspace.refresh() }
    // Let the manual caller queue its roster requirement before releasing the first snapshot.
    await Task.yield()
    workspace.receive(update)
    try await Task.sleep(for: .milliseconds(650))
    precondition(RefreshCycleServer.requests.withLock { $0.count } == 2)
    // Disappearing UI must not cancel another caller's queued refresh or live invalidations.
    first.cancel()
    RefreshCycleServer.finish()
    try await until { RefreshCycleServer.requests.withLock { $0.count == 5 } }
    precondition(
        RefreshCycleServer.requests.withLock { $0.filter { $0 == "/guilds/cycles" }.count } == 1,
        "A queued manual refresh must retain its roster requirement")
    RefreshCycleServer.hold.withLock { $0 = false }
    RefreshCycleServer.finish()
    await first.value
    await manual.value

    RefreshCycleServer.requests.withLock { $0 = [] }
    RefreshCycleServer.hold.withLock { $0 = true }
    var activeStopped = false
    var queuedStopped = false
    var stoppingQueued = false
    let active = Task {
        await workspace.refresh(includeRoster: false)
        activeStopped = true
    }
    try await until { RefreshCycleServer.requests.withLock { $0.count == 2 } }
    let waiting = Task {
        stoppingQueued = true
        await workspace.refresh()
        queuedStopped = true
    }
    try await until { stoppingQueued }
    workspace.stop()
    try await until { activeStopped && queuedStopped }
    await active.value
    await waiting.value
    RefreshCycleServer.hold.withLock { $0 = false }
    RefreshCycleServer.finish()
    await workspace.refresh()

    #if compiler(>=6.4)
        if #available(macOS 26.0, *) {
            RefreshCycleServer.requests.withLock { $0 = [] }
            RefreshCycleServer.hold.withLock { $0 = true }
            // Start callers synchronously so stop() runs before the old snapshot task enters.
            let stopped = Task.immediate { await workspace.refresh(includeRoster: false) }
            precondition(RefreshCycleServer.requests.withLock { $0.isEmpty })
            workspace.stop()
            var restartedCompleted = false
            let restarted = Task.immediate {
                await workspace.refresh(includeRoster: false)
                restartedCompleted = true
            }
            try await until { RefreshCycleServer.requests.withLock { $0.count >= 2 } }
            try await Task.sleep(for: .milliseconds(100))
            precondition(
                !restartedCompleted,
                "A stopped task must not complete the new generation's callers")
            RefreshCycleServer.hold.withLock { $0 = false }
            RefreshCycleServer.finish()
            await stopped.value
            await restarted.value
        }
    #endif

    RefreshCycleServer.requests.withLock { $0 = [] }
    RefreshCycleServer.fail.withLock { $0 = true }
    await workspace.refresh(includeRoster: false)
    precondition(workspace.error != nil)
    // A failed child can cancel its sibling before the second request starts.
    let failedRequests = RefreshCycleServer.requests.withLock { $0.count }
    precondition((1...2).contains(failedRequests))
    try await Task.sleep(for: .milliseconds(650))
    precondition(
        RefreshCycleServer.requests.withLock { $0.count } == failedRequests,
        "A failed HTTP snapshot must not retry itself indefinitely")
    RefreshCycleServer.fail.withLock { $0 = false }
    await workspace.refresh(includeRoster: false)
    precondition(
        workspace.error == nil
            && RefreshCycleServer.requests.withLock { $0.count } == failedRequests + 2,
        "An explicit retry after failure must still work")
    let thread = ThreadModel(workspace: workspace, conversationID: 7, task: nil)
    let other = ThreadModel(workspace: workspace, conversationID: 8, task: nil)
    let otherRevision = other.loadRevision
    let beforeSnapshot = thread.loadRevision
    RefreshCycleServer.conversations.withLock {
        $0 = #"[{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":7,"name":"Renamed","status":"active","preview":"Snapshot reply"}]"#
    }
    await workspace.refresh(includeRoster: false)
    precondition(
        thread.loadRevision != beforeSnapshot && other.loadRevision == otherRevision,
        "Changed snapshot metadata must reload only its matching open thread")
    let beforeRemoval = thread.loadRevision
    RefreshCycleServer.conversations.withLock { $0 = "[]" }
    await workspace.refresh(includeRoster: false)
    precondition(
        thread.loadRevision != beforeRemoval && other.loadRevision == otherRevision,
        "A thread removed from the active snapshot must reload its status without an event")
    let threadRevision = thread.loadRevision
    workspace.receive(
        try JSONDecoder().decode(
            GuildEvent.self,
            from: Data(#"{"type":"conversation-updated","conversationId":8}"#.utf8)))
    precondition(
        thread.loadRevision == threadRevision,
        "Another conversation's metadata must not restart the open thread's history load")
    workspace.receive(
        try JSONDecoder().decode(
            GuildEvent.self,
            from: Data(#"{"type":"conversation-updated","conversationId":7}"#.utf8)))
    precondition(
        thread.loadRevision != threadRevision,
        "The open conversation's metadata must still reload its details")
    let scopedRevision = thread.loadRevision
    workspace.receive(
        try JSONDecoder().decode(
            GuildEvent.self, from: Data(#"{"type":"conversation-updated"}"#.utf8)))
    precondition(
        thread.loadRevision != scopedRevision,
        "Unscoped lifecycle events must retain compatibility by reloading open threads")
    workspace.stop()

    precondition(workspace.syncRevision == 0, "This workspace has only loaded over HTTP")
    let beforeRevocation = thread.loadRevision
    RefreshCycleServer.unavailable.withLock { $0 = true }
    await workspace.refresh(includeRoster: false)
    precondition(
        thread.loadRevision != beforeRevocation && workspace.conversations.isEmpty,
        "Guild revocation must invalidate cached threads even before a socket has synchronized")
    RefreshCycleServer.unavailable.withLock { $0 = false }
    workspace.stop()
}
