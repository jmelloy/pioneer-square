import SwiftUI

struct BoilerRobot: View {
    var body: some View {
        Image(decorative: "Boiler").resizable().interpolation(.none).scaledToFit()
    }
}

extension Run {
    var statusLabel: String {
        if question != nil { return "Needs input" }
        if state == "done" { return "Completed" }
        return state.replacingOccurrences(of: "-", with: " ").capitalized
    }

    var symbol: String {
        if question != nil { return "questionmark.bubble.fill" }
        return switch state {
        case "failed", "error", "blocked": "exclamationmark.triangle.fill"
        case "awaiting-review": "eye.fill"
        case "done": "checkmark.circle.fill"
        default: "gearshape.2"
        }
    }

    var tint: Color {
        if question != nil { return .orange }
        return switch state {
        case "failed", "error", "blocked": .red
        case "awaiting-review": .indigo
        case "done": .green
        default: .accentColor
        }
    }
}

struct RunsView: View {
    let workspace: GuildWorkspace
    let inbox: Bool
    @Environment(\.dynamicTypeSize) private var typeSize
    @State private var readFailed = false
    @State private var markingRead: Set<Int> = []
    @State private var filter: Run.Inbox?
    @State private var startingTask = false
    @State private var startedID: String?
    @State private var destination: String?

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
                Section {
                    Picker("Show", selection: $filter) {
                        Text("All").tag(Run.Inbox?.none)
                        ForEach(Run.Inbox.allCases, id: \.self) { category in
                            Text(category.rawValue).tag(Run.Inbox?.some(category))
                        }
                    }
                    let unread = workspace.unreadResults(in: filter)
                    if !unread.isEmpty {
                        Button {
                            read(unread) { try await workspace.markAllRead(unread) }
                        } label: {
                            Label("Mark all as read", systemImage: "envelope.open")
                        }
                        .disabled(unread.allSatisfy { isMarking($0) })
                        .help("Mark the unread results shown here as read")
                    }
                }
                let sections = Run.Inbox.allCases.filter {
                    (filter == nil || filter == $0) && !workspace.inboxItems($0).isEmpty
                }
                ForEach(sections, id: \.self) { category in
                    Section(category.rawValue) { rows(workspace.inboxItems(category)) }
                }
                if sections.isEmpty {
                    ContentUnavailableView {
                        BoilerRobot().frame(height: 96)
                        Text("All caught up")
                    } description: {
                        Text(emptyInbox)
                    }
                }
            } else {
                if workspace.roster.canStartInteractive == true {
                    Button {
                        startingTask = true
                    } label: {
                        Label("Start interactive task", systemImage: "play.circle")
                    }
                }
                let online = workspace.roster.dashboard
                if online.isEmpty {
                    Section("Workers") {
                        Text("No workers online").foregroundStyle(.secondary)
                    }
                }
                ForEach(online) { worker in
                    WorkerDashboardSection(workspace: workspace, worker: worker)
                }
                Section("Active tasks") {
                    let active = workspace.runs.filter(\.isActive)
                    if active.isEmpty { Text("No active tasks").foregroundStyle(.secondary) }
                    rows(active)
                }
                let history = workspace.runs.filter { !$0.isActive }.sorted {
                    ($0.timestamp(inbox: false) ?? .distantPast)
                        > ($1.timestamp(inbox: false) ?? .distantPast)
                }
                if !history.isEmpty {
                    Section("Recent history") { rows(history) }
                }
            }
        }
        .refreshable { await workspace.refresh() }
        .alert("Could not mark as read", isPresented: $readFailed) {
            Button("OK", role: .cancel) {}
        } message: {
            Text("Check your connection and try again.")
        }
        .sheet(
            isPresented: $startingTask,
            onDismiss: {
                destination = startedID
                startedID = nil
            }
        ) {
            StartInteractiveTask(workspace: workspace) { id in
                startedID = id
                startingTask = false
            }
        }
        .navigationDestination(item: $destination) { taskID in
            RunDetail(workspace: workspace, taskID: taskID)
        }
        .navigationDestination(for: String.self) { taskID in
            RunDetail(workspace: workspace, taskID: taskID)
        }
    }

    private var emptyInbox: String {
        switch filter {
        case nil: "No pending questions, reviews or unread notifications."
        case .question?: "No questions need your input."
        case .review?: "Nothing needs your review."
        case .notification?: "No unread notifications."
        }
    }

    private func isMarking(_ run: Run) -> Bool {
        run.notificationId.map(markingRead.contains) == true
    }

    private func read(
        _ runs: [Run],
        using action: @escaping @MainActor () async throws -> Void
    ) {
        let ids = Set(runs.compactMap(\.notificationId))
        markingRead.formUnion(ids)
        Task {
            defer { markingRead.subtract(ids) }
            do { try await action() } catch { readFailed = true }
        }
    }

    private func markRead(_ run: Run) {
        read([run]) { try await workspace.markRead(run) }
    }

    private func rows(_ runs: [Run]) -> some View {
        ForEach(runs) { run in
            HStack {
                NavigationLink(value: run.id) {
                    HStack(alignment: .top, spacing: 12) {
                        Image(systemName: run.symbol).font(.system(size: 17)).foregroundStyle(
                            run.tint
                        )
                        .frame(width: 32, height: 32)
                        .background(
                            run.tint.opacity(0.12), in: RoundedRectangle(cornerRadius: 10)
                        )
                        .accessibilityHidden(true)
                        VStack(alignment: .leading, spacing: 5) {
                            Text(run.title).font(.headline).lineLimit(
                                typeSize.isAccessibilitySize ? nil : 2)
                            #if os(iOS)
                                if run.taskType == "interactive" {
                                    Label("Interactive session", systemImage: "terminal")
                                        .font(.caption).foregroundStyle(.secondary)
                                }
                            #endif
                            if let question = run.question { Text(question).lineLimit(3) }
                            if let repo = run.issueRepo {
                                Text(repo).font(.subheadline).foregroundStyle(.secondary)
                            }
                            if let date = run.timestamp(inbox: inbox) {
                                let age = date.formatted(
                                    .relative(presentation: .numeric, unitsStyle: .abbreviated))
                                Text("\(run.statusLabel) · \(age)").font(.caption).foregroundStyle(
                                    .secondary)
                            } else {
                                Text(run.statusLabel).font(.caption).foregroundStyle(.secondary)
                            }
                        }
                    }
                    .padding(.vertical, 5)
                    .accessibilityElement(children: .combine)
                }
                if inbox && run.notificationId != nil {
                    Button {
                        markRead(run)
                    } label: {
                        Label("Mark as read", systemImage: "envelope.open")
                            .frame(minWidth: 44, minHeight: 44)
                            .contentShape(Rectangle())
                    }
                    .labelStyle(.iconOnly)
                    .buttonStyle(.borderless)
                    .disabled(isMarking(run))
                    .help("Mark as read")
                    .accessibilityHint(run.title)
                }
            }
            // Swipe on touch devices; the row button and context menu cover iPad and Mac.
            .swipeActions(edge: .trailing) { readAction(run) }
            .contextMenu { readAction(run) }
        }
    }

    @ViewBuilder
    private func readAction(_ run: Run) -> some View {
        if inbox && run.notificationId != nil {
            Button {
                markRead(run)
            } label: {
                Label("Mark as read", systemImage: "envelope.open")
            }
            .tint(.accentColor)
            .disabled(isMarking(run))
        }
    }
}

