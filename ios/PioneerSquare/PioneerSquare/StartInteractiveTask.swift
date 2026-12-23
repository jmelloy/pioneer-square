import SwiftUI

extension WorkspaceAPI {
    func startRun(agentID: String, body: [String: String]) async throws -> String {
        struct Receipt: Decodable {
            let status: String
            let taskId: String
        }
        let url = base.appending(path: "agents").appending(component: agentID).appending(
            path: "run")
        let receipt: Receipt = try await client.request(
            url, method: "POST", token: token, body: body)
        guard receipt.status == "started", !receipt.taskId.isEmpty else {
            throw URLError(.badServerResponse)
        }
        return receipt.taskId
    }
}

@MainActor @Observable
final class InteractiveTaskModel {
    enum Tool: String, CaseIterable { case claude, codex, pi }

    let workspace: GuildWorkspace
    var slot: GuildRoster.Slot?
    var tool = Tool.claude
    var model = ""
    var provider = ""
    var prompt = ""
    private(set) var starting = false
    private(set) var taskID: String?
    private(set) var error: String?
    private var previous: (agentID: String, fields: [String: String], requestID: String)?

    init(workspace: GuildWorkspace) {
        self.workspace = workspace
        slot = workspace.roster.freeSlots.first
    }

    var available: Bool {
        guard let slot else { return false }
        return workspace.roster.freeSlots.contains(slot)
    }

    var canStart: Bool {
        !starting && taskID == nil && available
            && !prompt.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    // A confirmed start must never be posted again, even if the Work refresh failed.
    var destination: String? {
        guard let taskID, workspace.runs.contains(where: { $0.id == taskID }) else { return nil }
        return taskID
    }

    func start() async {
        guard canStart, let slot else { return }
        starting = true
        error = nil
        defer { starting = false }
        do {
            let fresh = try await workspace.api.roster()
            try Task.checkCancellation()
            guard fresh.freeSlots.contains(slot), available else {
                error = "That agent is no longer free. Choose another agent."
                await workspace.refresh()
                return
            }
            var fields = [
                "tool": tool.rawValue,
                "prompt": prompt.trimmingCharacters(in: .whitespacesAndNewlines),
            ]
            let model = model.trimmingCharacters(in: .whitespacesAndNewlines)
            let provider = provider.trimmingCharacters(in: .whitespacesAndNewlines)
            if !model.isEmpty { fields["model"] = model }
            if tool == .pi && !provider.isEmpty { fields["provider"] = provider }
            if let previous, previous.agentID == slot.id, previous.fields == fields {
                fields["request_id"] = previous.requestID
            } else {
                let requestID = UUID().uuidString
                previous = (slot.id, fields, requestID)
                fields["request_id"] = requestID
            }
            taskID = try await workspace.api.startRun(agentID: slot.id, body: fields)
            prompt = ""
        } catch {
            guard !Task.isCancelled else { return }
            self.error =
                "Couldn’t confirm the start. Check Work and agent availability before trying again."
        }
        await workspace.refresh()
    }
}

struct StartInteractiveTask: View {
    @State private var draft: InteractiveTaskModel
    @State private var submission: Task<Void, Never>?
    @Environment(\.dismiss) private var dismiss
    let started: (String) -> Void

    init(workspace: GuildWorkspace, started: @escaping (String) -> Void) {
        _draft = State(initialValue: InteractiveTaskModel(workspace: workspace))
        self.started = started
    }

    var body: some View {
        NavigationStack {
            Form {
                if let id = draft.taskID {
                    Text("Task \(id) started. Refresh to open it.")
                } else if draft.workspace.roster.canStartInteractive != true {
                    Text("Starting interactive tasks is no longer available for this guild.")
                } else {
                    Section {
                        LabeledContent("Guild", value: draft.workspace.api.guild)
                        let slots = draft.workspace.roster.freeSlots
                        if slots.isEmpty {
                            Text("No free worker agents").foregroundStyle(.secondary)
                        } else {
                            Picker("Agent", selection: $draft.slot) {
                                if !draft.available { Text("Choose a free agent").tag(draft.slot) }
                                ForEach(slots) { slot in Text(slot.label).tag(slot) }
                            }
                        }
                        Picker("Tool", selection: $draft.tool) {
                            ForEach(InteractiveTaskModel.Tool.allCases, id: \.self) { tool in
                                Text(tool.rawValue.capitalized).tag(tool)
                            }
                        }
                        .onChange(of: draft.tool) { draft.model = "" }
                        Group {
                            TextField("Model (optional)", text: $draft.model)
                            if draft.tool == .pi {
                                TextField("Provider (optional)", text: $draft.provider)
                            }
                        }
                        .autocorrectionDisabled()
                        #if os(iOS)
                            .textInputAutocapitalization(.never)
                        #endif
                    }
                    Section("Prompt") {
                        TextField("What should the agent do?", text: $draft.prompt, axis: .vertical)
                            .lineLimit(3...10)
                    }
                    if let error = draft.error { Text(error).foregroundStyle(.red) }
                }
                Button("Refresh") { Task { await draft.workspace.refresh() } }
            }
            .formStyle(.grouped)
            .disabled(draft.starting)
            .navigationTitle("Start interactive task")
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button(draft.taskID == nil ? "Cancel" : "Close") { dismiss() }
                        .disabled(draft.starting)
                }
                if draft.workspace.roster.canStartInteractive == true && draft.taskID == nil {
                    ToolbarItem(placement: .confirmationAction) {
                        Button(draft.starting ? "Starting…" : "Start") {
                            submission = Task { await draft.start() }
                        }
                        .keyboardShortcut(.return, modifiers: .command)
                        .disabled(!draft.canStart)
                    }
                }
            }
        }
        .interactiveDismissDisabled(draft.starting)
        .onDisappear { submission?.cancel() }
        .onChange(of: draft.destination) { _, id in
            if let id { started(id) }
        }
        #if os(macOS)
            .frame(minWidth: 440, minHeight: 460)
        #endif
    }
}
