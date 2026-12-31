import Foundation
import Synchronization

private final class InteractiveTaskServer: URLProtocol, @unchecked Sendable {
    static let permission = Mutex<Bool?>(nil)
    static let busy = Mutex(false)
    static let attempts = Mutex<[[String: String]]>([])
    static let startReceipt = Mutex<String?>(nil)
    static let visible = Mutex(false)
    static let taskState = Mutex("pending")
    static let options = Mutex(#"{"state":"pending","actions":["cancel"]}"#)
    static let controlsUnavailable = Mutex(false)
    static let submissions = Mutex<[[String: String]]>([])
    static let actionReceipt = Mutex(#"{"taskId":"t-new","status":"accepted"}"#)
    static let actionFailure = Mutex(false)

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        let url = request.url!
        precondition(request.value(forHTTPHeaderField: "Authorization") == "Bearer session")
        let json: String
        var status = 200
        switch (request.httpMethod, url.path) {
        case ("GET", "/guilds/shop"):
            let state = Self.busy.withLock { $0 } ? "working" : "idle"
            let permission =
                Self.permission.withLock { $0 }.map { "\"can_start_interactive\":\($0)," } ?? ""
            json = #"""
                {\#(permission)"agents":[
                  {"id":"a-1","name":"One","worker_name":"Mill","worker_id":"w1","state":"\#(state)"},
                  {"id":"a-2","name":"Two","worker_name":"Mill","worker_id":"w1","state":"error"},
                  {"id":"taken","worker_id":"w1","state":"idle","current_task_id":"t-3"},
                  {"id":"away","worker_id":"w1","state":"offline"},
                  {"id":"foreman","type":"foreman","worker_id":"w1","state":"idle"},
                  {"id":"unassigned","state":"idle"},
                  {"worker_id":"w1","state":"idle"}
                ]}
                """#
        case ("GET", "/api/guilds/shop/conversations"):
            json = "[]"
        case ("GET", "/guilds/shop/tasks/inbox"):
            let state = Self.taskState.withLock { $0 }
            json =
                Self.visible.withLock { $0 }
                ? #"[{"id":"t-new","description":"Build","state":"\#(state)","task_type":"interactive"}]"#
                : "[]"
        case ("GET", "/guilds/shop/tasks/t-new/actions"):
            status = Self.controlsUnavailable.withLock { $0 } ? 503 : 200
            json = Self.options.withLock { $0 }
        case ("POST", "/guilds/shop/tasks/t-new/actions"):
            let body = request.testBody()
            precondition(UUID(uuidString: body["request_id"] ?? "") != nil)
            Self.submissions.withLock { $0.append(body) }
            json = Self.actionReceipt.withLock { $0 }
            if Self.actionFailure.withLock({ $0 }) { status = 503 }
        case ("POST", "/guilds/shop/agents/a-1/run"), ("POST", "/guilds/shop/agents/a-2/run"):
            precondition(
                request.value(forHTTPHeaderField: "Content-Type") == "application/json; charset=utf-8")
            let fields = request.testBody()
            precondition(UUID(uuidString: fields["request_id"] ?? "") != nil)
            Self.attempts.withLock { $0.append(fields) }
            if fields["tool"] == "pi" {
                status = 409
                json = "{}"
            } else {
                precondition(url.path == "/guilds/shop/agents/a-2/run")
                json = Self.startReceipt.withLock { $0 }
                    ?? #"{"status":"started","taskId":"t-new","agentId":"a-2","tool":"codex"}"#
            }
        default: fatalError("Unexpected request: \(url.path)")
        }
        let response = HTTPURLResponse(
            url: url, statusCode: status, httpVersion: nil,
            headerFields: ["Content-Type": "application/json"])!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data(json.utf8))
        client?.urlProtocolDidFinishLoading(self)
    }
}

@MainActor
func checkInteractiveTask() async throws {
    let config = URLSessionConfiguration.ephemeral
    config.protocolClasses = [InteractiveTaskServer.self]
    let client = PioneerClient(
        origin: URL(string: "https://example.invalid")!, session: URLSession(configuration: config))
    let workspace = GuildWorkspace(
        api: WorkspaceAPI(client: client, guild: "shop", token: "session"), userID: "user"
    ) { fatalError("Unexpected session expiry") }
    await workspace.refresh()
    precondition(workspace.roster.freeSlots.isEmpty && workspace.workers["w1"] == "Mill")
    InteractiveTaskServer.permission.withLock { $0 = true }
    await workspace.refresh()
    let slots = workspace.roster.freeSlots
    precondition(slots.map(\.id) == ["a-1", "a-2"] && slots[0].label == "Mill · One")
    let draft = InteractiveTaskModel(workspace: workspace)
    draft.prompt = " \n "
    await draft.start()
    precondition(!draft.canStart && draft.error == nil)
    draft.prompt = " Build "
    draft.tool = .pi
    draft.model = " sonnet "
    draft.provider = " bedrock "
    InteractiveTaskServer.permission.withLock { $0 = false }
    await draft.start()
    precondition(!draft.canStart && workspace.roster.canStartInteractive == false)
    InteractiveTaskServer.permission.withLock { $0 = true }
    await workspace.refresh()
    InteractiveTaskServer.busy.withLock { $0 = true }
    await draft.start()
    precondition(!draft.canStart && draft.error != nil && draft.slot == slots[0])
    precondition(
        InteractiveTaskServer.attempts.withLock { $0.isEmpty }, "Never substitute a different agent"
    )
    InteractiveTaskServer.busy.withLock { $0 = false }
    workspace.receive(
        try JSONDecoder().decode(
            GuildEvent.self,
            from: Data(
                #"{"type":"agent-state","agentId":"a-1","state":"idle"}"#.utf8)))
    try await until { draft.canStart }
    await draft.start()
    precondition(draft.error != nil && draft.taskID == nil && draft.prompt == " Build ")
    precondition(draft.model == " sonnet " && draft.provider == " bedrock ")
    await draft.start()
    draft.slot = slots[1]
    await draft.start()
    draft.tool = .codex
    draft.model = " "
    let concurrent = Task { await draft.start() }
    await draft.start()
    await concurrent.value
    precondition(draft.taskID == "t-new" && draft.prompt.isEmpty && draft.error == nil)
    precondition(draft.destination == nil, "Wait for the task before opening its detail")
    draft.prompt = "Do not repost while waiting for Work"
    await draft.start()
    InteractiveTaskServer.visible.withLock { $0 = true }
    await workspace.refresh()
    precondition(draft.destination == "t-new")
    let attempts = InteractiveTaskServer.attempts.withLock { $0 }
    precondition(attempts.count == 4 && attempts[0] == attempts[1])
    precondition(
        attempts[0].filter { $0.key != "request_id" } == [
            "tool": "pi", "model": "sonnet", "provider": "bedrock", "prompt": "Build",
        ])
    precondition(Set(attempts.compactMap { $0["request_id"] }).count == 3)
    precondition(
        attempts[3].filter { $0.key != "request_id" } == ["tool": "codex", "prompt": "Build"])
    try await checkInteractiveControls(workspace)

    for receipt in [
        #"{"status":"started","taskId":"","agentId":"a-2","tool":"codex"}"#,
        #"{"status":"queued","taskId":"t-new","agentId":"a-2","tool":"codex"}"#,
        #"{"status":"started","agentId":"a-2","tool":"codex"}"#,
    ] {
        InteractiveTaskServer.startReceipt.withLock { $0 = receipt }
        do {
            _ = try await workspace.api.startRun(
                agentID: "a-2",
                body: StartRequest(prompt: "Build", requestId: UUID().uuidString, tool: "codex"))
            preconditionFailure("An invalid start receipt must not confirm a task")
        } catch {}
    }
    InteractiveTaskServer.startReceipt.withLock { $0 = nil }
}

@MainActor
private func checkInteractiveControls(_ workspace: GuildWorkspace) async throws {
    let controls = RunControls()

    func load(_ state: String, actions: [String]) async -> Run {
        InteractiveTaskServer.taskState.withLock { $0 = state }
        let data = try! JSONSerialization.data(withJSONObject: ["state": state, "actions": actions])
        InteractiveTaskServer.options.withLock { $0 = String(decoding: data, as: UTF8.self) }
        await workspace.refresh()
        let run = workspace.currentRun("t-new")!
        precondition(run.taskType == "interactive")
        await controls.load(workspace, run: run)
        return run
    }

    let pending = await load("pending", actions: ["cancel"])
    precondition(controls.actions(for: pending) == [.cancel])
    let working = await load("working", actions: ["message", "cancel", "future-action"])
    precondition(controls.actions(for: working) == [.message, .cancel])
    precondition(controls.actions(for: pending).isEmpty, "Never offer stale-state controls")
    controls.draft = " \n "
    await controls.send(.message, run: working, workspace: workspace)
    precondition(InteractiveTaskServer.submissions.withLock { $0.isEmpty })
    controls.draft = " Continue the session "
    await controls.send(.message, run: working, workspace: workspace)
    precondition(
        controls.draft.isEmpty && controls.feedback == "Request accepted.",
        "Unknown nonempty receipt statuses such as accepted remain valid")

    let paused = await load("awaiting-review", actions: ["redirect", "cancel", "finalize"])
    precondition(controls.actions(for: paused) == [.redirect, .finalize, .cancel])
    controls.draft = " Resume with these instructions "
    await controls.send(.redirect, run: paused, workspace: workspace)
    precondition(controls.draft.isEmpty)
    await controls.send(.finalize, run: paused, workspace: workspace)
    let disconnected = await load("awaiting-review", actions: ["cancel", "finalize"])
    controls.draft = "Keep this draft"
    await controls.send(.redirect, run: disconnected, workspace: workspace)
    precondition(controls.draft == "Keep this draft")
    precondition(InteractiveTaskServer.submissions.withLock { $0.count } == 3)

    _ = await load("working", actions: ["message", "cancel"])
    await controls.send(.cancel, run: paused, workspace: workspace)
    precondition(InteractiveTaskServer.submissions.withLock { $0.count } == 3)
    for state in ["done", "failed", "error", "cancelled"] {
        let terminal = await load(state, actions: [])
        precondition(controls.actions(for: terminal).isEmpty)
    }
    let viewer = await load("working", actions: [])
    precondition(controls.actions(for: viewer).isEmpty, "Read-only users have no controls")
    let active = await load("working", actions: ["message", "cancel"])
    InteractiveTaskServer.controlsUnavailable.withLock { $0 = true }
    await controls.load(workspace, run: active)
    precondition(controls.unavailable && controls.actions(for: active).isEmpty)
    precondition(controls.draft == "Keep this draft")
    InteractiveTaskServer.controlsUnavailable.withLock { $0 = false }
    await controls.load(workspace, run: active)
    precondition(!controls.unavailable && controls.actions(for: active) == [.message, .cancel])
    await controls.send(.cancel, run: active, workspace: workspace)
    precondition(controls.cancelled)

    let submissions = InteractiveTaskServer.submissions.withLock { $0 }
    precondition(
        submissions.map { $0["action"]! } == ["message", "redirect", "finalize", "cancel"])
    precondition(
        submissions.map { $0["state"]! } == [
            "working", "awaiting-review", "awaiting-review", "working",
        ])
    precondition(submissions[0]["instructions"] == "Continue the session")
    precondition(submissions[1]["instructions"] == "Resume with these instructions")
    precondition(submissions[2]["instructions"] == nil && submissions[3]["instructions"] == nil)
    precondition(Set(submissions.compactMap { $0["request_id"] }).count == 4)

    for receipt in [
        #"{"taskId":"another-task","status":"sent"}"#,
        #"{"taskId":"t-new","status":""}"#,
    ] {
        InteractiveTaskServer.actionReceipt.withLock { $0 = receipt }
        do {
            try await workspace.api.submit(
                "t-new", body: .init(action: .message, requestId: UUID().uuidString, state: "working"))
            preconditionFailure("An invalid receipt must not confirm an action")
        } catch {}
    }
    InteractiveTaskServer.actionReceipt.withLock {
        $0 = #"{"taskId":"t-new","status":"accepted"}"#
    }
    let retryControls = RunControls()
    await retryControls.load(workspace, run: active)
    retryControls.draft = "Retried directive"
    InteractiveTaskServer.actionFailure.withLock { $0 = true }
    await retryControls.send(.message, run: active, workspace: workspace)
    precondition(retryControls.draft == "Retried directive")
    let first = InteractiveTaskServer.submissions.withLock { $0.last! }
    InteractiveTaskServer.actionFailure.withLock { $0 = false }
    await retryControls.send(.message, run: active, workspace: workspace)
    let retried = InteractiveTaskServer.submissions.withLock { $0.last! }
    precondition(first == retried, "An explicit retry must reuse the exact typed request and UUID")
    precondition(retryControls.draft.isEmpty)
    precondition(InteractiveTaskServer.submissions.withLock { $0.count } == 8)
}