private struct WorkerDashboardSection: View {
    let workspace: GuildWorkspace
    let worker: GuildRoster.DashboardWorker

    var body: some View {
        Section(worker.name) {
            HStack(alignment: .top) {
                BoilerRobot().frame(width: 36, height: 36).accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 4) {
                    Text(worker.id).font(.caption).foregroundStyle(.secondary)
                    Text("\(worker.state) · \(worker.capacity)")
                        .font(.subheadline)
                }
            }
            ForEach(worker.agents, id: \.id) { agent in
                VStack(alignment: .leading, spacing: 4) {
                    Text("\(agent.name ?? agent.id ?? "Slot") · \(agent.state.capitalized)")
                        .font(.subheadline)
                    if let id = agent.id {
                        Text(id).font(.caption).foregroundStyle(.secondary)
                    }
                    if let taskID = agent.currentTaskId {
                        assignment(taskID)
                    } else if agent.state != "idle" {
                        Text("Assignment unknown").font(.caption).foregroundStyle(.secondary)
                    }
                }
            }
            let liveTasks = Set(worker.agents.compactMap(\.currentTaskId))
            ForEach(
                workspace.runs.filter {
                    $0.isActive && $0.workerId == worker.id && !liveTasks.contains($0.id)
                }
            ) { run in
                VStack(alignment: .leading, spacing: 4) {
                    Text("Assigned task · live slot unknown").font(.caption)
                        .foregroundStyle(.secondary)
                    assignment(run.id)
                }
            }
        }
    }

    private func assignment(_ taskID: String) -> some View {
        let run = workspace.runs.first { $0.id == taskID }
        return VStack(alignment: .leading, spacing: 4) {
            NavigationLink(value: taskID) {
                Text(run?.title ?? taskID)
            }
            Text("Tool: \(reported(run?.tool)) · Model: \(reported(run?.model))")
                .font(.caption).foregroundStyle(.secondary)
        }
    }

    private func reported(_ value: String?) -> String {
        guard let value, !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return "Unknown"
        }
        return value
    }
}

