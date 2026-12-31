import SwiftUI

enum RunAction: String, CaseIterable {
    case message, redirect, retry, followup, finalize, cancel

    var needsText: Bool { self == .message || self == .redirect || self == .followup }

    var title: String {
        switch self {
        case .message: "Send message"
        case .redirect: "Redirect"
        case .retry: "Retry task"
        case .followup: "Send follow-up"
        case .finalize: "Mark done"
        case .cancel: "Cancel task"
        }
    }
}

struct RunOptions: Decodable {
    let state: String
    let actions: [String]
}

extension WorkspaceAPI {
    private func actionsURL(_ id: String) -> URL {
        base.appending(path: "tasks").appending(component: id).appending(path: "actions")
    }

    func options(_ id: String) async throws -> RunOptions {
        try await client.request(actionsURL(id), token: token)
    }

    func submit(_ id: String, body: [String: String]) async throws {
        struct Receipt: Decodable {
            let taskId: String
            let status: String
        }
        let receipt: Receipt = try await client.request(
            actionsURL(id), method: "POST", token: token, body: body)
        guard receipt.taskId == id, !receipt.status.isEmpty else {
            throw URLError(.badServerResponse)
        }
    }
}

extension GuildWorkspace {
    func controlKey(for run: Run) -> [String] {
        // The worker can attach or disconnect without changing the task state.
        let agent = roster.agents.first { $0.currentTaskId == run.id }
        return [
            run.id, run.state, run.workerId ?? "", agent?.id ?? "", String(syncRevision),
            String(workers[run.workerId ?? ""] != nil), String(roster.canStartInteractive == true),
        ]
    }

    func currentRun(_ id: String, fromAlert: Bool = false) -> Run? {
        if alertRun?.id == id { return alertRun }
        return fromAlert ? nil : runs.first { $0.id == id }
    }
}

@MainActor @Observable
final class RunControls {
    var draft = ""
    private(set) var sending = false
    private(set) var loading = true
    private(set) var feedback: String?
    private(set) var unavailable = false
    private(set) var cancelled = false
    private var options: RunOptions?
    private var pending: [String: String]?
    private var revision = 0

    func actions(for run: Run) -> [RunAction] {
        guard let options, options.state == run.state else { return [] }
        return RunAction.allCases.filter { options.actions.contains($0.rawValue) }
    }

    func load(_ workspace: GuildWorkspace, run: Run) async {
        #if os(iOS)
            options = nil
            unavailable = false
        #endif
        revision += 1
        let current = revision
        loading = true
        defer { if current == revision { loading = false } }
        do {
            let result = try await workspace.api.options(run.id)
            guard current == revision, !Task.isCancelled else { return }
            options = result
            unavailable = result.state != run.state
        } catch {
            guard current == revision, !Task.isCancelled else { return }
            options = nil
            unavailable = true
        }
    }

    func send(_ action: RunAction, run: Run, workspace: GuildWorkspace) async {
        guard !sending else { return }
        let text = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !action.needsText || !text.isEmpty else { return }
        sending = true
        defer { sending = false }
        guard workspace.currentRun(run.id)?.state == run.state, actions(for: run).contains(action)
        else {
            feedback = "The task changed. Check its current status before trying again."
            await workspace.refresh()
            return
        }
        var body = ["action": action.rawValue, "state": run.state]
        if action.needsText || action == .retry { body["instructions"] = text }
        // An explicit retry of an unconfirmed submission must not dispatch it twice.
        if let pending, pending.filter({ $0.key != "request_id" }) == body {
            body = pending
        } else {
            body["request_id"] = UUID().uuidString
        }
        pending = body
        feedback = nil
        do {
            try await workspace.api.submit(run.id, body: body)
            pending = nil
            if action == .cancel { cancelled = true }
            if body["instructions"] != nil { draft = "" }
            feedback =
                action == .retry || action == .followup
                ? "Requested from the Foreman." : "Request accepted."
        } catch {
            feedback = "Couldn’t confirm this request. Check task output before trying again."
        }
        await workspace.refresh(includeRoster: false)
        if let fresh = workspace.currentRun(run.id) {
            await load(workspace, run: fresh)
        }
    }
}

struct TaskButtons: View {
    let workspace: GuildWorkspace
    let run: Run
    @Bindable var controls: RunControls
    @State private var confirmation: Run?

    var body: some View {
        let actions = controls.actions(for: run)
        let interactive = run.taskType == "interactive"
        #if os(iOS)
            let interactivePrompt =
                actions.contains(.redirect) ? "Instructions to resume…" : "Message the worker…"
        #else
            let interactivePrompt = "Message the worker…"
        #endif
        Section {
            if actions.contains(where: { $0.needsText || $0 == .retry }) || !controls.draft.isEmpty
            {
                TextField(
                    interactive
                        ? interactivePrompt
                        : actions.contains(.retry)
                            ? "Retry instructions (optional)" : "Instructions…",
                    text: $controls.draft, axis: .vertical
                )
                .lineLimit(2...6)
            }
            #if os(iOS)
                if controls.loading { ProgressView("Loading task controls") }
                if actions.isEmpty && !controls.unavailable && !controls.loading {
                    Text(
                        "No controls available. Availability depends on the task state, worker connection and your guild role."
                    )
                    .font(.callout).foregroundStyle(.secondary)
                }
            #endif
            ForEach(actions, id: \.self) { action in
                Button(role: action == .cancel ? .destructive : nil) {
                    if action == .cancel {
                        confirmation = run
                    } else {
                        Task { await controls.send(action, run: run, workspace: workspace) }
                    }
                } label: {
                    if interactive && action == .redirect {
                        Text("Resume session")
                    } else if interactive && action == .cancel {
                        Text("Close session")
                    } else {
                        Text(action.title)
                    }
                }
                #if os(iOS)
                    .frame(minHeight: 44)
                #endif
                .disabled(
                    action.needsText
                        && controls.draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
            if controls.sending { ProgressView() }
            if let feedback = controls.feedback { Text(feedback).font(.callout) }
            if controls.unavailable {
                Button("Refresh task controls") {
                    Task {
                        await workspace.refresh()
                        if let fresh = workspace.currentRun(run.id) {
                            await controls.load(workspace, run: fresh)
                        }
                    }
                }
            }
        } header: {
            #if os(iOS)
                if interactive { Text("Interactive session") }
            #endif
        } footer: {
            #if os(iOS)
                if actions.contains(.message) {
                    Text("Messages go directly to the worker, not the Foreman.")
                } else if actions.contains(.redirect) && interactive {
                    Text("Resume the session on its original worker with your instructions.")
                }
            #endif
            if actions.contains(.redirect) && !interactive {
                Text("Redirect interrupts the current run and resumes with your instructions.")
            }
        }
        .disabled(controls.sending)
        .alert(
            "Cancel \(confirmation?.title ?? run.title)?",
            isPresented: Binding(
                get: { confirmation != nil }, set: { if !$0 { confirmation = nil } }),
            presenting: confirmation
        ) { original in
            Button("Cancel task", role: .destructive) {
                Task { await controls.send(.cancel, run: original, workspace: workspace) }
            }
            Button("Keep task", role: .cancel) {}
        } message: { _ in
            Text(
                "This stops the worker’s current run or removes the queued task. Existing changes and pull requests won’t be undone."
            )
        }
    }
}
