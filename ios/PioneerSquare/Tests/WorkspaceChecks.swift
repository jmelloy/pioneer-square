import Foundation
import Synchronization

private final class WorkspaceServer: URLProtocol, @unchecked Sendable {
    static let afterSleep = Mutex(false)
    static let holdSnapshot = Mutex(false)
    static let heldSnapshot = Mutex<(@Sendable () -> Void)?>(nil)
    static let historyUnavailable = Mutex(false)
    static let historyQueries = Mutex<[[String: String]]>([])
    static let requestPaths = Mutex<[String]>([])
    static let read = Mutex(false)
    static let bulkOffline = Mutex(true)
    static let bulkRead = Mutex<[[Int]]>([])
    static let starts = Mutex(0)
    static let actions = Mutex<[[String: String]]>([])
    static let changes = Mutex<[[String: String]]>([])
    static let conversationRequests = Mutex<[String?]>([])
    static let heldConversations = Mutex<(@Sendable () -> Void)?>(nil)
    static let heldRequest = Mutex<(@Sendable () -> Void)?>(nil)
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        let url = request.url!
        Self.requestPaths.withLock { $0.append(url.path) }
        precondition(request.value(forHTTPHeaderField: "Authorization") == "Bearer session")
        let json: String
        var status = 200
        if url.path == "/api/guilds/a/conversations/7/messages" && request.httpMethod == "GET" {
            Self.historyQueries.withLock {
                let items =
                    URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? []
                $0.append(Dictionary(uniqueKeysWithValues: items.map { ($0.name, $0.value!) }))
            }
            if Self.historyUnavailable.withLock({ $0 }) {
                respond("{}", status: 404)
                return
            }
        }
        let resumed = Self.afterSleep.withLock { $0 }
        if resumed {
            precondition(request.httpMethod == "GET", "Never replay a directive on reconnect")
        }
        switch (request.httpMethod, url.path) {
        case ("GET", "/guilds/expired"):
            status = 401
            json = "{}"
        case ("GET", "/guilds/previous"):
            Self.heldRequest.withLock { callback in
                callback = {
                    self.respond(
                        #"{"agents":[{"worker_id":"old","state":"working"}]}"#, status: 200)
                }
            }
            return
        case ("GET", "/guilds/previous/tasks/inbox"), ("GET", "/api/guilds/previous/conversations"):
            json = "[]"
        case ("GET", "/guilds/a/tasks/inbox") where resumed:
            json =
                #"[{"id":"t1","description":"Fix tests","state":"done","finished_at":"today","latest_output":"Passed"}]"#
            if Self.holdSnapshot.withLock({ $0 }) {
                Self.heldSnapshot.withLock { callback in
                    callback = { self.respond(json, status: 200) }
                }
                return
            }
        case ("GET", "/api/guilds/a/conversations/7/messages") where resumed:
            json =
                #"{"messages":[{"id":"00000000000000000000000008","created_at":"2026-01-01T00:00:00.123456Z","content":"Which branch?"},{"id":"00000000000000000000000009","created_at":"2026-01-01T00:00:01Z","content":"Done"}],"has_previous":false}"#
        case ("GET", "/guilds/legacy/tasks/inbox"):
            json = "<!doctype html><title>Pioneer Square</title>"
        case ("GET", "/guilds/legacy/tasks"):
            json = #"[{"id":"t1","description":"Fix tests","state":"working"}]"#
        case ("GET", "/guilds/a"), ("GET", "/guilds/legacy"):
            json =
                #"{"agents":[{"worker_id":"w1","worker_name":"Mill","state":"working"},{"worker_id":"w1","state":"idle"}]}"#
        case ("GET", "/guilds/a/tasks/inbox"):
            let unread =
                Self.read.withLock { $0 }
                ? "" : #", "inbox_kind":"notification","notification_id":14"#
            json = #"""
                [
                  {"id":"t1","description":"Fix tests","state":"awaiting-review","question":"Which branch?","conversation_id":7,"inbox_kind":"needs-input"},
                  {"id":"t2","description":"Build","state":"failed","finished_at":"2026-01-01T12:00:00Z","pr_url":"https://example.org","inbox_kind":"needs-review","notification_id":12},
                  {"id":"t3","description":"Review","state":"awaiting-review","inbox_at":"2026-01-02T12:00:00.123456+00:00","inbox_kind":"needs-review","pr_url":"https://github.com/a/b/pull/1"},
                  {"id":"t4","description":"Done","state":"done","can_start_conversation":true\#(unread)},
                  {"id":"t5","description":"Old failure without a finish time","state":"error"},
                  {"id":"t6","description":"Another user's PR","state":"awaiting-review","pr_url":"https://github.com/a/b/pull/2"}
                ]
                """#
        case ("GET", "/guilds/bulk"):
            json = #"{"agents":[]}"#
        case ("GET", "/api/guilds/bulk/conversations"):
            json = "[]"
        case ("GET", "/guilds/bulk/tasks/inbox"):
            // A result (23) arrives after the first batch is read.
            let done = Set(Self.bulkRead.withLock { $0.flatMap { $0 } })
            let rows =
                [
                    ("t1", "needs-input", nil), ("t2", "needs-review", nil),
                    ("t3", "needs-review", 21), ("t4", "notification", 22),
                ] + (done.isEmpty ? [] : [("t5", "notification", 23)])
            json =
                "["
                + rows.map { id, kind, notification in
                    let unread =
                        notification.flatMap {
                            done.contains($0) ? nil : #","notification_id":\#($0)"#
                        } ?? ""
                    let section =
                        notification != nil && unread.isEmpty ? "" : #","inbox_kind":"\#(kind)""#
                    return
                        #"{"id":"\#(id)","description":"Task","state":"done"\#(section)\#(unread)}"#
                }.joined(separator: ",") + "]"
        case ("POST", "/guilds/bulk/tasks/notifications/read"):
            if Self.bulkOffline.withLock({ $0 }) {
                status = 503
                json = "{}"
            } else {
                let body = request.testBody(as: [String: [Int]].self)
                Self.bulkRead.withLock { $0.append(body["notification_ids"]!) }
                json = #"{"status":"ok"}"#
            }
        case ("POST", "/guilds/a/tasks/t4/notifications/14/read"):
            Self.read.withLock { $0 = true }
            json = #"{"status":"ok"}"#
        case ("POST", "/guilds/a/tasks/t2/notifications/12/read"):
            status = 503
            json = "{}"
        case ("GET", "/guilds/a/tasks/t1/actions"):
            json =
                resumed
                ? #"{"state":"done","actions":[]}"#
                : #"{"state":"awaiting-review","actions":["cancel","followup","unsupported"]}"#
        case ("POST", "/guilds/a/tasks/t1/actions"):
            let body = request.testBody()
            precondition(body["action"] == "followup" && body["state"] == "awaiting-review")
            precondition(UUID(uuidString: body["request_id"] ?? "") != nil)
            let count = Self.actions.withLock {
                $0.append(body)
                return $0.count
            }
            if count == 1 {
                client?.urlProtocol(self, didFailWithError: URLError(.networkConnectionLost))
                return
            }
            json = #"{"taskId":"t1","status":"queued_for_foreman"}"#
        case ("GET", "/guilds/a/tasks/t1/logs") where url.query?.contains("tail=true") == true:
            precondition(url.query?.contains("limit=50") == true)
            json = #"{"logs":[{"line":"saved","timestamp":"2026-12-22T10:00:00Z"}]}"#
        case ("GET", "/guilds/a/tasks/t1/logs"):
            if url.query?.contains("cursor=") == true {
                precondition(url.query?.contains("cursor=00000000000000000000000012") == true)
                json = #"{"logs":[{"line":"next"}],"next_cursor":null}"#
            } else {
                precondition(url.query?.contains("tail=false") == true)
                precondition(url.query?.contains("limit=100") == true)
                json = #"{"logs":[{"line":"first"}],"next_cursor":"00000000000000000000000012"}"#
            }
        case ("GET", "/api/guilds/a/conversations"):
            Self.conversationRequests.withLock { $0.append(url.query) }
            let filters = URLComponents(url: url, resolvingAgainstBaseURL: false)!.queryItems ?? []
            let activeOnly = filters.contains(URLQueryItem(name: "status", value: "active"))
            if filters.contains(where: { $0.name == "q" }) {
                precondition(filters.contains(URLQueryItem(name: "q", value: "old & new")))
                json =
                    activeOnly ? "[]" : #"[{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":2000,"name":"Older result","status":"archived"}]"#
            } else if activeOnly {
                json = #"[{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":7,"name":"Testing","user_id":"user","status":"active"}]"#
            } else {
                Self.heldConversations.withLock { callback in
                    callback = {
                        self.respond(
                            #"[{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":8,"status":"archived"},{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":7,"name":"Testing","user_id":"user","status":"active"},{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":9,"status":"closed"}]"#,
                            status: 200)
                    }
                }
                return
            }
        case ("PATCH", "/api/guilds/a/conversations/7"),
            ("PATCH", "/api/guilds/a/conversations/7/status"):
            let body = request.testBody()
            precondition(url.path.hasSuffix("/status") == (body["status"] != nil))
            Self.changes.withLock { $0.append(body) }
            json = #"{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":7,"name":"New name","status":"active"}"#
        case ("GET", "/api/guilds/legacy/conversations"):
            json = #"[{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":7,"name":"Testing","user_id":"user","status":"active"}]"#
        case ("GET", "/api/guilds/a/conversations/7"):
            json = #"{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":7,"name":"Testing","user_id":"user","status":"active"}"#
        case ("GET", "/api/guilds/a/conversations/10/messages"):
            if url.query != nil {
                let items = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems
                precondition(
                    items == [
                        URLQueryItem(name: "since", value: "2026-01-01T01:00:00.123456+01:00")
                    ])
                json =
                    #"{"messages":[{"id":"log:00000000000000000000000009","created_at":"2026-01-01T00:00:01Z","content":"Newer worker output"}],"has_previous":false}"#
            } else {
                json =
                    #"{"messages":[{"id":"log:00000000000000000000000008","created_at":"today","content":"Worker output","source":"worker"},{"id":"00000000000000000000000008","created_at":"today","content":"Human reply"}],"has_previous":false}"#
            }
        case ("GET", "/api/guilds/a/conversations/7/messages"):
            json =
                #"{"messages":[{"id":"00000000000000000000000008","created_at":"2026-01-01T00:00:00.123456Z","content":"Which branch?","from_agent":"foreman"}],"has_previous":\#(url.query == nil)}"#
        case ("POST", "/api/guilds/a/conversations/7/messages"):
            json = String(decoding: try! JSONSerialization.data(withJSONObject: [
                "conversationId": 7, "id": "00000000000000000000000009",
                "content": request.testBody()["content"]!,
                "createdAt": "2026-01-01T00:00:01.123456Z",
            ]), as: UTF8.self)
        case ("POST", "/api/guilds/a/conversations"):
            let body = request.testBody()
            if body["task_id"] == nil {
                precondition(body == ["content": "Review this", "name": "First review"])
                Self.starts.withLock { $0 += 1 }
            } else {
                precondition(body["task_id"] == "t4" && body["name"] == nil)
            }
            json = String(decoding: try! JSONSerialization.data(withJSONObject: [
                "conversationId": 7, "id": "00000000000000000000000009",
                "content": body["content"]!,
                "createdAt": "2026-01-01T00:00:01.123456Z",
            ]), as: UTF8.self)
        case ("GET", "/api/guilds/a/conversations/8"):
            json = #"{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":8,"user_id":"other","status":"active"}"#
        case ("GET", "/api/guilds/a/conversations/8/messages"):
            json = #"{"messages":[],"has_previous":false}"#
        case ("GET", "/guilds/b"):
            json = #"{"agents":[]}"#
        case ("GET", "/guilds/b/tasks/inbox"), ("GET", "/api/guilds/b/conversations"):
            json = "[]"
        case ("POST", "/api/guilds/b/conversations"):
            status = 500
            json = "{}"
        default:
            status = 403
            json = "{}"
        }
        respond(json, status: status)
    }

    func respond(_ json: String, status: Int) {
        let response = HTTPURLResponse(
            url: request.url!, statusCode: status, httpVersion: nil,
            headerFields: [
                "Content-Type": json.hasPrefix("<")
                    ? "text/html; charset=utf-8" : "application/json"
            ])!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data(json.utf8))
        client?.urlProtocolDidFinishLoading(self)
    }
}

@MainActor
func checkWorkspace() async throws {
    try await checkConversationPagination()
    let config = URLSessionConfiguration.ephemeral
    config.protocolClasses = [WorkspaceServer.self]
    let client = PioneerClient(
        origin: URL(string: "https://example.invalid")!, session: URLSession(configuration: config))
    func workspace(_ guild: String) -> GuildWorkspace {
        GuildWorkspace(
            api: WorkspaceAPI(client: client, guild: guild, token: "session"), userID: "user"
        ) {
            fatalError("Unexpected session expiry")
        }
    }
    let timeline = try await workspace("a").api.history(10)
    precondition(
        timeline.messages.map(\.id) == [
            "log:00000000000000000000000008", "00000000000000000000000008",
        ],
        "Mixed-source IDs must not collide")
    let resumed = try await workspace("a").api.history(
        10, since: "2026-01-01T01:00:00.123456+01:00")
    precondition(
        resumed.messages.map(\.id) == ["log:00000000000000000000000009"],
        "Timestamp cursors must pass through unchanged")

    let bulk = workspace("bulk")
    await bulk.refresh()
    precondition(bulk.unreadResults(in: nil).map(\.id) == ["t3", "t4"])
    precondition(bulk.unreadResults(in: .question).isEmpty)
    precondition(bulk.unreadResults(in: .review).map(\.id) == ["t3"])
    precondition(bulk.unreadResults(in: .notification).map(\.id) == ["t4"])
    do {
        try await bulk.markAllRead(bulk.unreadResults(in: nil))
        fatalError("Expected bulk read failure")
    } catch {
        precondition(bulk.unreadCount == 2)
    }
    WorkspaceServer.bulkOffline.withLock { $0 = false }
    try await bulk.markAllRead(bulk.unreadResults(in: nil))
    precondition(WorkspaceServer.bulkRead.withLock { $0 } == [[21, 22]])
    precondition(bulk.unreadResults(in: nil).map(\.id) == ["t5"])
    precondition(bulk.inboxItems(.question).map(\.id) == ["t1"])
    precondition(bulk.inboxItems(.review).map(\.id) == ["t2"])
    let first = workspace("a")
    await first.refresh()
    precondition(first.supportsInbox && first.unreadCount == 2)
    precondition(first.inboxItems(.question).map(\.id) == ["t1"])
    precondition(first.inboxItems(.review).map(\.id) == ["t3", "t2"])
    precondition(first.inboxItems(.notification).map(\.id) == ["t4"])
    precondition(first.runs.filter(\.isActive).map(\.id) == ["t1", "t3", "t6"])
    precondition(first.runs[1].timestamp(inbox: false) != nil)
    precondition(first.runs[2].timestamp(inbox: true) != nil)
    try await first.markRead(first.runs[3])
    precondition(first.inboxItems(.notification).isEmpty && first.unreadCount == 1)
    precondition(first.runs[3].id == "t4", "Reading a notification must preserve Work history")
    do {
        try await first.markRead(first.runs[1])
        fatalError("Expected read failure")
    } catch {
        precondition(first.unreadCount == 1 && first.inboxItems(.review).count == 2)
    }
    precondition(first.runs[1].pullRequest == nil && first.workers.count == 1)
    precondition(first.visibleConversations.map(\.id) == [7])
    precondition(!first.loading && first.error == nil)
    precondition(
        WorkspaceServer.conversationRequests.withLock { $0.allSatisfy { $0 == "status=active" } },
        "Startup and refresh must not request archived conversations")
    first.showAllConversations = true
    let archiveRequest = Task { try await first.api.conversations() }
    try await until { WorkspaceServer.heldConversations.withLock { $0 != nil } }
    let conversationRevision = first.conversationsRevision
    await first.refresh()
    precondition(
        !first.loading && first.error == nil && first.conversations.map(\.id) == [7],
        "Slow archive loading must not block workspace refresh, even with All selected")
    precondition(
        first.conversationsRevision == conversationRevision,
        "Identical active snapshots must not invalidate deferred lists")
    WorkspaceServer.heldConversations.withLock { callback in
        callback?()
        callback = nil
    }
    let history = try await archiveRequest.value
    precondition(first.ordered(history).map(\.id) == [8, 7, 9])
    first.togglePin(9)
    precondition(first.ordered(history).map(\.id) == [9, 8, 7])
    precondition(workspace("a").pinned == [9] && workspace("b").pinned.isEmpty)
    let other = GuildWorkspace(api: first.api, userID: "other") {}
    precondition(other.pinned.isEmpty)
    first.showAllConversations = false
    precondition(first.visibleConversations.map(\.id) == [7])
    first.togglePin(9)
    let active = try await first.api.conversations(query: "old & new", activeOnly: true)
    let all = try await first.api.conversations(query: "old & new")
    precondition(active.isEmpty && all.map(\.id) == [2000])
    let selected = first.visibleConversations[0]
    do {
        try await other.change(selected, to: .archive)
        fatalError("Cannot archive another user's thread")
    } catch is PioneerClient.Unavailable {}
    let composer = ThreadModel(workspace: first, conversationID: nil, task: nil)
    composer.name = "  First    review  "
    await composer.send()
    precondition(!composer.canSend && composer.id == nil)
    composer.draft = "Review this"
    composer.name = String(repeating: "x", count: 49)
    precondition(!composer.canSend)
    composer.name = "  First    review  "
    for change: WorkspaceAPI.ConversationChange in [.rename(" New   name "), .archive, .reopen] {
        try await first.change(selected, to: change)
    }
    precondition(
        WorkspaceServer.changes.withLock { $0 } == [
            ["name": "New name"], ["status": "archived"], ["status": "active"],
        ])
    precondition(composer.draft == "Review this" && WorkspaceServer.starts.withLock { $0 } == 0)
    let send = Task { await composer.send() }
    await composer.send()
    await send.value
    precondition(composer.id == 7 && WorkspaceServer.starts.withLock { $0 } == 1)
    let firstPage = try await first.api.logs(taskID: "t1")
    precondition(
        firstPage.logs.first?.line == "first"
            && firstPage.nextCursor == "00000000000000000000000012")
    let page = try await first.api.logs(taskID: "t1", cursor: "00000000000000000000000012")
    precondition(page.logs.first?.line == "next" && page.nextCursor == nil)
    let decoder = JSONDecoder()
    let fixture = URL(fileURLWithPath: "../Fixtures/terminal-output.json")
    for event in try decoder.decode([GuildEvent].self, from: Data(contentsOf: fixture)) {
        first.receive(event)
    }
    // A replay with another UTC spelling is a duplicate, but a different line is not.
    precondition(first.liveOutput["t1"]?.map(\.line) == ["output", "next"])
    precondition(first.liveOutput["t1"]?.first?.detail?.toolType == "tool_result")

    let snapshot = try await first.api.logs(taskID: "t1", tail: true)
    let overlap = LogPage.Entry(line: "saved", timestamp: "2026-12-22T10:00:00+00:00")
    let merged = snapshot.latest(with: [overlap] + (first.liveOutput["t1"] ?? []))
    precondition(merged.map(\.line) == ["saved", "output", "next"])
    let burst = (1...60).map { LogPage.Entry(line: String($0), timestamp: nil) }
    let recent = snapshot.latest(with: burst)
    precondition(recent.count == 50 && recent.first?.line == "11" && recent.last?.line == "60")

    for object: [String: Any] in [
        [
            "type": "terminal-output", "taskId": "t1", "agentId": "a1", "line": "bash call",
            "timestamp": "2026-12-22T10:02:00Z",
            "detail": [
                "toolType": "tool_use", "name": "bash", "toolCallId": "stream-call",
                "input": ["command": "npm test"],
            ],
        ],
        [
            "type": "terminal-output", "taskId": "t1", "agentId": "a1", "line": "bash done",
            "timestamp": "2026-12-22T10:02:01Z",
            "detail": [
                "toolType": "tool_result", "name": "bash", "toolCallId": "stream-call",
                "output": "passed",
            ],
        ],
        [
            "type": "terminal-output", "taskId": "t1", "agentId": "a1", "line": "widget",
            "timestamp": "2026-12-22T10:02:02Z",
            "detail": [
                "toolType": "pi_json",
                "event": [
                    "type": "extension_ui_request", "method": "setWidget", "widgetKey": "custom",
                    "widgetLines": ["Fleet is running"],
                ],
            ],
        ],
    ] {
        first.receive(
            try decoder.decode(
                GuildEvent.self, from: JSONSerialization.data(withJSONObject: object)))
    }
    for i in 0..<75 {
        let event = ["type": "terminal-output", "taskId": "t1", "line": "ordinary \(i)"]
        first.receive(
            try decoder.decode(GuildEvent.self, from: JSONSerialization.data(withJSONObject: event))
        )
    }
    precondition(first.liveOutput["t1"]?.count == 50)
    precondition(first.piStreams["t1"]?.tools.first?.outputText == "passed")
    precondition(first.piStreams["t1"]?.widgets.first?.lines == ["Fleet is running"])
    first.seedPiStream(taskID: "t1", logs: snapshot.logs)
    precondition(first.piStreams["t1"]?.tools.first?.outputText == "passed")
    precondition(first.piStreams["t1"]?.widgets.first?.lines == ["Fleet is running"])
    precondition(other.piStreams.isEmpty)

    let task = first.runs[0]
    let controls = RunControls()
    await controls.load(first, run: task)
    precondition(controls.actions(for: task) == [.followup, .cancel])
    await controls.send(.followup, run: task, workspace: first)
    precondition(WorkspaceServer.actions.withLock { $0.isEmpty })
    controls.draft = " Check again "
    let duplicate = Task { await controls.send(.followup, run: task, workspace: first) }
    await controls.send(.followup, run: task, workspace: first)
    await duplicate.value
    precondition(
        controls.draft == " Check again " && WorkspaceServer.actions.withLock { $0.count } == 1)
    await controls.send(.followup, run: task, workspace: first)
    let actions = WorkspaceServer.actions.withLock { $0 }
    precondition(controls.draft.isEmpty && actions.count == 2 && actions[0] == actions[1])
    precondition(actions[0]["instructions"] == "Check again")
    let thread = ThreadModel(workspace: first, conversationID: task.conversationId, task: task)
    await thread.load()
    precondition(thread.messages.first?.content == task.question && thread.canWrite)
    await thread.load()
    precondition(
        WorkspaceServer.historyQueries.withLock { $0.last?["since"] }
            == "2026-01-01T00:00:00.123456Z")
    precondition(thread.hasEarlier, "Incremental refresh must preserve the older-history flag")
    await thread.load(earlier: true)
    precondition(!thread.hasEarlier)
    precondition(
        WorkspaceServer.historyQueries.withLock { $0.last! } == [
            "before": "2026-01-01T00:00:00.123456Z", "before_id": "00000000000000000000000008",
            "limit": "100",
        ])
    WorkspaceServer.historyUnavailable.withLock { $0 = true }
    await thread.load()
    precondition(thread.messages.isEmpty && thread.hasEarlier && thread.loadError != nil)
    WorkspaceServer.historyUnavailable.withLock { $0 = false }
    await thread.load()
    precondition(!thread.messages.isEmpty && thread.loadError == nil)
    precondition(
        WorkspaceServer.historyQueries.withLock { $0.last! }.isEmpty)
    thread.draft = "Use main"
    await thread.send()
    precondition(thread.id == 7 && thread.draft.isEmpty && thread.messages.count == 1)
    let start = ThreadModel(workspace: first, conversationID: nil, task: first.runs[3])
    start.draft = "Summarize this task"
    await start.send()
    precondition(start.id == 7 && start.draft.isEmpty)
    let readOnly = ThreadModel(workspace: first, conversationID: 8, task: nil)
    await readOnly.load()
    precondition(!readOnly.canWrite)
    let second = workspace("b")
    await second.refresh()
    precondition(second.runs.isEmpty && second.conversations.isEmpty && second.liveOutput.isEmpty)
    let failed = ThreadModel(workspace: second, conversationID: nil, task: nil)
    failed.draft = "Keep this draft"
    failed.name = "Keep this name"
    await failed.send()
    precondition(failed.name == "Keep this name")
    precondition(failed.draft == "Keep this draft" && failed.sendError != nil && failed.id == nil)
    let legacy = workspace("legacy")
    await legacy.refresh()
    precondition(legacy.error == nil, legacy.error ?? "Unexpected workspace error")
    precondition(legacy.conversations.count == 1 && legacy.workers.count == 1)
    precondition(!legacy.supportsInbox && legacy.runs.first?.id == "t1")
    let unavailable = workspace("revoked")
    await unavailable.refresh()
    precondition(unavailable.runs.isEmpty && unavailable.error != nil)
    try await checkReconnect(client, requestPaths: { WorkspaceServer.requestPaths.withLock { $0 } })
    {
        WorkspaceServer.afterSleep.withLock { $0 = true }
        WorkspaceServer.holdSnapshot.withLock { $0 = true }
    } whileRefreshing: { workspace in
        try await until { WorkspaceServer.heldSnapshot.withLock { $0 != nil } }
        precondition(
            !workspace.loading && workspace.runs.first?.state == "awaiting-review",
            "Waking must retain the previous workspace while its snapshot is pending")
        precondition(!workspace.conversations.isEmpty && !workspace.liveOutput.isEmpty)
        WorkspaceServer.holdSnapshot.withLock { $0 = false }
        WorkspaceServer.heldSnapshot.withLock { callback in
            callback?()
            callback = nil
        }
    }
    precondition(
        WorkspaceServer.historyQueries.withLock { Array($0.suffix(2)) } == [
            ["since": "2026-01-01T00:00:00.123456Z"], ["since": "2026-01-01T00:00:01Z"],
        ],
        "Wake catch-up must resume from REST history and advance since only after merging")
    await first.refresh()
    controls.draft = "Keep me"
    await controls.send(.cancel, run: task, workspace: first)
    precondition(controls.draft == "Keep me" && controls.actions(for: first.runs[0]).isEmpty)
    precondition(WorkspaceServer.actions.withLock { $0.count } == 2)
    let previous = workspace("previous")
    let stale = Task { await previous.refresh() }
    try await until { WorkspaceServer.heldRequest.withLock { $0 != nil } }
    previous.stop()
    let held = WorkspaceServer.heldRequest.withLock { request in
        defer { request = nil }
        return request
    }
    held?()
    await stale.value
    precondition(previous.workers.isEmpty)
}
