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
func checkReconnect(_ client: PioneerClient, afterSleep: () -> Void) async throws {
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
    workspace.setConnectivity(.online(.wifi))
    workspace.setConnectivity(.online(.wifi))
    try await until { workspace.syncRevision == 1 }
    let thread = ThreadModel(workspace: workspace, conversationID: 7, task: workspace.runs[0])
    await thread.load()
    thread.draft = "Do not send"
    precondition(channels.count == 1 && thread.messages.count == 1)
    let output =
        #"{"type":"terminal-output","taskId":"t1","timestamp":"2026-12-22T10:30:00+00:00","line":"Test"}"#
    channels[0].events.continuation.yield(.string(output))
    channels[0].events.continuation.yield(.string(output))
    channels[0].events.continuation.yield(.string(#"{"type":"chat","conversationId":7}"#))
    try await until { workspace.historyRevision[7] == 1 }
    let saved = LogPage(
        logs: [.init(line: "Test", timestamp: "2026-12-22T10:30:00Z")], nextCursor: nil)
    let live = workspace.liveOutput["t1"] ?? []
    precondition(live.count == 1 && saved.unsaved(live).isEmpty)

    workspace.setConnectivity(.background)
    precondition(channels[0].closed.withLock { $0 })
    afterSleep()
    workspace.setConnectivity(.online(.wifi))
    try await until { workspace.syncRevision == 2 }
    precondition(workspace.runs.first?.state == "done" && workspace.runs.first?.question == nil)
    precondition(workspace.liveOutput.isEmpty && workspace.runs.first?.latestOutput == "Passed")
    await thread.load()
    await thread.load()
    precondition(
        thread.id == 7 && thread.messages.map(\.id) == [8, 9] && thread.draft == "Do not send")

    workspace.setConnectivity(.online(.cellular))
    try await until { workspace.syncRevision == 3 }
    channels[2].events.continuation.finish(throwing: URLError(.networkConnectionLost))
    try await until { workspace.syncRevision == 4 }
    workspace.setConnectivity(.offline)
    precondition(workspace.error != nil && channels[3].closed.withLock { $0 })
    workspace.setConnectivity(.online(.wifi))
    try await until { workspace.syncRevision == 5 }
    workspace.retry()
    try await until { workspace.syncRevision == 6 }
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
