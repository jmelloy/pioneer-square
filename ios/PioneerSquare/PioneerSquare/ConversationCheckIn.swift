import SwiftUI

struct ConversationCheckInStatus: View {
    let conversation: Conversation

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text("Foreman check-in").font(.caption.bold())
            if let date = conversation.nextCheckDate {
                Text(date, format: .dateTime.year().month().day().hour().minute())
                TimelineView(.periodic(from: .now, by: 1)) { context in
                    if date > context.date {
                        Text("In \(Text(date, style: .relative))")
                    } else {
                        Text("Due now")
                    }
                }
                .font(.caption).foregroundStyle(.secondary)
            } else {
                Text("None scheduled").foregroundStyle(.secondary)
            }
        }
        .font(.callout)
        .accessibilityElement(children: .combine)
    }
}

struct ConversationCheckInEditor: View {
    let workspace: GuildWorkspace
    let conversation: Conversation
    @Environment(\.dismiss) private var dismiss
    @State private var date: Date
    @State private var saving = false
    @State private var failed = false

    init(workspace: GuildWorkspace, conversation: Conversation) {
        self.workspace = workspace
        self.conversation = conversation
        let scheduled = conversation.nextCheckDate.flatMap { $0 > .now ? $0 : nil }
        _date = State(initialValue: scheduled ?? .now.addingTimeInterval(3600))
    }

    var body: some View {
        NavigationStack {
            Form {
                ConversationCheckInStatus(conversation: conversation)
                DatePicker("Next check-in", selection: $date, in: Date.now...)
                Text("Uses your local time zone. This changes the schedule without sending a message.")
                    .font(.caption).foregroundStyle(.secondary)
                if conversation.nextCheckDate != nil {
                    Button("Cancel check-in", role: .destructive) { save(nil) }
                }
                if failed {
                    Text("Couldn’t update check-in. Check your access and connection, then try again.")
                        .foregroundStyle(.red)
                }
            }
            .disabled(saving)
            .navigationTitle("Foreman check-in")
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Close") { dismiss() }.disabled(saving)
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button(conversation.nextCheckDate == nil ? "Schedule" : "Replace") { save(date) }
                        .disabled(saving || date <= .now)
                }
            }
        }
        .interactiveDismissDisabled(saving)
    }

    private func save(_ next: Date?) {
        guard !saving, next.map({ $0 > .now }) ?? true else { return }
        saving = true
        failed = false
        Task {
            defer { saving = false }
            do {
                try await workspace.change(conversation, to: .checkIn(next))
                dismiss()
            } catch { failed = true }
        }
    }
}
