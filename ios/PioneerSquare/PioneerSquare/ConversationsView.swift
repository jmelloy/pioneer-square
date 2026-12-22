import SwiftUI

struct ConversationsView: View {
    @Bindable var workspace: GuildWorkspace

    var body: some View {
        let threads = workspace.visibleConversations
        List(threads) { thread in
            NavigationLink(value: thread.id) {
                VStack(alignment: .leading, spacing: 5) {
                    Text(thread.title).font(.headline).lineLimit(2)
                    if let preview = thread.preview {
                        Text(preview).font(.subheadline).foregroundStyle(.secondary).lineLimit(2)
                    }
                }
                .padding(.vertical, 5)
            }
        }
        .overlay {
            if workspace.conversations.isEmpty {
                ContentUnavailableView(
                    "No conversations", systemImage: "bubble.left.and.bubble.right",
                    description: Text(
                        workspace.supportsInbox
                            ? "Start a conversation with the Foreman using the compose button."
                            : "Starting a conversation requires a server update."))
            } else if threads.isEmpty {
                ContentUnavailableView(
                    "No active conversations", systemImage: "bubble.left.and.bubble.right",
                    description: Text("Select All to see archived and closed conversations."))
            }
        }
        .safeAreaInset(edge: .top) {
            Picker("Conversations", selection: $workspace.showAllConversations) {
                Text("Active").tag(false)
                Text("All").tag(true)
            }
            .pickerStyle(.segmented)
            .padding(.horizontal)
            .padding(.vertical, 8)
            .background(.bar)
        }
        .navigationDestination(for: Int.self) { id in
            ThreadView(workspace: workspace, conversationID: id, task: nil)
        }
        .toolbar {
            if workspace.supportsInbox {
                NavigationLink {
                    ThreadView(workspace: workspace, conversationID: nil, task: nil)
                } label: {
                    Label("New conversation", systemImage: "square.and.pencil")
                }
            }
        }
        .refreshable { await workspace.refresh() }
    }
}

@MainActor @Observable
final class ThreadModel {
    let workspace: GuildWorkspace
    let context: Run?
    private(set) var id: Int?
    private(set) var conversation: Conversation?
    private(set) var messages: [ChatLine] = []
    private(set) var hasEarlier = false
    private(set) var sending = false
    private(set) var loadingEarlier = false
    private(set) var loadError: String?
    private(set) var sendError: String?
    var draft = ""

    init(workspace: GuildWorkspace, conversationID: Int?, task: Run?) {
        self.workspace = workspace
        id = conversationID
        context = task
    }

    var canWrite: Bool {
        guard id != nil else { return true }
        guard let conversation else { return false }
        return conversation.userId == nil || conversation.userId == workspace.userID
    }

    var canSend: Bool {
        canWrite && !sending && !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    func load(earlier: Bool = false) async {
        guard let id else { return }
        if earlier {
            guard !loadingEarlier else { return }
            loadingEarlier = true
        }
        defer { if earlier { loadingEarlier = false } }
        do {
            if conversation == nil {
                conversation = try await workspace.api.conversation(id)
            }
            let page = try await workspace.api.history(
                id, before: earlier ? messages.first?.id : nil)
            try Task.checkCancellation()
            let seen = Set(messages.map(\.id))
            let added = page.filter { !seen.contains($0.id) }
            if earlier {
                hasEarlier = page.count == 100
                messages.insert(contentsOf: added, at: 0)
            } else if messages.isEmpty || (page.count == 100 && added.count == page.count) {
                // A whole page may have arrived during sleep. Keep older history reachable by cursor.
                hasEarlier = page.count == 100
                messages = page
            } else {
                messages += added
            }
            loadError = nil
        } catch {
            if Task.isCancelled { return }
            if error is PioneerClient.Unavailable || error is PioneerClient.Unauthorized {
                messages = []
                conversation = nil
                hasEarlier = false
                loadError = "Conversation unavailable. Check your access."
            } else {
                loadError = "Couldn’t load messages."
            }
        }
    }

    func send() async {
        guard canSend else { return }
        sending = true
        sendError = nil
        defer { sending = false }
        do {
            id = try await workspace.api.post(draft, to: id, taskID: context?.id)
            draft = ""
            await load()
            await workspace.refresh(includeRoster: false)
        } catch {
            sendError = "Couldn’t confirm delivery. Check the conversation before trying again."
        }
    }
}

struct ThreadView: View {
    @State private var model: ThreadModel

