import AppKit
import SwiftUI
import Synchronization

private final class PiStreamViewServer: URLProtocol, @unchecked Sendable {
    static let historyRequests = Mutex(0)
    static let logRequests = Mutex(0)
    static let actionRequests = Mutex(0)
    static let history: Data = {
        let snapshot: [String: Any] = [
            "kind": "pi-subagents.async-status-snapshot", "version": 1, "generatedAt": 123,
            "caps": [
                "maxRuns": 20, "maxChildrenPerNode": 8, "maxDepth": 3,
                "maxStringLength": 160, "maxSerializedBytes": 32768,
            ],
            "omitted": ["runs": 0, "children": 0, "byteLimitExceeded": false],
            "runs": [
                [
                    "id": "fixture-run", "kind": "subagent", "label": "Fixture reviewer",
                    "state": "running", "agent": "Fixture agent",
                    "children": [
                        [
                            "id": "fixture-step", "kind": "step", "label": "Fixture decision",
                            "state": "running", "progressText": "Waiting for fixture approval",
                            "activity": [
                                "state": "needs_attention", "currentTool": "contact_supervisor",
                            ],
                        ]
                    ],
                ]
            ],
        ]
        let payload = String(
            decoding: try! JSONSerialization.data(withJSONObject: snapshot), as: UTF8.self)
        let details: [[String: Any]] = [
            [
                "toolType": "pi_json",
                "event": [
                    "type": "extension_ui_request", "method": "setWidget",
                    "widgetKey": "subagent-async",
                    "widgetLines": ["PI_SUBAGENT_ASYNC_JSON:" + payload],
                ],
            ],
            [
                "toolType": "tool_use", "name": "bash", "toolCallId": "fixture-call",
                "input": ["command": "printf 'fixture check'"],
            ],
            [
                "toolType": "pi_json",
                "event": [
                    "type": "tool_execution_update", "toolName": "bash",
                    "toolCallId": "fixture-call",
                ],
                "output": "Fixture tests running",
            ],
            [
                "toolType": "tool_result", "name": "bash", "toolCallId": "fixture-call",
                "output": "Fixture tests passed", "is_error": false,
            ],
        ]
        let messages: [[String: Any]] = details.enumerated().map { index, detail in
            [
                "id": "fixture-message-\(index)", "content": "Fixture event \(index)",
                "from_agent": "fixture-agent", "author_name": "Fixture worker", "source": "worker",
                "task_id": "t-fixture", "created_at": "2026-01-01T00:00:0\(index)Z",
                "detail": detail,
            ]
        }
        return try! JSONSerialization.data(withJSONObject: [
            "messages": messages, "has_previous": false,
        ])
    }()
    static let logs: Data = {
        let page = try! JSONSerialization.jsonObject(with: history) as! [String: Any]
        let messages = page["messages"] as! [[String: Any]]
        let entries = messages.map { message in
            [
                "line": message["content"]!,
                "timestamp": message["created_at"]!, "agent_id": message["from_agent"]!,
                "detail": message["detail"]!,
            ]
        }
        return try! JSONSerialization.data(withJSONObject: [
            "logs": entries, "next_cursor": NSNull(),
        ])
    }()

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        precondition(
            request.httpMethod == "GET", "The rendering fixture must never send a directive")
        let data: Data
        switch request.url!.path {
        case "/guilds/pi-view":
            data = Data(
                #"{"agents":[{"id":"fixture-agent","name":"Fixture agent","type":"worker","worker_id":"fixture-worker","worker_name":"Fixture mill","state":"working","current_task_id":"t-fixture"}]}"#
                    .utf8)
        case "/guilds/pi-view/tasks/inbox":
            data = Data(
                #"[{"id":"t-fixture","name":"Fixture task","description":"Fixture task description","state":"working","worker_id":"fixture-worker","tool":"pi","model":"fixture-model","task_type":"interactive","conversation_id":71,"latest_output":"Fixture saved output"}]"#
                    .utf8)
        case "/api/guilds/pi-view/conversations":
            data = Data(
                #"[{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":71,"name":"Pi fixture thread","user_id":"fixture-reader","status":"active"}]"#
                    .utf8)
        case "/guilds/pi-view/usage/summary":
            data = Data(
                #"{"currency":"USD","input_tokens":0,"output_tokens":0,"cache_read_tokens":0,"cache_write_tokens":0,"estimated_cost":null,"known_cost":null,"pricing_complete":false,"usage_complete":false,"contributions":[]}"#.utf8)
        case "/guilds/pi-view/tasks/t-fixture/actions":
            Self.actionRequests.withLock { $0 += 1 }
            data = Data(#"{"state":"working","actions":["message","cancel"]}"#.utf8)
        case "/guilds/pi-view/tasks/t-fixture/logs":
            let query = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)!
                .queryItems!
            precondition(query.contains(URLQueryItem(name: "tail", value: "true")))
            precondition(query.contains(URLQueryItem(name: "limit", value: "50")))
            Self.logRequests.withLock { $0 += 1 }
            data = Self.logs
        case "/api/guilds/pi-view/conversations/71":
            data = Data(
                #"{"guild_id":1,"created_at":"2026-01-01T00:00:00.123456Z","updated_at":"2026-01-01T00:00:00.123456Z","id":71,"name":"Pi fixture thread","user_id":"fixture-reader","status":"active"}"#
                    .utf8)
        case "/api/guilds/pi-view/conversations/71/messages":
            Self.historyRequests.withLock { $0 += 1 }
            data = Self.history
        default:
            fatalError("Unexpected Pi view fixture request: \(request.url!.path)")
        }
        client?.urlProtocol(
            self,
            didReceive: HTTPURLResponse(
                url: request.url!, statusCode: 200, httpVersion: nil,
                headerFields: ["Content-Type": "application/json"])!,
            cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }
}

@MainActor
func checkPiStreamView() async throws {
    _ = NSApplication.shared
    let configuration = URLSessionConfiguration.ephemeral
    configuration.protocolClasses = [PiStreamViewServer.self]
    let session = URLSession(configuration: configuration)
    defer { session.invalidateAndCancel() }
    let workspace = GuildWorkspace(
        api: WorkspaceAPI(
            client: PioneerClient(
                origin: URL(string: "https://example.invalid")!, session: session),
            guild: "pi-view", token: "fixture-only"),
        userID: "fixture-reader", expired: { fatalError("Unexpected fixture expiry") })
    let model = ThreadModel(workspace: workspace, conversationID: 71, task: nil)
    await model.load()
    precondition(model.loadError == nil && model.conversation?.title == "Pi fixture thread")
    precondition(
        model.messages.count == 4 && model.messages.allSatisfy { $0.taskId == "t-fixture" })
    let rows = model.rows
    precondition(rows.count == 2, "REST updates must project into one widget and one tool card")
    precondition(ConversationBubbleKind(row: rows[0]) == .widget)
    precondition(ConversationBubbleKind(row: rows[1]) == .tool)
    var failedRow = rows[1]
    failedRow.tool?.priority = 3
    precondition(ConversationBubbleKind(row: failedRow) == .error,
        "Grouped failures must override the original tool-call bubble style")
    let root = rows[0].widget!.snapshot!.runs[0]
    precondition(root.label == "Fixture reviewer" && root.children[0].label == "Fixture decision")
    precondition(root.children[0].activityState == "needs_attention")
    precondition(root.children[0].currentTool == "contact_supervisor")
    precondition(rows[1].tool?.title == "printf 'fixture check'")
    precondition(
        rows[1].tool?.status == "completed" && rows[1].tool?.outputText == "Fixture tests passed")

    @MainActor
    func render<Content: View>(_ content: Content, filename: String, ready: () -> Bool) async throws
    {
        let host = NSHostingController(
            rootView: NavigationStack { content }
                .background(Color.white).environment(\.colorScheme, .light))
        let window = NSWindow(contentViewController: host)
        window.setContentSize(NSSize(width: 800, height: 1000))
        window.makeKeyAndOrderFront(nil)
        defer { window.close() }
        try await until(ready)
        // SwiftUI exposes no AX children in this standalone host; assert projection above, not AX labels.
        try await Task.sleep(for: .milliseconds(300))
        host.view.layoutSubtreeIfNeeded()
        precondition(host.view.bounds.width > 0 && host.view.bounds.height > 0)
        guard let bitmap = host.view.bitmapImageRepForCachingDisplay(in: host.view.bounds) else {
            fatalError("Hosted view must support a rendered bitmap")
        }
        host.view.cacheDisplay(in: host.view.bounds, to: bitmap)
        precondition(bitmap.pixelsWide > 0 && bitmap.pixelsHigh > 0)
        let colors = Set(
            stride(from: 0, to: bitmap.pixelsHigh, by: 8).flatMap { y in
                stride(from: 0, to: bitmap.pixelsWide, by: 8).compactMap { x in
                    bitmap.colorAt(x: x, y: y)
                }
            })
        precondition(colors.count > 4, "Hosted view must render more than a blank background")
        guard let png = bitmap.representation(using: .png, properties: [:]) else {
            fatalError("Hosted view bitmap must encode as PNG")
        }
        precondition(png.count > 1000)
        if let directory = ProcessInfo.processInfo.environment["PI_STREAM_SCREENSHOT_DIR"] {
            let destination = URL(fileURLWithPath: directory, isDirectory: true)
            try FileManager.default.createDirectory(
                at: destination, withIntermediateDirectories: true)
            try png.write(
                to: destination.appendingPathComponent(filename), options: .atomic)
        }
    }

    let previousRequests = PiStreamViewServer.historyRequests.withLock { $0 }
    try await render(
        ThreadView(workspace: workspace, conversationID: 71, task: nil),
        filename: "pi-thread-view.png"
    ) { PiStreamViewServer.historyRequests.withLock { $0 > previousRequests } }

    await workspace.refresh()
    guard let run = workspace.currentRun("t-fixture") else {
        fatalError("Workspace REST fixture must load the task")
    }
    precondition(workspace.roster.workerName("fixture-worker") == "Fixture mill")
    precondition(workspace.conversations.map(\.id) == [71])
    precondition(
        workspace.piStreams[run.id] == nil, "Only the actual TaskStream fetch should seed Pi state")
    let controls = RunControls()
    let previousLogs = PiStreamViewServer.logRequests.withLock { $0 }
    try await render(
        TaskStream(workspace: workspace, taskID: run.id, fromAlert: false, controls: controls),
        filename: "pi-task-stream.png"
    ) {
        PiStreamViewServer.logRequests.withLock { $0 > previousLogs }
            && workspace.piStreams[run.id]?.widgets.count == 1
            && controls.actions(for: run).contains(.message)
    }
    func checkHydratedState(_ workspace: GuildWorkspace) {
        let stream = workspace.piStreams[run.id]!
        precondition(stream.tools.count == 1 && stream.widgets.count == 1)
        precondition(stream.tools[0].title == "printf 'fixture check'")
        precondition(
            stream.tools[0].status == "completed"
                && stream.tools[0].outputText == "Fixture tests passed")
        let child = stream.widgets[0].snapshot!.runs[0].children[0]
        precondition(child.label == "Fixture decision" && child.activityState == "needs_attention")
        precondition(child.currentTool == "contact_supervisor")
    }
    checkHydratedState(workspace)
    let toolID = workspace.piStreams[run.id]!.tools[0].id
    for index in 0..<60 {
        workspace.receive(
            try JSONDecoder().decode(
                GuildEvent.self,
                from: Data(
                    #"{"type":"terminal-output","taskId":"t-fixture","agentId":"fixture-agent","line":"Fixture ordinary \#(index)"}"#
                        .utf8)))
    }
    precondition(workspace.liveOutput[run.id]?.count == 50)
    precondition(workspace.liveOutput[run.id]?.first?.line == "Fixture ordinary 10")
    precondition(workspace.piStreams[run.id]!.tools[0].id == toolID)
    checkHydratedState(workspace)

    let detailWorkspace = GuildWorkspace(
        api: workspace.api, userID: "fixture-reader",
        expired: { fatalError("Unexpected fixture expiry") })
    await detailWorkspace.refresh()
    precondition(detailWorkspace.currentRun(run.id) != nil)
    precondition(
        detailWorkspace.piStreams.isEmpty, "RunDetail must hydrate its own fresh workspace")
    let previousActions = PiStreamViewServer.actionRequests.withLock { $0 }
    let previousDetailLogs = PiStreamViewServer.logRequests.withLock { $0 }
    try await render(
        RunDetail(workspace: detailWorkspace, taskID: run.id), filename: "pi-task-detail.png"
    ) {
        PiStreamViewServer.actionRequests.withLock { $0 > previousActions }
            && PiStreamViewServer.logRequests.withLock { $0 > previousDetailLogs }
            && detailWorkspace.piStreams[run.id]?.tools.count == 1
            && detailWorkspace.piStreams[run.id]?.widgets.count == 1
    }
    checkHydratedState(detailWorkspace)
}
