import AppKit
import SwiftUI
import Synchronization

private final class ConversationViewServer: URLProtocol, @unchecked Sendable {
    static let requests = Mutex<[String?]>([])
    static let snapshots = Mutex(0)
    static let cancellations = Mutex(0)
    static let held = Mutex<[@Sendable () -> Void]>([])
    static let failRefresh = Mutex(false)
    static let freshResults = Mutex(false)
    private let completed = Mutex(false)

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {
        if request.url?.path.hasSuffix("/conversations") == true,
            request.url?.query != "status=active", !completed.withLock({ $0 })
        {
            Self.cancellations.withLock { $0 += 1 }
        }
    }

    override func startLoading() {
        let url = request.url!
        if url.path.hasSuffix("/conversations"), url.query != "status=active" {
            Self.held.withLock { callbacks in
                callbacks.append {
                    let json =
                        Self.freshResults.withLock { $0 }
                        ? #"[{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":2,"name":"Updated match","status":"archived"},{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":3,"name":"New match","status":"active"}]"#
                        : #"[{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":2,"name":"Archived match","status":"archived"}]"#
                    self.respond(json, status: Self.failRefresh.withLock { $0 } ? 503 : 200)
                }
            }
            // Observing the request must mean finish() can already release its response.
            Self.requests.withLock { $0.append(url.query) }
        } else if url.path == "/guilds/view" {
            respond(#"{"agents":[]}"#)
        } else if url.path.hasSuffix("/conversations") {
            Self.snapshots.withLock { $0 += 1 }
            respond(#"[{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":1,"name":"Active thread","status":"active"}]"#)
        } else {
            respond("[]")
        }
    }

    static func finish() {
        let callbacks = held.withLock { callbacks in
            let result = callbacks
            callbacks = []
            return result
        }
        callbacks.forEach { $0() }
    }

    private func respond(_ json: String, status: Int = 200) {
        completed.withLock { $0 = true }
        client?.urlProtocol(
            self,
            didReceive: HTTPURLResponse(
                url: request.url!, statusCode: status, httpVersion: nil,
                headerFields: ["Content-Type": "application/json"])!,
            cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data(json.utf8))
        client?.urlProtocolDidFinishLoading(self)
    }
}

@MainActor
func checkConversationView() async throws {
    _ = NSApplication.shared
    let configuration = URLSessionConfiguration.ephemeral
    configuration.protocolClasses = [ConversationViewServer.self]
    let workspace = GuildWorkspace(
        api: WorkspaceAPI(
            client: PioneerClient(
                origin: URL(string: "https://example.invalid")!,
                session: URLSession(configuration: configuration)),
            guild: "view", token: "session"),
        userID: "user", expired: { fatalError("Unexpected expiry") })
    await workspace.refresh()
    workspace.showAllConversations = true
    let host = NSHostingController(
        rootView: NavigationStack { ConversationsView(workspace: workspace) }.id(UUID()))
    let window = NSWindow(contentViewController: host)
    window.setContentSize(NSSize(width: 700, height: 700))
    window.makeKeyAndOrderFront(nil)
    defer { window.close() }

    func lists(_ view: NSView) -> [NSOutlineView] {
        (view as? NSOutlineView).map { [$0] } ?? view.subviews.flatMap { lists($0) }
    }

    func unrelatedEvents(expectedRequests: Int) async throws {
        let revision = workspace.conversationsRevision
        for type in ["task-update", "worker-state", "agent-state"] {
            let snapshots = ConversationViewServer.snapshots.withLock { $0 }
            workspace.receive(
                try JSONDecoder().decode(
                    GuildEvent.self, from: Data("{\"type\":\"\(type)\"}".utf8)))
            try await until { ConversationViewServer.snapshots.withLock { $0 > snapshots } }
            // Allow SwiftUI to process the accepted snapshot and any task identity change.
            try await Task.sleep(for: .milliseconds(100))
            precondition(
                workspace.conversationsRevision == revision,
                "Unrelated events must not change the SwiftUI archive/search task identity")
            precondition(
                ConversationViewServer.cancellations.withLock { $0 } == 0,
                "Unrelated events must not cancel pending archive/search requests")
            precondition(
                ConversationViewServer.requests.withLock { $0.count } == expectedRequests,
                "Unrelated events must not clear or reload archive/search results")
        }
    }

    try await until { ConversationViewServer.requests.withLock { $0.count } == 1 }
    try await unrelatedEvents(expectedRequests: 1)
    ConversationViewServer.finish()
    try await until { lists(host.view).first?.numberOfRows == 1 }
    try await unrelatedEvents(expectedRequests: 1)

    func fields(_ view: NSView) -> [NSSearchField] {
        (view as? NSSearchField).map { [$0] } ?? view.subviews.flatMap { fields($0) }
    }
    let field = fields(window.contentView!.superview!).first!
    func search(_ query: String) {
        field.stringValue = query
        field.delegate?.controlTextDidChange?(
            Notification(name: NSControl.textDidChangeNotification, object: field))
        field.sendAction(field.action, to: field.target)
    }
    workspace.showAllConversations = false
    search("old & new")
    try await until { ConversationViewServer.requests.withLock { $0.count } == 2 }
    let query = ConversationViewServer.requests.withLock { $0.last! }
    let filters = URLComponents(string: "https://example.invalid?\(query ?? "")")!.queryItems!
    precondition(
        filters == [URLQueryItem(name: "q", value: "old & new")],
        "Search from Active must request archived-only matches without a status filter")
    try await unrelatedEvents(expectedRequests: 2)
    ConversationViewServer.finish()
    try await until { lists(host.view).first?.numberOfRows == 1 }
    try await unrelatedEvents(expectedRequests: 2)
    precondition(
        lists(host.view).first?.numberOfRows == 1,
        "The archived-only server result must appear in the actual list while Active is selected")
    precondition(!workspace.showAllConversations, "Search must preserve the chosen browsing filter")

    let snapshots = ConversationViewServer.snapshots.withLock { $0 }
    workspace.receive(
        try JSONDecoder().decode(
            GuildEvent.self,
            from: Data(
                #"{"type":"chat","from":"foreman","conversationId":2,"content":"Live reply"}"#.utf8)
        ))
    try await Task.sleep(for: .milliseconds(650))
    precondition(
        ConversationViewServer.requests.withLock { $0.count } == 2
            && ConversationViewServer.snapshots.withLock { $0 } == snapshots,
        "Chat must not reload archive/search results or the workspace snapshot")
    precondition(workspace.livePreviews[2] == "Live reply")

    for _ in 0..<2 {
        workspace.receive(
            try JSONDecoder().decode(
                GuildEvent.self, from: Data(#"{"type":"conversation-updated"}"#.utf8)))
        let expected = ConversationViewServer.requests.withLock { $0.count } + 1
        try await until { ConversationViewServer.requests.withLock { $0.count } == expected }
        try await Task.sleep(for: .milliseconds(100))
        precondition(
            lists(host.view).first?.numberOfRows == 1,
            "Refreshing the same search must keep loaded rows visible while the backend waits")
        ConversationViewServer.finish()
        try await until { lists(host.view).first?.numberOfRows == 1 }
        precondition(
            lists(host.view).first?.numberOfRows == 1,
            "Conversation changes must reload archived search even with an identical active snapshot"
        )
    }
    ConversationViewServer.failRefresh.withLock { $0 = true }
    workspace.receive(
        try JSONDecoder().decode(
            GuildEvent.self, from: Data(#"{"type":"conversation-updated"}"#.utf8)))
    try await until { ConversationViewServer.requests.withLock { $0.count } == 5 }
    ConversationViewServer.finish()
    try await Task.sleep(for: .milliseconds(100))
    precondition(
        lists(host.view).first?.numberOfRows == 1,
        "A transient refresh failure must retain loaded search results")

    ConversationViewServer.failRefresh.withLock { $0 = false }
    ConversationViewServer.freshResults.withLock { $0 = true }
    workspace.receive(
        try JSONDecoder().decode(
            GuildEvent.self, from: Data(#"{"type":"conversation-updated"}"#.utf8)))
    try await until { ConversationViewServer.requests.withLock { $0.count } == 6 }
    precondition(lists(host.view).first?.numberOfRows == 1)
    ConversationViewServer.finish()
    try await until { lists(host.view).first?.numberOfRows == 2 }

    search("")
    try await Task.sleep(for: .milliseconds(400))
    precondition(
        ConversationViewServer.requests.withLock { $0.count } == 6,
        "Clearing search from Active must restore the snapshot, not request archived history")
    precondition(lists(host.view).first?.numberOfRows == 1)
    precondition(workspace.visibleConversations.map(\.id) == [1])

    workspace.showAllConversations = true
    try await until { ConversationViewServer.requests.withLock { $0.count } == 7 }
    ConversationViewServer.finish()
    try await until { lists(host.view).first?.numberOfRows == 2 }
    host.rootView = NavigationStack { ConversationsView(workspace: workspace) }.id(UUID())
    try await until { ConversationViewServer.requests.withLock { $0.count } == 8 }
    try await Task.sleep(for: .milliseconds(100))
    precondition(
        lists(host.view).first?.numberOfRows == 2,
        "Returning to All must show the guild's cached rows even after the view is recreated")
    ConversationViewServer.finish()
}
