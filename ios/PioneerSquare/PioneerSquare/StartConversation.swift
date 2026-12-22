import SwiftUI

struct ConversationStarter: ViewModifier {
    let workspace: GuildWorkspace
    let guildName: String
    let inbox: Bool
    @State private var composing = false
    @State private var createdID: Int?
    @State private var destination: Int?

    func body(content: Content) -> some View {
        content
            .safeAreaInset(edge: .top) {
                if inbox && workspace.supportsInbox {
                    Button {
                        composing = true
                    } label: {
                        Label("Start conversation", systemImage: "square.and.pencil")
                            .frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.large)
                    .padding(.horizontal).padding(.vertical, 8)
                    .background(.bar, ignoresSafeAreaEdges: [])
                }
            }
            .toolbar {
                if !inbox && workspace.supportsInbox {
                    Button {
                        composing = true
                    } label: {
                        Label("Start conversation", systemImage: "square.and.pencil")
                    }
                }
            }
            .sheet(
                isPresented: $composing,
                onDismiss: {
                    destination = createdID
                    createdID = nil
                }
            ) {
                StartConversationDialog(workspace: workspace, guildName: guildName) { id in
                    createdID = id
                    composing = false
                }
            }
            .navigationDestination(item: $destination) { id in
                ThreadView(workspace: workspace, conversationID: id, task: nil)
            }
    }
}

private struct StartConversationDialog: View {
    let guildName: String
    let created: (Int) -> Void
    @State private var model: ThreadModel
    @FocusState private var focused: Bool
    @Environment(\.dismiss) private var dismiss

    init(workspace: GuildWorkspace, guildName: String, created: @escaping (Int) -> Void) {
        self.guildName = guildName
        self.created = created
        _model = State(
            initialValue: ThreadModel(workspace: workspace, conversationID: nil, task: nil))
    }

    var body: some View {
        NavigationStack {
            Form {
                LabeledContent("Guild", value: guildName)
                Section("First message") {
                    TextField("Ask the Foreman…", text: $model.draft, axis: .vertical)
                        .lineLimit(3...10).focused($focused)
                }
                Section {
                    TextField("Conversation name (optional)", text: $model.name)
                    if !model.nameValid {
                        Text("Use 48 characters or fewer for the name.").foregroundStyle(.red)
                    }
                } footer: {
                    Text("Leave the name blank to use your first message.")
                }
                if let error = model.sendError { Text(error).foregroundStyle(.red) }
            }
            .formStyle(.grouped)
            .disabled(model.sending)
            .navigationTitle("Start conversation")
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }.disabled(model.sending)
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button(model.sending ? "Sending…" : "Send") {
                        Task { await model.send() }
                    }
                    .keyboardShortcut(.return, modifiers: .command)
                    .disabled(!model.canSend)
                }
            }
        }
        .interactiveDismissDisabled(model.sending)
        .onAppear { focused = true }
        .onChange(of: model.id) { _, id in
            if let id { created(id) }
        }
        #if os(macOS)
            .frame(minWidth: 440, minHeight: 360)
        #endif
    }
}
