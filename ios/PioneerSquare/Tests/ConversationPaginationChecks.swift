import Foundation
import Synchronization

private final class ConversationPaginationServer: URLProtocol, @unchecked Sendable {
    struct Page: Sendable {
        let query: [String: String]
        var messages: [[String: String]] = []
        var hasPrevious = false
        var status = 200
        var held = false
    }
    static let pages = Mutex<[Page]>([])
    static let heldResponse = Mutex<(@Sendable () -> Void)?>(nil)

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        precondition(request.httpMethod == "GET")
        precondition(request.value(forHTTPHeaderField: "Authorization") == "Bearer fixture")
        let url = request.url!
        let data: Data
        let status: Int
        var held = false
        if url.path == "/api/guilds/pagination/conversations/1" {
            data = Data(#"{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":1,"status":"active"}"#.utf8)
            status = 200
        } else {
            precondition(url.path == "/api/guilds/pagination/conversations/1/messages")
            let page = Self.pages.withLock { pages in
                precondition(!pages.isEmpty, "Unexpected history request")
                return pages.removeFirst()
            }
            let items = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? []
            let query = Dictionary(uniqueKeysWithValues: items.map { ($0.name, $0.value!) })
            precondition(
                query == page.query, "Unexpected history cursor: \(query), wanted \(page.query)")
            status = page.status
            held = page.held
            data = try! JSONSerialization.data(withJSONObject: [
                "messages": page.messages, "has_previous": page.hasPrevious,
            ])
        }
        if held {
            Self.heldResponse.withLock { $0 = { self.respond(data, status: status) } }
        } else {
            respond(data, status: status)
        }
    }

