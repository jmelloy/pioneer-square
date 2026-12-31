import SwiftUI

/// Metadata, not message text, determines task activity styling.
enum ConversationBubbleKind: String, CaseIterable {
    case user, foreman, agent, github, system, thinking, tool, result, error, worker, auth, widget

    init(row: PiConversationRow) {
        let message = row.message
        if row.tool?.priority == 3 || message.isError == true || message.detail?.isError == true {
            self = .error
        } else if row.tool != nil {
            self = .tool
        } else if row.widget != nil {
            self = .widget
        } else if let type = message.role ?? message.detail?.toolType {
            switch type {
            case "tool_use": self = .tool
            case "tool_result": self = .result
            case "thinking": self = .thinking
            case "assistant_message": self = .agent
            default: self = .system
            }
        } else if message.source == "worker" {
            switch message.level {
            case "thinking": self = .thinking
            case "auth": self = .auth
            case "claude": self = .agent
            default: self = .worker
            }
        } else {
            switch message.fromAgent {
            case "user": self = .user
            case "foreman": self = .foreman
            case "github": self = .github
            case "system", nil: self = .system
            default: self = .agent
            }
        }
    }

    var label: String {
        switch self {
        case .user: "Message"
        case .foreman: "Foreman"
        case .agent: "Assistant"
        case .github: "GitHub"
        case .system: "System"
        case .thinking: "Thinking"
        case .tool: "Tool call"
        case .result: "Tool result"
        case .error: "Tool failed"
        case .worker: "Worker status"
        case .auth: "Authentication"
        case .widget: "Subagents"
        }
    }

    var symbol: String {
        switch self {
        case .user: "person.fill"
        case .foreman: "hammer.fill"
        case .agent: "sparkles"
        case .github: "point.3.connected.trianglepath.dotted"
        case .system: "info.circle"
        case .thinking: "ellipsis.bubble"
        case .tool: "wrench.and.screwdriver"
        case .result: "checkmark.rectangle"
        case .error: "exclamationmark.triangle"
        case .worker: "gearshape"
        case .auth: "lock.shield"
        case .widget: "person.3"
        }
    }

    var color: Color {
        switch self {
        case .user, .tool, .thinking: .accentColor
        case .foreman, .agent, .worker, .widget: Color("WorkshopTeal")
        case .github, .auth: .blue
        case .result: .green
        case .error: .red
        case .system: .secondary
        }
    }
}

struct ConversationBubble: View {
    let row: PiConversationRow
    var mine = false
    @Environment(\.colorSchemeContrast) private var contrast
    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency

    var body: some View {
        let message = row.message
        let kind = ConversationBubbleKind(row: row)
        let shape = RoundedRectangle(cornerRadius: 12)
        VStack(alignment: .leading, spacing: 8) {
            ViewThatFits(in: .horizontal) {
                HStack(alignment: .firstTextBaseline, spacing: 12) {
                    author
                    Spacer(minLength: 0)
                    Label(kind.label, systemImage: kind.symbol)
                }
                VStack(alignment: .leading, spacing: 4) {
                    author
                    Label(kind.label, systemImage: kind.symbol)
                }
            }
            .font(.caption.bold())
            .foregroundStyle(.secondary)
            if let tool = row.tool {
                PiToolCard(tool: tool)
            } else if let widget = row.widget {
                PiWidgetPanel(widget: widget)
            } else if let role = message.role {
                DisclosureGroup(role.replacingOccurrences(of: "_", with: " ")) {
                    Text(message.content).font(.callout.monospaced()).textSelection(.enabled)
                }
            } else {
                MarkdownText(content: message.content, markdown: message.usesMarkdown)
            }
        }
        .padding(12)
        .padding(mine ? .trailing : .leading, 4)
        .background {
            shape.fill(Color("WorkshopCanvas"))
            if !reduceTransparency { shape.fill(kind.color.opacity(0.08)) }
        }
        .overlay {
            shape.strokeBorder(kind.color.opacity(contrast == .increased ? 1 : 0.45), lineWidth: 1)
        }
        .overlay(alignment: mine ? .trailing : .leading) {
            RoundedRectangle(cornerRadius: 2)
                .fill(kind.color).frame(width: 4).padding(.vertical, 12)
                .accessibilityHidden(true)
        }
        .frame(maxWidth: .infinity, alignment: mine ? .trailing : .leading)
    }

    private var author: some View {
        HStack(spacing: 6) {
            if row.message.fromAgent == "foreman" {
                Image(decorative: "Foreman").resizable().frame(width: 28, height: 28)
                    .clipShape(Circle())
            }
            Text(
                mine
                    ? "You"
                    : row.message.authorName ?? row.message.fromAgent?.capitalized ?? "System"
            )
        }
    }
}
