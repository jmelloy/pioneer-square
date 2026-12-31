import AppKit
import SwiftUI

@MainActor
func checkConversationBubbles() throws {
    var nextID = 0
    func row(
        sender: String? = "foreman", role: String? = nil, source: String? = nil,
        level: String? = nil, type: String? = nil, failed: Bool = false
    ) throws -> PiConversationRow {
        nextID += 1
        var json: [String: Any] = [
            "id": "fixture-\(nextID)", "content": "A readable task update",
            "created_at": "2026-01-01T00:00:00Z",
        ]
        json["from_agent"] = sender
        json["role"] = role
        json["source"] = source
        json["level"] = level
        if role == "tool_result" { json["isError"] = failed }
        if let type {
            json["detail"] = ["toolType": type, "is_error": failed]
        }
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return PiConversationRow(
            message: try decoder.decode(
                ChatLine.self, from: JSONSerialization.data(withJSONObject: json)))
    }

    let fixtures: [(PiConversationRow, ConversationBubbleKind)] = try [
        (row(sender: "user"), .user), (row(), .foreman),
        (row(sender: "a-worker"), .agent), (row(sender: "github"), .github),
        (row(sender: nil), .system), (row(sender: "system"), .system),
        (row(role: "tool_use"), .tool), (row(role: "tool_result"), .result),
        (row(type: "tool_use"), .tool), (row(type: "tool_result"), .result),
        (row(type: "tool_result", failed: true), .error),
        (row(role: "tool_result", failed: true), .error),
        (row(type: "thinking"), .thinking), (row(type: "assistant_message"), .agent),
        (row(source: "worker", level: "thinking"), .thinking),
        (row(source: "worker", level: "auth"), .auth),
        (row(source: "worker", level: "worker"), .worker),
        (row(source: "worker", level: "claude"), .agent),
        (row(source: "worker", level: "future"), .worker),
        (row(role: "future_role"), .system), (row(type: "future_event"), .system),
        (row(source: "worker", level: "thinking", type: "tool_use"), .tool),
    ]
    for (fixture, expected) in fixtures {
        precondition(ConversationBubbleKind(row: fixture) == expected)
    }
    precondition(
        Set(ConversationBubbleKind.allCases.map(\.label)).count
            == ConversationBubbleKind.allCases.count,
        "Each activity type needs a distinct readable label, not color alone")
    precondition(ConversationBubbleKind.allCases.allSatisfy { !$0.symbol.isEmpty })

    let messages = try [
        row(sender: "user"), row(), row(role: "tool_use"),
        row(source: "worker", level: "thinking"),
    ]
    for scheme in [ColorScheme.light, .dark] {
        let host = NSHostingView(
            rootView:
                VStack(alignment: .leading, spacing: 16) {
                    ForEach(messages) { row in
                        ConversationBubble(row: row, mine: row.message.fromAgent == "user")
                    }
                }
                .padding()
                .frame(width: 320)
                .environment(\.colorScheme, scheme)
                .environment(\.dynamicTypeSize, .accessibility3))
        precondition(
            host.fittingSize.width == 320 && host.fittingSize.height > 100,
            "Narrow, accessible bubbles must lay out in both appearances")
    }

    if let directory = ProcessInfo.processInfo.environment["PIONEER_BUBBLE_SCREENSHOT_DIR"] {
        let examples = fixtures.filter {
            [.user, .foreman, .github, .tool, .result, .error, .thinking, .auth, .worker].contains(
                $0.1)
        }
        var seen = Set<ConversationBubbleKind>()
        let unique = examples.filter { seen.insert($0.1).inserted }
        for scheme in [ColorScheme.light, .dark] {
            let host = NSHostingView(
                rootView:
                    VStack(alignment: .leading, spacing: 12) {
                        Text("Pioneer Square · Conversation activity").font(.headline)
                        ForEach(unique.indices, id: \.self) { index in
                            let row = unique[index].0
                            ConversationBubble(row: row, mine: row.message.fromAgent == "user")
                        }
                    }
                    .padding().frame(width: 420)
                    .background(Color("WorkshopCanvas"))
                    .environment(\.colorScheme, scheme))
            host.frame.size = host.fittingSize
            host.layoutSubtreeIfNeeded()
            let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds)!
            host.cacheDisplay(in: host.bounds, to: bitmap)
            let data = bitmap.representation(using: .png, properties: [:])!
            precondition(data.count > 1000)
            try data.write(
                to: URL(fileURLWithPath: directory)
                    .appendingPathComponent(
                        "conversation-bubbles-\(scheme == .dark ? "dark" : "light").png"))
        }
    }
}
