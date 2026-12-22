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
] {
    precondition(AppConfig.origin(invalid) == nil)
}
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
await checkSession()
try await checkWorkspace()
print("Pioneer Square client checks passed")
