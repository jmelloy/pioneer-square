import SwiftUI

extension Run {
    var statusLabel: String {
        section?.rawValue ?? state.replacingOccurrences(of: "-", with: " ").capitalized
    }

    var symbol: String {
        switch section {
        case .question: "questionmark.bubble.fill"
        case .failure: "exclamationmark.triangle.fill"
        case .review: "eye.fill"
        case .completed: "checkmark.circle.fill"
        case nil: "gearshape.2"
        }
    }

    var tint: Color {
        switch section {
        case .question: .orange
        case .failure: .red
        case .review: .indigo
        case .completed: .green
        case nil: .blue
        }
    }
}

struct RunsView: View {
    let workspace: GuildWorkspace
    let inbox: Bool

    var body: some View {
        List {
            if inbox && !workspace.supportsInbox {
                ContentUnavailableView {
                    Label("Inbox needs a server update", systemImage: "tray")
                } description: {
                    Text(
                        "Work and existing conversations are available. Refresh after the server updates."
                    )
                } actions: {
                    Button("Refresh") { Task { await workspace.refresh() } }
                }
            } else if inbox {
                ForEach(Run.Inbox.allCases, id: \.self) { category in
                    let items = workspace.runs.filter { $0.section == category }
                    if !items.isEmpty {
                        Section(category.rawValue) { rows(items) }
                    }
                }
                if !workspace.runs.contains(where: { $0.section != nil }) {
                    ContentUnavailableView(
                        "All caught up", systemImage: "tray",
                        description: Text("Questions and results will appear here."))
                }
            } else {
                Section("Active workers") {
                    if workspace.workers.isEmpty {
                        Text("No workers online").foregroundStyle(.secondary)
                    }
                    ForEach(workspace.workers.keys.sorted(), id: \.self) { id in
                        Label(workspace.workers[id] ?? id, systemImage: "cpu")
                    }
                }
                Section("Active tasks") {
                    let active = workspace.runs.filter { $0.finishedAt == nil }
                    if active.isEmpty { Text("No active tasks").foregroundStyle(.secondary) }
                    rows(active)
                }
            }
        }
        .refreshable { await workspace.refresh() }
        .navigationDestination(for: String.self) { taskID in
            RunDetail(workspace: workspace, taskID: taskID)
        }
    }

    private func rows(_ runs: [Run]) -> some View {
        ForEach(runs) { run in
            NavigationLink(value: run.id) {
                HStack(alignment: .top, spacing: 12) {
                    Image(systemName: run.symbol).foregroundStyle(run.tint).accessibilityHidden(
                        true)
                    VStack(alignment: .leading, spacing: 5) {
                        Text(run.title).font(.headline).lineLimit(2)
                        if let question = run.question { Text(question).lineLimit(3) }
                        if let repo = run.issueRepo {
                            Text(repo).font(.subheadline).foregroundStyle(.secondary)
                        }
                        if !inbox {
                            Text(run.statusLabel).font(.subheadline).foregroundStyle(.secondary)
                        }
                    }
                }
                .padding(.vertical, 5)
                .accessibilityElement(children: .combine)
            }
        }
    }
}

struct RunDetail: View {
    let workspace: GuildWorkspace
    let taskID: String
    var fromAlert = false
    @State private var expanded = false

    private var currentRun: Run? {
        if fromAlert { return workspace.alertRun?.id == taskID ? workspace.alertRun : nil }
        return workspace.runs.first(where: { $0.id == taskID })
    }

    var body: some View {
        if let run = currentRun {
            List {
                Section {
                    Label(run.statusLabel, systemImage: run.symbol).foregroundStyle(run.tint)
                    Text(run.title).font(.title3.bold())
                    if run.title != run.description {
                        Text(run.description).textSelection(.enabled)
                    }
                    if let repo = run.issueRepo { LabeledContent("Repository", value: repo) }
                    if let id = run.workerId {
                        LabeledContent("Worker", value: workspace.workers[id] ?? id)
                    }
                }
                Section {
                    if let question = run.question { Text(question).textSelection(.enabled) }
                    if run.conversationId != nil || run.canStartConversation == true {
                        NavigationLink(
                            run.conversationId == nil
                                ? "Start conversation about this task" : "Open conversation"
                        ) {
                            ThreadView(
                                workspace: workspace, conversationID: run.conversationId, task: run)
                        }
                    }
                    if let url = run.pullRequest {
                        Link(destination: url) {
                            Label("View pull request", systemImage: "arrow.up.right.square")
                        }
                    }
                } header: {
                    if run.question != nil { Text("Worker question") }
                }
                Section("Latest output") {
                    let live = workspace.liveOutput[taskID] ?? []
                    if let latest = live.last?.line ?? run.latestOutput {
                        Text(latest).font(.callout.monospaced()).textSelection(.enabled)
                    } else {
                        Text("No output yet").foregroundStyle(.secondary)
                    }
                    DisclosureGroup("Task logs", isExpanded: $expanded) {
                        if expanded {
                            LogHistory(workspace: workspace, taskID: taskID)
                        }
                    }
                }
            }
            .navigationTitle("Task")
            .refreshable { await workspace.refresh() }
        } else {
            ContentUnavailableView("Task unavailable", systemImage: "lock")
        }
    }
}

private struct LogHistory: View {
    let workspace: GuildWorkspace
    let taskID: String
    @State private var page: LogPage?
    @State private var cursors = [0]
    @State private var failed = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            let live = workspace.liveOutput[taskID] ?? []
            let tail = page?.unsaved(live) ?? live
            if !tail.isEmpty {
                Text("Live · most recent first").font(.caption).foregroundStyle(.secondary)
                Text(tail.reversed().map(\.line).joined(separator: "\n"))
                    .font(.caption.monospaced()).textSelection(.enabled)
            }
            Text("Saved logs · page \(cursors.count)").font(.caption).foregroundStyle(.secondary)
            if let page {
                Text(
                    page.logs.isEmpty
                        ? "No saved logs" : page.logs.map(\.line).joined(separator: "\n")
                )
                .font(.caption.monospaced()).textSelection(.enabled)
            } else if failed {
                Button("Retry loading logs") { Task { await load() } }
            } else {
                ProgressView()
            }
            HStack {
                if cursors.count > 1 { Button("Previous") { cursors.removeLast() } }
                Spacer()
                if let cursor = page?.nextCursor { Button("Next") { cursors.append(cursor) } }
            }.buttonStyle(.borderless)
        }
        .task(id: [cursors.last ?? 0, workspace.syncRevision]) { await load() }
    }

    private func load() async {
        page = nil
        failed = false
        do {
            let result = try await workspace.api.logs(taskID: taskID, cursor: cursors.last ?? 0)
            if !Task.isCancelled { page = result }
        } catch { if !Task.isCancelled { failed = true } }
    }
}