    init(workspace: GuildWorkspace, conversationID: Int?, task: Run?) {
        _model = State(
            initialValue: ThreadModel(
                workspace: workspace, conversationID: conversationID, task: task))
    }

    var body: some View {
        ScrollViewReader { scroll in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 16) {
                    if model.hasEarlier {
                        Button("Load earlier messages") { Task { await model.load(earlier: true) } }
                            .disabled(model.loadingEarlier)
                    }
                    if model.messages.isEmpty && model.id == nil {
                        Label(
                            "New conversation with the Foreman",
                            systemImage: "bubble.left.and.bubble.right"
                        )
                        .font(.headline)
                    }
                    ForEach(model.messages) { message in
                        messageView(message).id(message.id)
                    }
                    if let error = model.loadError {
                        Text(error)
                        Button("Retry") { Task { await model.load() } }
                    }
                }
                .padding()
            }
            .defaultScrollAnchor(.bottom, for: .initialOffset)
            .scrollDismissesKeyboard(.interactively)
            .refreshable { await model.load() }
            .onChange(of: model.messages.last?.id) { _, id in
                if let id { scroll.scrollTo(id, anchor: .bottom) }
            }
        }
        .navigationTitle(
            model.conversation?.title ?? (model.id == nil ? "New conversation" : "Conversation")
        )
        .safeAreaInset(edge: .bottom) { composer }
        .task(id: [
            model.workspace.syncRevision,
            model.id.flatMap { model.workspace.historyRevision[$0] } ?? 0,
        ]) {
            await model.load()
        }
    }

    private func messageView(_ message: ChatLine) -> some View {
        let mine = message.fromAgent == "user" && message.userId == model.workspace.userID
        return VStack(alignment: .leading, spacing: 4) {
            Text(mine ? "You" : message.authorName ?? message.fromAgent?.capitalized ?? "System")
                .font(.caption.bold()).foregroundStyle(.secondary)
            if let role = message.role {
                DisclosureGroup(role.replacingOccurrences(of: "_", with: " ")) {
                    Text(message.content).font(.callout.monospaced()).textSelection(.enabled)
                }
            } else {
                Text(message.content).textSelection(.enabled)
            }
        }
        .padding(12)
        .background(
            mine ? Color.accentColor.opacity(0.14) : Color.secondary.opacity(0.1),
            in: RoundedRectangle(cornerRadius: 14)
        )
        .frame(maxWidth: .infinity, alignment: mine ? .trailing : .leading)
    }

    @ViewBuilder private var composer: some View {
        if model.canWrite {
            VStack(alignment: .leading, spacing: 6) {
                if let run = model.context {
                    Label(run.title, systemImage: "hammer").font(.caption).lineLimit(2)
                    if let question = model.workspace.runs.first(where: { $0.id == run.id })?
                        .question
                    {
                        Text(question).font(.callout).lineLimit(3)
                    }
                }
                if let error = model.sendError { Text(error).font(.callout).foregroundStyle(.red) }
                HStack(alignment: .bottom) {
                    TextField("Message", text: $model.draft, axis: .vertical)
                        .accessibilityLabel("Message the Foreman")
                        .textFieldStyle(.roundedBorder).lineLimit(1...5)
                        .disabled(model.sending)
                    Button {
                        Task { await model.send() }
                    } label: {
                        Label("Send message", systemImage: "arrow.up.circle.fill")
                            .labelStyle(.iconOnly).font(.title).frame(minWidth: 44, minHeight: 44)
                    }
                    .keyboardShortcut(.return, modifiers: .command)
                    .disabled(!model.canSend)
                }
            }
            .padding(.horizontal).padding(.vertical, 8).background(.bar)
        } else if model.conversation != nil {
            Text("Only the conversation owner can reply.").padding()
        }
    }
}
