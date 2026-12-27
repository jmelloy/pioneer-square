import SwiftUI

struct PiToolCard: View {
    let tool: PiToolState
    @State private var expanded = false
    @State private var rawExpanded = false
    @State private var fullOutput = false

    private var tail: String {
        String(
            tool.outputText.components(separatedBy: "\n").suffix(40).joined(separator: "\n").suffix(
                8000))
    }

    var body: some View {
        DisclosureGroup(isExpanded: $expanded) {
            VStack(alignment: .leading, spacing: 8) {
                if let input = tool.call?.detail?.input {
                    DisclosureGroup("Input") {
                        Text(input.text).font(.caption.monospaced()).textSelection(.enabled)
                    }
                }
                Text(tool.priority >= 2 ? "Output" : "Live output").font(.caption.bold())
                if tool.outputText.isEmpty {
                    Text(tool.priority >= 2 ? "No text output." : "Waiting for output…")
                        .foregroundStyle(.secondary)
                } else {
                    ScrollView {
                        Text(fullOutput ? tool.outputText : tail)
                            .font(.callout.monospaced()).textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .frame(maxHeight: 280)
                    if tail != tool.outputText {
                        Button(fullOutput ? "Show output tail" : "Show full output") {
                            fullOutput.toggle()
                        }
                    }
                }
                DisclosureGroup(
                    tool.eventCount > tool.events.count
                        ? "Raw events (latest \(tool.events.count); earlier events omitted)"
                        : "Raw events (\(tool.events.count))",
                    isExpanded: $rawExpanded
                ) {
                    if rawExpanded {
                        ForEach(Array(tool.events.enumerated()), id: \.offset) { _, entry in
                            Text(entry.detail?.raw.text ?? entry.line)
                                .font(.caption.monospaced()).textSelection(.enabled)
                        }
                    }
                }
            }
            .padding(.vertical, 4)
        } label: {
            VStack(alignment: .leading, spacing: 3) {
                Text(tool.title).font(.callout.monospaced()).lineLimit(3)
                Text(tool.status).font(.caption).foregroundStyle(
                    tool.priority == 3 ? Color.red : .secondary)
            }
        }
        .accessibilityIdentifier("pi-tool-card")
    }
}

struct PiWidgetPanel: View {
    let widget: PiWidgetState
    @State private var rawExpanded = false

    private func nodes(_ node: PiSubagentSnapshot.Node, path: String, depth: Int = 0)
        -> [(id: String, node: PiSubagentSnapshot.Node, depth: Int)]
    {
        [(path, node, depth)]
            + node.children.enumerated().flatMap { index, child in
                nodes(child, path: path + "/\(index)", depth: depth + 1)
            }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if let snapshot = widget.snapshot {
                Text("Subagents · \(snapshot.runs.count) runs").font(.headline)
                if snapshot.omittedRuns > 0 || snapshot.omittedChildren > 0
                    || snapshot.byteLimitExceeded
                {
                    Text(
                        "Incomplete snapshot: \(snapshot.omittedRuns) runs and \(snapshot.omittedChildren) children omitted\(snapshot.byteLimitExceeded ? "; byte limit exceeded" : "")."
                    )
                    .font(.caption).foregroundStyle(.orange)
                }
                ForEach(Array(snapshot.runs.enumerated()), id: \.offset) { runIndex, run in
                    ForEach(nodes(run, path: String(runIndex)), id: \.id) { row in
                        VStack(alignment: .leading, spacing: 3) {
                            Text(row.node.label).font(.callout.bold())
                            Text(row.node.state).font(.caption).foregroundStyle(.secondary)
                            if let agent = row.node.agent, agent != row.node.label {
                                Text(agent).font(.caption)
                            }
                            if let activity = row.node.activityState {
                                Text(activity == "needs_attention" ? "Needs attention" : activity)
                                    .font(.caption).foregroundStyle(
                                        activity == "needs_attention" ? Color.orange : .secondary)
                            }
                            if let tool = row.node.currentTool {
                                Text("Tool: \(tool)").font(.caption.monospaced())
                            }
                            if !row.node.children.isEmpty {
                                Text(
                                    "\(row.node.children.filter { $0.state == "complete" }.count)/\(row.node.children.count) children complete"
                                )
                                .font(.caption)
                            }
                            if let progress = row.node.progressText {
                                Text(progress).font(.callout).textSelection(.enabled)
                            }
                        }
                        .padding(.leading, CGFloat(row.depth) * 14)
                    }
                }
            } else {
                Text(PiText.clean(widget.key)).font(.headline)
                Text(widget.lines.joined(separator: "\n")).font(.callout.monospaced())
                    .textSelection(
                        .enabled)
                if widget.truncated {
                    Text("Widget text truncated").font(.caption).foregroundStyle(.orange)
                }
            }
            DisclosureGroup("Latest widget event", isExpanded: $rawExpanded) {
                if rawExpanded {
                    Text(widget.entry.detail?.raw.text ?? widget.entry.line)
                        .font(.caption.monospaced()).textSelection(.enabled)
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityIdentifier("pi-subagent-widget")
    }
}

struct PiNativeStream: View {
    let state: PiStreamState
    let logs: [LogPage.Entry]
    var newestFirst = true

    var body: some View {
        ForEach(state.widgets) { widget in PiWidgetPanel(widget: widget) }
        ForEach(newestFirst ? Array(state.tools.reversed()) : state.tools) { tool in
            PiToolCard(tool: tool)
        }
        let plain = logs.filter { !PiStreamState.recognizes($0) }
        ForEach(Array((newestFirst ? Array(plain.reversed()) : plain).enumerated()), id: \.offset) {
            _, entry in
            MarkdownText(content: entry.line, markdown: entry.usesMarkdown)
                .font(.callout.monospaced())
        }
    }
}
