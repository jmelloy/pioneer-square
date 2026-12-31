import Foundation

let decoder = JSONDecoder()
let card = try decoder.decode(
    AgentCard.self,
    from: Data(#"{"name":"Pioneer Square","version":"1.0.0","skills":[]}"#.utf8)
)
precondition(card.name == "Pioneer Square" && card.version == "1.0.0")

let update = try decoder.decode(
    GuildEvent.self,
    from: Data(#"{"type":"task-update","taskId":"t-1","state":"working","workerId":null}"#.utf8)
)
precondition(update.type == "task-update" && update.taskId == "t-1" && update.state == "working")
let question = try decoder.decode(
    GuildEvent.self,
    from: Data(#"{"type":"needs-input","workerId":"w-1","description":"Which branch?"}"#.utf8)
)
precondition(question.type == "needs-input" && question.taskId == nil)

for invalid in [
    "http://example.org", "https://user@example.org", "https://example.org/?token=test",
    "http://localhost.example.org", "http://localhost@evil.example", "http://localhost:8000/api",
    "http://127.0.0.1:0", "https://example.org:65536", "http://192.168.1.10", "ftp://localhost",
] {
    precondition(AppConfig.origin(invalid) == nil)
}
for port in [1, 65535] {
    precondition(AppConfig.origin("https://example.org:\(port)")?.port == port)
}
for local in ["http://localhost:8000", "http://127.0.0.1:8056", "http://[::1]:8000"] {
    #if DEBUG
        guard let url = AppConfig.origin(local) else { fatalError("Expected a loopback origin") }
        let task = try PioneerClient(origin: url).guildSocket(guild: "abc123", token: "test")
        let socketURL = task.originalRequest?.url
        precondition(socketURL?.scheme == "ws" || socketURL?.scheme == "http")
        precondition(socketURL?.host == url.host && socketURL?.port == url.port)
    #else
        precondition(AppConfig.origin(local) == nil)
    #endif
}
#if DEBUG
    if let override = ProcessInfo.processInfo.environment["PIONEER_BACKEND_URL"] {
        precondition(AppConfig.backendURL == AppConfig.origin(override))
    }
#else
    precondition(AppConfig.backendURL == nil, "The standalone checks have no bundled backend")
#endif

guard let origin = AppConfig.origin("https://example.org:8443/") else {
    fatalError("Expected an HTTPS origin")
}
let client = PioneerClient(origin: origin)
let socket = try client.guildSocket(guild: "abc123", token: "test&other=value")
precondition(socket.state == .suspended)
guard let url = socket.originalRequest?.url else { fatalError("Missing socket request") }
// URLSession may expose the HTTPS upgrade request instead of the WSS URL.
precondition(url.scheme == "https" || url.scheme == "wss")
precondition(url.host == "example.org" && url.port == 8443 && url.path == "/ws/abc123")
let items = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems
precondition(items == [URLQueryItem(name: "token", value: "test&other=value")])
precondition((try? client.guildSocket(guild: "../wrong", token: "test")) == nil)
try checkGeneratedResponseRequirements()
try checkMarkdown()
try checkPiStreams()
try checkPiSubagents()
try checkConversationBubbles()
try await checkNetworkDiagnostics()
try await checkRefreshCycles()
try await checkUsage()
await checkSession()
await checkAlerts()
try await checkConversationView()
try await checkConversationCheckIns()
try await checkPiStreamView()
try await checkWorkspace()
try await checkInteractiveTask()
try await checkPullRequest()
print("Pioneer Square client checks passed")
