import Foundation
import Synchronization

private final class UsageServer: URLProtocol, @unchecked Sendable {
    static let requests = Mutex<[URLRequest]>([])
    static let held = Mutex<(@Sendable () -> Void)?>(nil)
    static let holdNext = Mutex(false)
    static let cost = Mutex<Double?>(0.25)
    static let fail = Mutex(false)

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        let amount = Self.cost.withLock { $0 }
        let json: [String: Any] = [
            "currency": "USD", "input_tokens": 100, "output_tokens": 20,
            "cache_read_tokens": 30, "cache_write_tokens": 40,
            "estimated_cost": amount as Any? ?? NSNull(),
            "known_cost": amount as Any? ?? NSNull(),
            "pricing_complete": amount != nil, "usage_complete": true,
            "contributions": [[
                "id": "worker:1", "source": "worker", "task_id": "t1",
                "session_id": "s1", "model": NSNull(), "models": ["model-a", "model-b"],
                "input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 30,
                "cache_write_tokens": 40, "estimated_cost": amount as Any? ?? NSNull(),
                "pricing_complete": amount != nil, "usage_complete": true,
            ]],
        ]
        let data = try! JSONSerialization.data(withJSONObject: json)
        let status = Self.fail.withLock { $0 } ? 503 : 200
        let reply: @Sendable () -> Void = {
            self.client?.urlProtocol(
                self, didReceive: HTTPURLResponse(
                    url: self.request.url!, statusCode: status, httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"])!,
                cacheStoragePolicy: .notAllowed)
            self.client?.urlProtocol(self, didLoad: data)
            self.client?.urlProtocolDidFinishLoading(self)
        }
        if Self.holdNext.withLock({ value in defer { value = false }; return value }) {
            Self.held.withLock { $0 = reply }
        } else {
            reply()
        }
        Self.requests.withLock { $0.append(self.request) }
    }
}

@MainActor
func checkUsage() async throws {
    let configuration = URLSessionConfiguration.ephemeral
    configuration.protocolClasses = [UsageServer.self]
    let client = PioneerClient(
        origin: URL(string: "https://example.invalid")!,
        session: URLSession(configuration: configuration))
    let api = WorkspaceAPI(client: client, guild: "first", token: "account-one")
    let workspace = GuildWorkspace(api: api, userID: "one", expired: {})
    let model = UsageDetailsModel()
    await model.load(api, scope: .task("t1"))
    precondition(model.summary?.inputTokens == 100)
    precondition(model.summary?.cacheWriteTokens == 40)
    precondition(model.summary?.contributions.first?.models == ["model-a", "model-b"])
    let unknown = try JSONDecoder().decode(
        UsageSummary.Contribution.self,
        from: Data(#"{"id":"foreman:2","source":"foreman","models":[],"inputTokens":0,"outputTokens":0,"cacheReadTokens":0,"cacheWriteTokens":0,"pricingComplete":false,"usageComplete":false}"#.utf8))
    precondition(unknown.modelLabel == "Unknown model")
    precondition(UsageSummary.money(0.000001, currency: "USD") == "<0.0001 USD")
    precondition(!UsageSummary.money(0, currency: "USD").contains("<"))
    precondition(model.summary?.costLabel.contains("USD") == true)
    let event = try JSONDecoder().decode(
        GuildEvent.self, from: Data(#"{"type":"claude-usage","taskId":"t1","costUsd":0.25}"#.utf8))
    for _ in 0..<3 {
        workspace.receive(event)
        await model.load(api, scope: .task("t1"))
    }
    precondition(workspace.usageRevision == 3)
    precondition(model.summary?.estimatedCost == 0.25, "Repeated events must replace, not add totals")
    precondition(model.summary?.contributions.count == 1)

    UsageServer.cost.withLock { $0 = 0 }
    await model.load(api, scope: .task("t1"))
    precondition(model.summary?.estimatedCost == 0)
    precondition(model.summary?.pricingComplete == true)
    UsageServer.cost.withLock { $0 = nil }
    await model.load(api, scope: .conversation(42))
    precondition(model.summary?.estimatedCost == nil)
    precondition(model.summary?.costLabel.contains("Unavailable") == true)

    UsageServer.holdNext.withLock { $0 = true }
    let before = UsageServer.requests.withLock { $0.count }
    let old = Task { await model.load(api, scope: .task("old")) }
    try await until { UsageServer.requests.withLock { $0.count > before } }
    UsageServer.cost.withLock { $0 = 0.75 }
    let other = WorkspaceAPI(client: client, guild: "second", token: "account-two")
    await model.load(other, scope: .conversation(7))
    UsageServer.held.withLock { reply in reply?(); reply = nil }
    await old.value
    precondition(model.summary?.estimatedCost == 0.75, "Late previous-account response must be ignored")
    let request = UsageServer.requests.withLock { $0.last! }
    precondition(request.url?.path == "/guilds/second/usage/summary")
    precondition(request.url?.query == "conversation_id=7")
    precondition(request.value(forHTTPHeaderField: "Authorization") == "Bearer account-two")

    UsageServer.fail.withLock { $0 = true }
    await model.load(other, scope: .conversation(7))
    precondition(model.failed && model.summary == nil, "A failed refresh cannot retain a current-looking total")
    UsageServer.fail.withLock { $0 = false }
}
