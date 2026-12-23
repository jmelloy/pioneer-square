import SwiftUI

struct MarkdownText: View {
    let content: String
    var markdown = true

    var body: some View {
        Text(markdown ? Self.parse(content) : AttributedString(content))
            .textSelection(.enabled)
    }

    nonisolated static func parse(_ content: String) -> AttributedString {
        // Preserve output line breaks; SwiftUI Text does not lay out Markdown block intents.
        var parsed =
            (try? AttributedString(
                markdown: content,
                options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace)
            )) ?? AttributedString(content)
        for run in Array(parsed.runs) {
            if let link = run.link,
                !["http", "https", "mailto", "tel"].contains(link.scheme?.lowercased() ?? "")
            {
                parsed[run.range].link = nil
            }
        }
        return parsed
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