struct RunDetail: View {
    let workspace: GuildWorkspace
    let taskID: String
    var fromAlert = false
    @State private var expanded = false
    @State private var controls = RunControls()
    @State private var outputLogs: [LogPage.Entry]?
    @State private var outputFailed = false

    private var currentRun: Run? {
        workspace.currentRun(taskID, fromAlert: fromAlert)
    }

    var body: some View {
        if let run = currentRun {
            List {
                Section {
                    Label(run.statusLabel, systemImage: run.symbol).foregroundStyle(run.tint)
                    Text(run.title).font(.title3.bold())
                    NavigationLink {
                        TaskStream(
                            workspace: workspace, taskID: taskID, fromAlert: fromAlert,
                            controls: controls)
                    } label: {
                        Label(
                            run.taskType == "interactive" ? "Interactive session" : "Stream output",
                            systemImage: "terminal")
                    }
                    if run.title != run.description {
                        MarkdownText(content: run.description)
                    }
                    if let repo = run.issueRepo { LabeledContent("Repository", value: repo) }
                    if let id = run.workerId {
                        LabeledContent("Worker", value: workspace.roster.workerName(id))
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
                        NavigationLink {
                            PullRequestView(
                                workspace: workspace, taskID: taskID, fromAlert: fromAlert)
                        } label: {
                            Label("Review pull request", systemImage: "doc.text.magnifyingglass")
                        }
                        Link(destination: url) {
                            Label("Open in GitHub", systemImage: "arrow.up.right.square")
                        }
                    }
                } header: {
                    if run.question != nil { Text("Needs input") }
                }
                TaskButtons(workspace: workspace, run: run, controls: controls)
                Section {
                    UsageDetails(workspace: workspace, scope: .task(taskID))
                        .id("\(workspace.id):\(taskID)")
                }
                Section("Latest output") {
                    if outputFailed {
                        Button("Retry loading recent output") { Task { await loadOutput() } }
                    }
                    let live = (outputLogs ?? []) + (workspace.liveOutput[taskID] ?? [])
                    let stream =
                        workspace.piStreams[taskID] ?? PiStreamState.replay(outputLogs ?? [])
                    let hasState = !stream.tools.isEmpty || !stream.widgets.isEmpty
                    ForEach(stream.widgets) { widget in PiWidgetPanel(widget: widget) }
                    if let tool = stream.tools.last { PiToolCard(tool: tool) }
                    if let latest = live.last(where: { !PiStreamState.recognizes($0) })
                        ?? (hasState
                            ? nil
                            : run.latestOutput.map({
                                LogPage.Entry(line: $0, timestamp: nil)
                            }))
                    {
                        MarkdownText(content: latest.line, markdown: latest.usesMarkdown)
                            .font(.callout.monospaced())
                    } else if !hasState {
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
            .task(id: workspace.controlKey(for: run)) {
                await controls.load(workspace, run: run)
            }
            .task(id: "\(workspace.syncRevision):\(run.state)") { await loadOutput() }
            .refreshable {
                await workspace.refresh()
                if let currentRun {
                    async let actions: () = controls.load(workspace, run: currentRun)
                    async let output: () = loadOutput()
                    _ = await (actions, output)
                }
            }
        } else if controls.cancelled {
            ContentUnavailableView("Task cancelled", systemImage: "stop.circle")
        } else {
            ContentUnavailableView("Task unavailable", systemImage: "lock")
        }
    }

    private func loadOutput() async {
        outputFailed = false
        do {
            let page = try await workspace.api.logs(taskID: taskID, tail: true)
            if !Task.isCancelled {
                outputLogs = page.logs
                workspace.seedPiStream(taskID: taskID, logs: page.logs)
            }
        } catch {
            if !Task.isCancelled { outputFailed = true }
        }
    }
}

private struct LogHistory: View {
    let workspace: GuildWorkspace
    let taskID: String
    @State private var page: LogPage?
    @State private var cursors: [String?] = [nil]
    @State private var failed = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            let live = workspace.liveOutput[taskID] ?? []
            let tail = page?.unsaved(live) ?? live
            Text("Saved logs · page \(cursors.count), plus live output").font(.caption)
                .foregroundStyle(
                    .secondary)
            let entries = (page?.logs ?? []) + tail
            PiNativeStream(state: PiStreamState.replay(entries), logs: entries, newestFirst: false)
            if let page {
                if page.logs.isEmpty { Text("No saved logs").font(.caption.monospaced()) }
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
        .task(id: "\((cursors.last ?? nil) ?? ""):\(workspace.syncRevision)") { await load() }
    }

    private func load() async {
        page = nil
        failed = false
        do {
            let result = try await workspace.api.logs(taskID: taskID, cursor: cursors.last ?? nil)
            if !Task.isCancelled { page = result }
        } catch { if !Task.isCancelled { failed = true } }
    }
}
