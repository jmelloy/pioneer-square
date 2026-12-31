import SwiftUI

struct ConversationContext: View {
    let model: ThreadModel
    @Environment(\.dismiss) private var dismiss
    @State private var editingCheckIn = false

    var body: some View {
        NavigationStack {
            Form {
                Section("Conversation") {
                    if let conversation = model.conversation {
                        LabeledContent("Name", value: conversation.title)
                        LabeledContent("ID", value: String(conversation.id))
                        LabeledContent(
                            "Status", value: conversation.status?.capitalized ?? "Unavailable")
                        LabeledContent("Owner", value: conversation.userId ?? "Shared conversation")
                    } else if let error = model.loadError {
                        Text(error)
                        Button("Retry conversation") { Task { await model.load() } }
                    } else {
                        ProgressView("Loading conversation")
                    }
                }
                if let id = model.id {
                    Section {
                        UsageDetails(
                            workspace: model.workspace, scope: .conversation(id), expanded: true
                        )
                        .id("\(model.workspace.id):\(id)")
                    } footer: {
                        Text(
                            "Reported usage for this conversation, not the size or remaining capacity of the model’s context window."
                        )
                    }
                }
                if let conversation = model.conversation {
                    Section("Foreman check-in") {
                        ConversationCheckInStatus(conversation: conversation)
                        if conversation.status == "active",
                            conversation.canEdit(user: model.workspace.userID)
                        {
                            Button("Manage Foreman check-in", systemImage: "calendar.badge.clock") {
                                editingCheckIn = true
                            }
                        }
                    }
                }
            }
            .navigationTitle("Conversation context")
            #if os(iOS)
                .navigationBarTitleDisplayMode(.inline)
            #endif
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
            .refreshable {
                await model.load()
                model.workspace.invalidateUsage()
            }
            .sheet(isPresented: $editingCheckIn) {
                if let conversation = model.conversation {
                    ConversationCheckInEditor(workspace: model.workspace, conversation: conversation)
                }
            }
        }
        .presentationDetents([.large])
    }
}
