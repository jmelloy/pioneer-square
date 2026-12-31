import Foundation
import Synchronization

private final class RefreshCycleServer: URLProtocol, @unchecked Sendable {
    static let requests = Mutex<[String]>([])
    static let held = Mutex<[@Sendable () -> Void]>([])
    static let hold = Mutex(false)
    static let fail = Mutex(false)

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        let path = request.url!.path
        let reply: @Sendable () -> Void = {
            let json = path == "/guilds/cycles" ? #"{"agents":[]}"# : "[]"
            self.client?.urlProtocol(
                self,
                didReceive: HTTPURLResponse(
                    url: self.request.url!, statusCode: Self.fail.withLock { $0 } ? 503 : 200,
                    httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"])!,
                cacheStoragePolicy: .notAllowed)
            self.client?.urlProtocol(self, didLoad: Data(json.utf8))
            self.client?.urlProtocolDidFinishLoading(self)
        }
        if Self.hold.withLock({ $0 }) {
            Self.held.withLock { $0.append(reply) }
        } else {
            reply()
        }
        Self.requests.withLock { $0.append(path) }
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
        workspace.receive(try JSONDecoder().decode(
            GuildEvent.self, from: Data("{\"type\":\"\(type)\"}".utf8)))
    }
    try await Task.sleep(for: .milliseconds(1200))
    precondition(
        RefreshCycleServer.requests.withLock { $0.isEmpty },
        "An idle workspace and non-snapshot events must not poll the list endpoints")

    let chat = try JSONDecoder().decode(
        GuildEvent.self, from: Data(#"{"type":"chat","conversationId":7}"#.utf8))
    for cycle in 1...3 {
        workspace.receive(chat)
        try await until { RefreshCycleServer.requests.withLock { $0.count == cycle * 2 } }
    }
    precondition(
        RefreshCycleServer.requests.withLock {
            $0.filter { $0 == "/guilds/cycles/tasks/inbox" }.count == 3
                && $0.filter { $0 == "/api/guilds/cycles/conversations" }.count == 3
        },
        "Each spaced chat invalidation fetches both lists, even without a mounted view")
    try await Task.sleep(for: .milliseconds(1200))
    precondition(
        RefreshCycleServer.requests.withLock { $0.count } == 6,
        "List requests must stop when guild invalidations stop")

    RefreshCycleServer.requests.withLock { $0 = [] }
    RefreshCycleServer.hold.withLock { $0 = true }
    let update = try JSONDecoder().decode(
        GuildEvent.self, from: Data(#"{"type":"task-update","taskId":"t1"}"#.utf8))
    workspace.receive(update)
    try await until { RefreshCycleServer.requests.withLock { $0.count == 2 } }
    for _ in 0..<20 { workspace.receive(update) }
    try await Task.sleep(for: .milliseconds(650))
    precondition(
        RefreshCycleServer.requests.withLock { $0.count } == 2,
        "Events during a slow snapshot must not start overlapping API requests")
    RefreshCycleServer.finish()
    // Changes during the first snapshot need one trailing fetch, not a lost update.
    try await until { RefreshCycleServer.requests.withLock { $0.count == 4 } }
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
    try await Task.sleep(for: .milliseconds(650))
    precondition(
        RefreshCycleServer.requests.withLock { $0.count } == 2,
        "A failed HTTP snapshot must not retry itself indefinitely")
    RefreshCycleServer.fail.withLock { $0 = false }
    await workspace.refresh(includeRoster: false)
    precondition(
        workspace.error == nil && RefreshCycleServer.requests.withLock { $0.count } == 4,
        "An explicit retry after failure must still work")
    workspace.stop()
}
