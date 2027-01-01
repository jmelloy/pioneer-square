import Foundation
import Synchronization

private final class TestChannel: GuildChannel {
    let closed = Mutex(false)
    let events = AsyncThrowingStream<URLSessionWebSocketTask.Message, Error>.makeStream()

    func resume() {}
    func send(_ message: URLSessionWebSocketTask.Message) async throws {
        guard case .string(#"{"type":"ping"}"#) = message else { fatalError("Expected ping only") }
    }
    func receive() async throws -> URLSessionWebSocketTask.Message {
        var iterator = events.stream.makeAsyncIterator()
        guard let next = try await iterator.next() else { throw CancellationError() }
        return next
    }
    func cancel(with: URLSessionWebSocketTask.CloseCode, reason: Data?) {
        closed.withLock { $0 = true }
        events.continuation.finish()
    }
}

@MainActor
func until(_ condition: () -> Bool) async throws {
    let deadline = ContinuousClock.now + .seconds(5)
    while !condition() {
        guard ContinuousClock.now < deadline else { throw URLError(.timedOut) }
        await Task.yield()
    }
}

@MainActor
func checkReconnect(
    _ client: PioneerClient, requestPaths: () -> [String], afterSleep: () -> Void,
    whileRefreshing: (GuildWorkspace) async throws -> Void
) async throws {
    try await checkWorkerDashboard()
    var channels: [TestChannel] = []
    let workspace = GuildWorkspace(
        api: WorkspaceAPI(client: client, guild: "a", token: "session"), userID: "user",
        makeChannel: {
            precondition(channels.allSatisfy { $0.closed.withLock { $0 } }, "Overlapping sockets")
            let channel = TestChannel()
            channels.append(channel)
            return channel
        }, expired: { fatalError("Unexpected session expiry") }
    )
    let listPaths = ["/guilds/a/tasks/inbox", "/api/guilds/a/conversations"]
    let beforeStart = requestPaths()
    workspace.setConnectivity(.online(.wifi))
    workspace.setConnectivity(.online(.wifi))
    try await until { workspace.syncRevision == 1 }
    for path in listPaths {
        precondition(
            requestPaths().filter { $0 == path }.count - beforeStart.filter { $0 == path }.count
                == 1,
            "Initial connection must fetch each workspace list once")
    }
    let thread = ThreadModel(workspace: workspace, conversationID: 7, task: workspace.runs[0])
    await thread.load()
    thread.draft = "Do not send"
    precondition(channels.count == 1 && thread.messages.count == 1)
    let output =
        #"{"type":"terminal-output","taskId":"t1","timestamp":"2026-12-22T10:30:00+00:00","line":"Test","level":"worker","detail":{"toolType":"assistant_message"}}"#
    channels[0].events.continuation.yield(.string(output))
    channels[0].events.continuation.yield(.string(output))
    channels[0].events.continuation.yield(.string(#"{"type":"chat","conversationId":7}"#))
    try await until { workspace.historyRevision[7] == 1 }
    let saved = LogPage(
        logs: [.init(line: "Test", timestamp: "2026-12-22T10:30:00Z")], nextCursor: nil)
    let live = workspace.liveOutput["t1"] ?? []
    precondition(live.count == 1 && saved.unsaved(live).isEmpty)
    precondition(live[0].level == "worker" && live[0].detail?.toolType == "assistant_message")
    precondition(live[0].usesMarkdown, "Assistant metadata takes precedence over log level")

    let usageRevision = workspace.usageRevision
    let beforeSleep = requestPaths()
    // Suspend with a batched invalidation pending; it must not fire behind the app.
    workspace.receive(
        try JSONDecoder().decode(
            GuildEvent.self, from: Data(#"{"type":"task-update","taskId":"t1"}"#.utf8)))
    workspace.setConnectivity(.background)
    workspace.setConnectivity(.background)
    precondition(channels[0].closed.withLock { $0 })
    try await Task.sleep(for: .milliseconds(650))
    precondition(
        requestPaths() == beforeSleep && channels.count == 1,
        "Backgrounding must cancel pending list refreshes and socket retries")
    afterSleep()
    workspace.setConnectivity(.online(.wifi))
    workspace.setConnectivity(.online(.wifi))
    try await whileRefreshing(workspace)
    for role in ["tool_use", "tool_result", "null"] {
        let roleValue = role == "null" ? "null" : "\"\(role)\""
        channels[1].events.continuation.yield(
            .string(
                "{\"type\":\"chat\",\"from\":\"foreman\",\"conversationId\":7,\"role\":\(roleValue),\"content\":\"Awake\"}"
            ))
    }
    try await until { workspace.syncRevision == 2 && workspace.historyRevision[7] == 4 }
    workspace.setConnectivity(.online(.wifi))
    try await Task.sleep(for: .milliseconds(650))
    precondition(
        channels.count == 2 && workspace.syncRevision == 2,
        "Repeated foreground/path notifications must not replace a healthy socket")
    for path in listPaths {
        precondition(
            requestPaths().filter { $0 == path }.count - beforeSleep.filter { $0 == path }.count
                == 1,
            "Wake must fetch each list once; live chat must not repeat foreground resynchronization"
        )
    }
    precondition(
        workspace.usageRevision > usageRevision, "Reconnect must refresh stored usage totals")
    precondition(workspace.runs.first?.state == "done" && workspace.runs.first?.question == nil)
    precondition(workspace.liveOutput.isEmpty && workspace.runs.first?.latestOutput == "Passed")
    await thread.load()
    await thread.load()
    precondition(
        thread.id == 7
            && thread.messages.map(\.id) == [
                "00000000000000000000000008", "00000000000000000000000009",
            ] && thread.draft == "Do not send")

    let conversationRevision = workspace.conversationsRevision
    workspace.setConnectivity(.online(.cellular))
    try await until { workspace.syncRevision == 3 }
    precondition(
        workspace.conversationsRevision > conversationRevision,
        "Reconnect must invalidate archived lists and search even with an identical active snapshot"
    )
    channels[2].events.continuation.finish(throwing: URLError(.networkConnectionLost))
    try await until { workspace.syncRevision == 4 }
    workspace.setConnectivity(.offline)
    precondition(workspace.error != nil && channels[3].closed.withLock { $0 })
    workspace.setConnectivity(.online(.wifi))
    try await until { workspace.syncRevision == 5 }
    workspace.retry()
    try await until { workspace.syncRevision == 6 && workspace.error == nil }
    precondition(channels.count == 6 && workspace.error == nil)
    workspace.stop()

    var expired = false
    let revoked = GuildWorkspace(
        api: WorkspaceAPI(client: client, guild: "expired", token: "session"), userID: "user",
        makeChannel: { fatalError("Opened socket with an expired session") },
        expired: { expired = true }
    )
    revoked.setConnectivity(.online(.wifi))
    try await until { expired }
    revoked.stop()
}

private final class RosterServer: URLProtocol, @unchecked Sendable {
    static let phase = Mutex(0)
    static let failSnapshot = Mutex(false)
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        precondition(request.value(forHTTPHeaderField: "Authorization") == "Bearer session")
        let json: String
        switch request.url!.path {
        case "/guilds/roster":
            precondition(request.url!.query == "include_messages=false")
            let phase = Self.phase.withLock { $0 }
            let slots: String
            switch phase {
            case 0:
                slots = #"""
                    {"id":"a-1","name":"Slot","worker_id":"w1","state":"working","current_task_id":"t1"},
                    {"id":"a-2","name":"Slot","worker_id":"w1","state":"busy","current_task_id":"t2"},
                    {"id":"a-2","name":"Slot","worker_id":"w1","state":"busy","current_task_id":"t2"},
                    {"id":"stale","worker_id":"w1","state":"offline","current_task_id":"t1"}
                    """#
            case 1:
                slots = #"{"id":"a-1","worker_id":"w1","state":"offline","current_task_id":"t1"}"#
            default:
                slots = #"{"id":"a-new","name":"Slot","worker_id":"w1","state":"idle"}"#
            }
            json = #"""
                {"can_start_interactive":true,"workers":[
                  {"id":"w1","name":"Mill","state":"\#(phase == 1 ? "offline" : "online")"},
                  {"id":"w2","name":"Mill","state":"online"},
                  {"id":"w3","state":"error"},
                  {"id":"w4","state":"\#(phase == 3 ? "spawn_failed" : "online")"}],
                 "agents":[\#(slots),
                  {"id":"a-idle","worker_id":"w2","state":"idle"},
                  {"id":"foreman","type":"foreman","worker_id":"w1","state":"working"}]}
                """#
        case "/guilds/other":
            json = #"{"workers":[{"id":"old","state":"offline"}],"agents":[]}"#
        case "/guilds/roster/tasks/inbox":
            json = #"""
                [{"id":"t1","worker_id":"w1","description":"First","state":"working","tool":"pi","model":"provider/model"},
                 {"id":"t2","worker_id":"w1","description":"Second","state":"working","tool":"codex"}]
                """#
        default:
            json = "[]"
        }
        client?.urlProtocol(
            self,
            didReceive: HTTPURLResponse(
                url: request.url!,
                statusCode: Self.failSnapshot.withLock { $0 }
                    && request.url!.path.hasSuffix("/tasks/inbox") ? 503 : 200,
                httpVersion: nil,
                headerFields: ["Content-Type": "application/json"])!,
            cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data(json.utf8))
        client?.urlProtocolDidFinishLoading(self)
    }
}

@MainActor
private func checkWorkerDashboard() async throws {
    RosterServer.phase.withLock { $0 = 0 }
    let config = URLSessionConfiguration.ephemeral
    config.protocolClasses = [RosterServer.self]
    let client = PioneerClient(
        origin: URL(string: "https://example.org")!, session: URLSession(configuration: config))
    var channels: [TestChannel] = []
    let workspace = GuildWorkspace(
        api: WorkspaceAPI(client: client, guild: "roster", token: "session"), userID: "user",
        makeChannel: {
            let channel = TestChannel()
            channels.append(channel)
            return channel
        }, expired: { fatalError("Unexpected expiry") })
    workspace.setConnectivity(.online(.wifi))
    try await until { workspace.syncRevision == 1 }

    let busy = workspace.roster.dashboard[0]
    precondition(busy.id == "w1" && busy.state == "Busy")
    precondition(busy.occupied == 2 && busy.agents.compactMap(\.id) == ["a-1", "a-2"])
    precondition(busy.capacity == "2/2 live slots occupied")
    precondition(Set(busy.agents.compactMap(\.currentTaskId)) == ["t1", "t2"])
    let idle = workspace.roster.dashboard[1]
    precondition(idle.id == "w2" && idle.state == "Idle" && idle.occupied == 0)
    precondition(idle.capacity == "0/1 live slots occupied" && idle.name == busy.name)
    precondition(workspace.roster.dashboard.map(\.id) == ["w1", "w2"])
    let live = try JSONDecoder().decode(
        GuildRoster.self,
        from: Data(
            #"""
            {"agents":[{"id":"1","workerId":"a","state":"idle"},
                       {"id":"2","workerId":"b","state":"working"},
                       {"id":"3","workerId":"c","state":"error"},
                       {"id":"4","workerId":"d","state":"other"}]}
            """#.utf8))
    precondition(live.dashboard.map(\.state) == ["Idle", "Busy", "Error", "Unknown"])
    precondition(workspace.runs[0].tool == "pi" && workspace.runs[0].model == "provider/model")
    precondition(workspace.runs[1].model == nil)

    RosterServer.phase.withLock { $0 = 1 }
    channels[0].events.continuation.yield(
        .string(#"{"type":"agent-state","agentId":"a-1","state":"offline"}"#))
    try await until { workspace.roster.dashboard.map(\.id) == ["w2"] }
    precondition(workspace.workers["w1"] == nil && workspace.roster.workerName("w1") == "Mill")
    precondition(workspace.runs.count == 2 && workspace.runs.allSatisfy(\.isActive))
    precondition(workspace.roster.freeSlots.map(\.id) == ["a-idle"])

    RosterServer.phase.withLock { $0 = 2 }
    channels[0].events.continuation.finish(throwing: URLError(.networkConnectionLost))
    try await until { workspace.syncRevision == 2 }
    precondition(workspace.roster.dashboard[0].agents.compactMap(\.id) == ["a-new"])
    precondition(workspace.roster.dashboard[0].occupied == 0)
    precondition(channels.count == 2 && channels[0].closed.withLock { $0 })

    RosterServer.phase.withLock { $0 = 3 }
    channels[1].events.continuation.yield(
        .string(#"{"type":"worker-state","workerId":"w4","state":"spawn_failed"}"#))
    try await until { workspace.roster.registeredWorkers?.last?.state == "spawn_failed" }
    precondition(workspace.roster.dashboard.map(\.id) == ["w1", "w2"])
    workspace.stop()
    let other = GuildWorkspace(
        api: WorkspaceAPI(client: client, guild: "other", token: "session"), userID: "user",
        expired: { fatalError("Unexpected expiry") })
    await other.refresh()
    precondition(other.roster.dashboard.isEmpty && other.runs.isEmpty)

    RosterServer.phase.withLock { $0 = 0 }
    let changedDuringConnect = GuildWorkspace(
        api: WorkspaceAPI(client: client, guild: "roster", token: "session"), userID: "user",
        makeChannel: {
            // No socket existed when these slots changed, so there will be no queued event.
            RosterServer.phase.withLock { $0 = 1 }
            return TestChannel()
        }, expired: { fatalError("Unexpected expiry") })
    changedDuringConnect.setConnectivity(.online(.wifi))
    try await until { changedDuringConnect.syncRevision == 1 }
    precondition(changedDuringConnect.roster.dashboard.map(\.id) == ["w2"])
    changedDuringConnect.setConnectivity(.background)
    RosterServer.phase.withLock { $0 = 0 }
    changedDuringConnect.setConnectivity(.online(.wifi))
    try await until { changedDuringConnect.syncRevision == 2 }
    precondition(changedDuringConnect.roster.dashboard.map(\.id) == ["w2"])
    changedDuringConnect.stop()

    // REST availability and socket availability are independent.
    RosterServer.failSnapshot.withLock { $0 = true }
    var recoveringChannels: [TestChannel] = []
    let recovering = GuildWorkspace(
        api: WorkspaceAPI(client: client, guild: "roster", token: "session"), userID: "user",
        makeChannel: {
            let channel = TestChannel()
            recoveringChannels.append(channel)
            return channel
        }, expired: { fatalError("Unexpected expiry") })
    recovering.setConnectivity(.online(.wifi))
    try await until { !recovering.loading }
    try await Task.sleep(for: .milliseconds(1200))
    precondition(
        recoveringChannels.count == 1 && !recoveringChannels[0].closed.withLock { $0 },
        "A failed REST snapshot must not close and reopen a healthy live channel")
    precondition(recovering.error == "Couldn’t refresh this guild.")
    RosterServer.failSnapshot.withLock { $0 = false }
    recoveringChannels[0].events.continuation.yield(
        .string(#"{"type":"task-update","taskId":"t1"}"#))
    try await until { recovering.syncRevision == 1 && recovering.error == nil }
    precondition(recoveringChannels.count == 1)
    recovering.stop()
}