    private func respond(_ data: Data, status: Int) {
        client?.urlProtocol(
            self,
            didReceive: HTTPURLResponse(
                url: request.url!, statusCode: status, httpVersion: nil,
                headerFields: ["Content-Type": "application/json"])!,
            cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }
}

@MainActor
func checkConversationPagination() async throws {
    let config = URLSessionConfiguration.ephemeral
    config.protocolClasses = [ConversationPaginationServer.self]
    let session = URLSession(configuration: config)
    defer { session.invalidateAndCancel() }
    let workspace = GuildWorkspace(
        api: WorkspaceAPI(
            client: PioneerClient(
                origin: URL(string: "https://example.invalid")!, session: session),
            guild: "pagination", token: "fixture"),
        userID: "fixture", expired: { fatalError("Unexpected expiry") })
    let stamp = "2026-01-01T00:00:00.123456Z"
    let newer = "2026-01-01T00:00:01.123456+00:00"
    func id(_ value: Int) -> String { String(format: "%026d", value) }
    func message(_ value: Int, at: String? = nil, log: Bool = false) -> [String: String] {
        [
            "id": (log ? "log:" : "") + id(value), "created_at": at ?? stamp,
            "content": "Line \(value)", "source": log ? "worker" : "user",
        ]
    }
    func queue(_ pages: [ConversationPaginationServer.Page]) {
        precondition(ConversationPaginationServer.pages.withLock { $0.isEmpty })
        ConversationPaginationServer.pages.withLock { $0 = pages }
    }
    // #1900: inactive conversations must load immediately, not only after Show more.
    let inactive = ThreadModel(workspace: workspace, conversationID: 1, task: nil)
    let oldStamp = "2000-01-01T00:00:00.123456Z"
    queue([
        .init(query: [:], messages: (1...2).map { message($0, at: oldStamp) }),
    ])
    await inactive.load()
    precondition(
        inactive.messages.map(\.id) == (1...2).map(id)
            && inactive.rows.map(\.id) == (1...2).map(id)
            && !inactive.hasEarlier && inactive.loadError == nil,
        "Initial load must show messages older than an hour without Show more")
    precondition(ConversationPaginationServer.pages.withLock { $0.isEmpty })

    let fullPage = ThreadModel(workspace: workspace, conversationID: 1, task: nil)
    queue([
        .init(
            query: [:], messages: (1...50).map { message($0, at: oldStamp) },
            hasPrevious: true),
    ])
    await fullPage.load()
    precondition(
        fullPage.messages.count == 50 && fullPage.rows.count == 50
            && fullPage.hasEarlier && fullPage.loadError == nil,
        "Initial load must display the default history page without draining older pages")
    precondition(ConversationPaginationServer.pages.withLock { $0.isEmpty })

    let thread = ThreadModel(workspace: workspace, conversationID: 1, task: nil)
    queue([
        .init(
            query: [:],
            messages: [message(200, log: true), message(250, log: true)]
                + (151...200).map { message($0) }, hasPrevious: true),
        .init(
            query: ["before": stamp, "before_id": id(151), "limit": "100"], status: 503),
        .init(
            query: ["before": stamp, "before_id": id(151), "limit": "100"],
            messages: [message(200, log: true)] + (51...150).map { message($0) },
            hasPrevious: true),
        .init(
            query: ["before": stamp, "before_id": id(51), "limit": "100"],
            messages: [
                message(1, at: "2026-01-01T00:59:59.999999+01:00", log: true),
                message(1, at: "2026-01-01T01:00:00.123456+01:00"),
            ] + (2...50).map { message($0) }),
    ])
    await thread.load()
    precondition(thread.messages.count == 52 && thread.hasEarlier && thread.loadError == nil)
    await thread.load(earlier: true)
    precondition(
        thread.messages.count == 52 && thread.hasEarlier && thread.loadError != nil
            && !thread.loadingEarlier)
    await thread.load(earlier: true)
    precondition(thread.messages.count == 152 && thread.hasEarlier && thread.loadError == nil)
    await thread.load(earlier: true)
    precondition(thread.messages.count == 203 && !thread.hasEarlier && !thread.loadingEarlier)
    precondition(
        thread.messages.map(\.id)
            == ["log:" + id(1), "log:" + id(200), "log:" + id(250)] + (1...200).map(id),
        "Merge must deduplicate log overlaps and sort by instant, log/message, native id")
    await thread.load(earlier: true)  // No request after the final partial page.

    queue([
        .init(
            query: ["since": stamp], messages: (351...400).map { message($0, at: newer) },
            hasPrevious: true),
        .init(
            query: ["since": stamp, "before": newer, "before_id": id(351), "limit": "100"],
            messages: (251...350).map { message($0, at: newer) }, hasPrevious: true),
        .init(
            query: ["since": stamp, "before": newer, "before_id": id(251), "limit": "100"],
            messages: [message(300, at: "2026-01-01T00:00:00.999999Z", log: true)]
                + (201...250).map { message($0, at: newer) }),
    ])
    await thread.load()
    precondition(thread.loadError == nil && thread.messages.count == 404 && !thread.hasEarlier)
    precondition(thread.messages.filter { !$0.isLog }.map(\.id) == (1...400).map(id))

    // Failed catch-up must not expose a gap or advance the resume cursor.
    queue([
        .init(
            query: ["since": newer], messages: [message(402, at: "2026-01-01T00:00:03Z")],
            hasPrevious: true),
        .init(
            query: [
                "since": newer, "before": "2026-01-01T00:00:03Z", "before_id": id(402),
                "limit": "100",
            ],
            status: 503),
        .init(
            query: ["since": newer],
            messages: [
                message(401, at: "2026-01-01T00:00:02Z"),
                message(402, at: "2026-01-01T00:00:03Z"),
            ]),
        .init(query: ["since": "2026-01-01T00:00:03Z"]),
    ])
    await thread.load()
    precondition(thread.loadError != nil && thread.messages.count == 404)
    await thread.load()
    precondition(thread.loadError == nil && thread.messages.count == 406 && !thread.hasEarlier)
    await thread.load()
    precondition(thread.messages.count == 406 && !thread.hasEarlier)

    // Empty and log-only conversations have no chat cursor to page backwards from.
    let empty = ThreadModel(workspace: workspace, conversationID: 1, task: nil)
    queue([
        .init(query: [:]),
        .init(query: [:], messages: [message(1, log: true)]),
        .init(query: ["since": stamp]),
    ])
    await empty.load()
    precondition(empty.messages.isEmpty && !empty.hasEarlier)
    await empty.load(earlier: true)
    await empty.load()
    precondition(empty.messages.count == 1 && !empty.hasEarlier)
    await empty.load()
    precondition(empty.messages.count == 1 && !empty.hasEarlier)
    precondition(ConversationPaginationServer.pages.withLock { $0.isEmpty })

    // A queued refresh must use the initial page's since, not merge disjoint latest pages.
    let overlapping = ThreadModel(workspace: workspace, conversationID: 1, task: nil)
    queue([
        .init(
            query: [:], messages: (1...50).map { message($0) }, hasPrevious: true,
            held: true),
        .init(
            query: ["since": stamp], messages: (152...201).map { message($0, at: newer) },
            hasPrevious: true),
        .init(
            query: ["since": stamp, "before": newer, "before_id": id(152), "limit": "100"],
            messages: (52...151).map { message($0, at: newer) }, hasPrevious: true),
        .init(
            query: ["since": stamp, "before": newer, "before_id": id(52), "limit": "100"],
            messages: [message(51, at: newer)]),
        .init(
            query: ["before": stamp, "before_id": id(1), "limit": "100"],
            messages: [message(0, at: "2025-12-31T23:59:59Z")]),
    ])
    let initial = Task { await overlapping.load() }
    try await until { ConversationPaginationServer.heldResponse.withLock { $0 != nil } }
    var refreshQueued = false
    let refresh = Task {
        refreshQueued = true
        await overlapping.load()
    }
    try await until { refreshQueued }
    let earlier = Task { await overlapping.load(earlier: true) }
    try await until { overlapping.loadingEarlier }
    precondition(overlapping.messages.isEmpty)
    precondition(ConversationPaginationServer.pages.withLock { $0.count } == 4)
    let release = ConversationPaginationServer.heldResponse.withLock { response in
        defer { response = nil }
        return response!
    }
    release()
    await initial.value
    await refresh.value
    await earlier.value
    precondition(overlapping.loadError == nil && !overlapping.hasEarlier)
    precondition(overlapping.messages.map(\.id) == (0...201).map(id))
    precondition(ConversationPaginationServer.pages.withLock { $0.isEmpty })

    // SwiftUI restarts its task for each chat event, including while history is slow.
    let burst = ThreadModel(workspace: workspace, conversationID: 1, task: nil)
    queue([
        .init(query: [:], messages: [message(1)], held: true),
        .init(query: ["since": stamp], messages: [message(2, at: newer)], held: true),
        .init(query: ["since": newer], messages: [message(3, at: newer)]),
    ])
    let opening = Task { await burst.load() }
    try await until { ConversationPaginationServer.heldResponse.withLock { $0 != nil } }
    var entered = 0
    let updates = (0..<20).map { _ in
        Task {
            entered += 1
            await burst.load()
        }
    }
    try await until { entered == 20 }
    opening.cancel()
    let finishBurst = ConversationPaginationServer.heldResponse.withLock { response in
        defer { response = nil }
        return response!
    }
    finishBurst()
    try await until { ConversationPaginationServer.heldResponse.withLock { $0 != nil } }
    var trailingEntered = false
    let trailing = Task {
        trailingEntered = true
        await burst.load()
    }
    try await until { trailingEntered }
    let finishCatchUp = ConversationPaginationServer.heldResponse.withLock { response in
        defer { response = nil }
        return response!
    }
    finishCatchUp()
    await opening.value
    for update in updates { await update.value }
    await trailing.value
    precondition(
        burst.messages.map(\.id) == [id(1), id(2), id(3)] && burst.loadError == nil,
        "Live invalidations must preserve the in-flight history and coalesce into one catch-up")
    precondition(ConversationPaginationServer.pages.withLock { $0.isEmpty })
}
