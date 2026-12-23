import SwiftUI

struct MarkdownText: View {
    let content: String
    var markdown = true

    var body: some View {
        Text(markdown ? Self.parse(content) : AttributedString(content))
            .textSelection(.enabled)
    }

    static func parse(_ content: String) -> AttributedString {
        AttributedString(content)
    }
}

extension ChatLine {
    var usesMarkdown: Bool {
        role == nil && fromAgent != nil && fromAgent != "user" && fromAgent != "system"
    }
}

extension LogPage.Entry {
    var usesMarkdown: Bool {
        guard !line.isEmpty else { return false }
        if let type = detail?.toolType { return type == "assistant_message" }
        if ["▶", "✓", "✗", "  →"].contains(where: line.hasPrefix) { return false }
        if level == "worker" || level == "auth" { return false }
        if level == "claude" || level == "thinking" { return true }
        return !line.hasPrefix("[") || line.hasPrefix("[thinking]") || line.hasPrefix("[claude]")
    }
}
