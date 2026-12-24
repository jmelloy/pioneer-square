import SwiftUI

struct MarkdownText: View {
    let content: String
    var markdown = true

    var body: some View {
        if markdown {
            MarkdownBlocks(blocks: MarkdownBlock.parse(content))
                .textSelection(.enabled)
        } else {
            Text(content).textSelection(.enabled)
        }
    }

    nonisolated static func parse(_ content: String) -> AttributedString {
        // Inline syntax only; MarkdownBlock handles block layout. Preserves output line breaks.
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

private struct MarkdownBlocks: View {
    let blocks: [MarkdownBlock]

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            ForEach(Array(blocks.enumerated()), id: \.offset) { _, block in
                view(block)
            }
        }
    }

    @ViewBuilder private func view(_ block: MarkdownBlock) -> some View {
        switch block {
        case .paragraph(let text):
            inline(text)
        case .heading(let level, let text):
            inline(text)
                .font(level == 1 ? .title3.bold() : level == 2 ? .headline : .subheadline.bold())
                .accessibilityAddTraits(.isHeader)
        case .code(let code):
            ScrollView(.horizontal) {
                Text(code).font(.callout.monospaced()).padding(8)
            }
            .background(Color.secondary.opacity(0.12), in: RoundedRectangle(cornerRadius: 6))
        case .item(let marker, let depth, let text):
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text(marker)
                inline(text)
            }
            .padding(.leading, CGFloat(depth) * 16)
        case .quote(let blocks):
            MarkdownBlocks(blocks: blocks)
                .foregroundStyle(.secondary)
                .padding(.leading, 11)
                .overlay(alignment: .leading) {
                    Rectangle().fill(Color.secondary.opacity(0.5)).frame(width: 3)
                }
        case .table(let header, let columns, let rows):
            table(header: header, columns: columns, rows: rows)
        case .rule:
            Divider()
        }
    }

    /// Wide tables scroll sideways; long cells wrap.
    private func table(header: [String], columns: [MarkdownBlock.Column], rows: [[String]])
        -> some View
    {
        ScrollView(.horizontal) {
            Grid(alignment: .topLeading, horizontalSpacing: 16, verticalSpacing: 6) {
                GridRow {
                    ForEach(Array(header.enumerated()), id: \.offset) { index, text in
                        cell(text).bold()
                            .gridColumnAlignment(alignment(columns[index]))
                    }
                }
                ForEach(Array(rows.enumerated()), id: \.offset) { _, row in
                    Divider().gridCellUnsizedAxes(.horizontal)
                    GridRow {
                        ForEach(Array(row.enumerated()), id: \.offset) { _, text in
                            cell(text)
                        }
                    }
                }
            }
            .padding(8)
        }
        .overlay {
            RoundedRectangle(cornerRadius: 6).stroke(Color.secondary.opacity(0.3))
        }
    }

    private func cell(_ text: String) -> some View {
        CellWidth(limit: 240) { inline(text) }
    }

    private func alignment(_ column: MarkdownBlock.Column) -> HorizontalAlignment {
        switch column {
        case .leading: .leading
        case .center: .center
        case .trailing: .trailing
        }
    }

    private func inline(_ text: String) -> Text {
        Text(MarkdownText.parse(text))
    }
}

/// `frame(maxWidth:)` cannot wrap text inside a horizontal scroll view, which proposes no width.
private struct CellWidth: Layout {
    let limit: CGFloat

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let width = min(proposal.width ?? limit, limit)
        return subviews.first?.sizeThatFits(ProposedViewSize(width: width, height: nil)) ?? .zero
    }

    func placeSubviews(
        in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()
    ) {
        subviews.first?.place(at: bounds.origin, proposal: ProposedViewSize(bounds.size))
    }
}

extension ChatLine {
    var usesMarkdown: Bool {
        guard role == nil, let fromAgent, fromAgent != "user", fromAgent != "system" else {
            return false
        }
        // Worker activity carries log lines, so tool output stays plain as in Vue.
        guard source == "worker" else { return true }
        return LogPage.Entry(line: content, timestamp: nil, level: level, detail: detail)
            .usesMarkdown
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
