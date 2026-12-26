import SwiftUI

extension LogPage {
    func latest(with live: [Entry]) -> [Entry] {
        Array((logs + unsaved(live)).suffix(50))
    }
}

struct TaskStream: View {
    let workspace: GuildWorkspace
    let taskID: String
    let fromAlert: Bool
    @Bindable var controls: RunControls
    @State private var snapshot: LogPage?
    @State private var frozen: [LogPage.Entry]?
    @State private var failed = false

    private var run: Run? {
        workspace.currentRun(taskID, fromAlert: fromAlert)
    }

    private var lines: [LogPage.Entry] {
        let live = workspace.liveOutput[taskID] ?? []
        return snapshot?.latest(with: live) ?? live
    }

    var body: some View {
        if let run {
            List {
                Section {
                    if failed {
                        Button("Retry loading recent output") { Task { await load() } }
                    } else if snapshot == nil {
                        ProgressView()
                    }
                    let entries = frozen ?? lines
                    if entries.isEmpty && snapshot != nil {
                        Text("No output yet").foregroundStyle(.secondary)
                    }
                    ForEach(Array(entries.reversed().enumerated()), id: \.offset) { _, entry in
                        MarkdownText(content: entry.line, markdown: entry.usesMarkdown)
                            .font(.callout.monospaced())
                    }
                } header: {
                    Text(frozen == nil ? "Latest 50 lines · newest first" : "Display paused")
                }
            }
            .navigationTitle(run.title)
            .toolbar {
                Button(
                    frozen == nil ? "Pause display" : "Resume display",
                    systemImage: frozen == nil ? "pause.fill" : "play.fill"
                ) {
                    frozen = frozen == nil ? lines : nil
                }
            }
            .safeAreaInset(edge: .bottom) {
                if controls.actions(for: run).contains(.message) {
                    VStack(alignment: .leading) {
                        if let feedback = controls.feedback { Text(feedback).font(.caption) }
                        HStack {
                            TextField("Message the worker…", text: $controls.draft, axis: .vertical)
                                .lineLimit(1...5).textFieldStyle(.roundedBorder)
                            Button("Send message", systemImage: "arrow.up.circle.fill") {
                                Task {
                                    await controls.send(.message, run: run, workspace: workspace)
                                }
                            }
                            .labelStyle(.iconOnly).font(.title)
                            .disabled(
                                controls.draft.trimmingCharacters(in: .whitespacesAndNewlines)
                                    .isEmpty)
                        }
                    }
                    .disabled(controls.sending).padding().background(.bar)
                }
            }
            .task(id: "\(workspace.syncRevision):\(run.state)") { await load() }
            .task(id: workspace.controlKey(for: run)) { await controls.load(workspace, run: run) }
        } else {
            ContentUnavailableView("Task unavailable", systemImage: "lock")
        }
    }

    private func load() async {
        failed = false
        do {
            let page = try await workspace.api.logs(taskID: taskID, tail: true)
            if !Task.isCancelled { snapshot = page }
        } catch { if !Task.isCancelled { failed = true } }
    }
}
