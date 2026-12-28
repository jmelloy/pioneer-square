import SwiftUI

struct ConversationsView: View {
    @Bindable var workspace: GuildWorkspace
    @State private var query = ""
    @State private var matches: [Conversation]?
    @State private var resultsFor: Search?
    @State private var searchFailed = false
    @State private var revision = 0
    @State private var renaming: Conversation?
    @State private var archiving: Conversation?
    @State private var name = ""
    @State private var saving = false
    @State private var saveFailed = false

    private struct Search: Equatable {
        let query: String
        let all: Bool
        let revision: Int
    }

    var body: some View {
        let term = query.trimmingCharacters(in: .whitespacesAndNewlines)
        let search = Search(query: term, all: workspace.showAllConversations, revision: revision)
        let usesSnapshot = term.isEmpty && !search.all
        let results = matches ?? (term.isEmpty && search.all ? workspace.allConversations : nil)
        let threads =
            usesSnapshot
            ? workspace.visibleConversations
            : workspace.ordered(results ?? [], includingArchived: !term.isEmpty)
        List(threads) { thread in
            HStack {
                NavigationLink(value: thread.id) {
                    VStack(alignment: .leading, spacing: 5) {
                        HStack {
                            if workspace.pinned.contains(thread.id) {
                                Image(systemName: "pin.fill").foregroundStyle(.tint)
                                    .accessibilityLabel("Pinned")
                            }
                            Text(thread.title).font(.headline).lineLimit(2)
                        }
                        if let status = thread.status, status != "active" {
                            Text(status.capitalized).font(.caption).foregroundStyle(.secondary)
                        }
                        if let preview = thread.preview {
                            Text(preview).font(.subheadline).foregroundStyle(.secondary).lineLimit(
                                2)
                        }
                    }
                    .padding(.vertical, 5)
                }
                actions(thread)
            }
        }
        .searchable(text: $query, prompt: "Search names and messages")
        .task(id: search) { await find(search) }
        .onChange(of: workspace.conversationsRevision) { revision += 1 }
        .overlay {
            if !usesSnapshot && searchFailed && results == nil {
                ContentUnavailableView {
                    Label(
                        term.isEmpty ? "Conversations unavailable" : "Search unavailable",
                        systemImage: "wifi.exclamationmark")
                } actions: {
                    Button("Retry") { revision += 1 }
                }
            } else if !usesSnapshot && results == nil {
                ProgressView(term.isEmpty ? "Loading conversations…" : "Searching…")
            } else if !term.isEmpty && threads.isEmpty {
                ContentUnavailableView.search(text: term)
            } else if threads.isEmpty && (search.all || workspace.conversations.isEmpty) {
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
            if !usesSnapshot && searchFailed && results != nil {
                HStack {
                    Text("Couldn’t refresh conversations.")
                    Button("Retry") { revision += 1 }
                }.font(.callout).padding()
            }
            Picker("Conversations", selection: $workspace.showAllConversations) {
                Text("Active").tag(false)
                Text("All").tag(true)
            }
            .pickerStyle(.segmented)
            .padding(.horizontal)
            .padding(.vertical, 8)
            .background(.bar, ignoresSafeAreaEdges: [])
        }
        .navigationDestination(for: Int.self) { id in
            ThreadView(workspace: workspace, conversationID: id, task: nil)
        }
        .alert(
            "Rename conversation",
            isPresented: Binding(
                get: { renaming != nil }, set: { if !$0 { renaming = nil } }
            ), presenting: renaming
        ) { thread in
            TextField("Conversation name", text: $name)
            Button("Cancel", role: .cancel) {}
            Button("Save") { apply(.rename(name), to: thread) }
                .disabled(
                    !(1...48).contains(Conversation.normalizedName(name).unicodeScalars.count))
        } message: { _ in
            Text("Use up to 48 characters.")
        }
        .confirmationDialog(
            "Archive conversation?",
            isPresented: Binding(
                get: { archiving != nil }, set: { if !$0 { archiving = nil } }
            ), titleVisibility: .visible, presenting: archiving
        ) { thread in
            Button("Archive") { apply(.archive, to: thread) }
        } message: { thread in
            Text(
                "Archiving “\(thread.title)” cancels any scheduled Foreman check-in. You can reopen it from All."
            )
        }
        .alert("Couldn’t update conversation", isPresented: $saveFailed) {
            Button("OK", role: .cancel) {}
        } message: {
            Text("Check your access and connection, then try again.")
        }
        .refreshable {
            await workspace.refresh()
            revision += 1
        }
    }

    private func actions(_ thread: Conversation) -> some View {
        Menu {
            let pinned = workspace.pinned.contains(thread.id)
            Button(pinned ? "Unpin" : "Pin", systemImage: pinned ? "pin.slash" : "pin") {
                workspace.togglePin(thread.id)
            }
            if thread.canEdit(user: workspace.userID) {
                Button("Rename", systemImage: "pencil") {
                    name = thread.name ?? ""
                    renaming = thread
                }
                if thread.status == "active" {
                    Button("Archive", systemImage: "archivebox") { archiving = thread }
                } else if thread.status == "archived" || thread.status == "closed" {
                    Button("Reopen", systemImage: "arrow.uturn.backward") {
                        apply(.reopen, to: thread)
                    }
                }
            }
        } label: {
            Image(systemName: "ellipsis.circle").frame(minWidth: 44, minHeight: 44)
        }
        .menuStyle(.borderlessButton)
        .accessibilityLabel("Actions for \(thread.title)")
        .disabled(saving)
    }

    private func apply(_ change: WorkspaceAPI.ConversationChange, to thread: Conversation) {
        guard !saving else { return }
        saving = true
        Task {
            defer { saving = false }
            do {
                try await workspace.change(thread, to: change)
                revision += 1
            } catch { saveFailed = true }
        }
    }

    private func find(_ search: Search) async {
        if resultsFor?.query != search.query || resultsFor?.all != search.all {
            matches = nil
        }
        resultsFor = search
        searchFailed = false
        guard search.all || !search.query.isEmpty else { return }
        do {
            if !search.query.isEmpty { try await Task.sleep(for: .milliseconds(300)) }
            let results = try await workspace.api.conversations(query: search.query)
            if !Task.isCancelled {
                matches = results
                if search.query.isEmpty { workspace.allConversations = results }
            }
        } catch {
            if !Task.isCancelled {
                if error is PioneerClient.Unavailable || error is PioneerClient.Unauthorized {
                    matches = nil
                    workspace.allConversations = nil
                }
                searchFailed = true
            }
        }
    }
}

@MainActor @Observable
final class ThreadModel {
    let workspace: GuildWorkspace
    let context: Run?
    private(set) var id: Int?
    private(set) var conversation: Conversation?
    private(set) var messages: [ChatLine] = []
    private(set) var rows: [PiConversationRow] = []
    private(set) var hasEarlier = true
    private var resumeSince: String?
    private var historyLoad: Task<Void, Never>?
    private(set) var sending = false
    private(set) var loadingEarlier = false
    private(set) var loadError: String?
    private(set) var sendError: String?
    var draft = ""
    var name = ""
    var nameValid: Bool { Conversation.normalizedName(name).unicodeScalars.count <= 48 }

    init(workspace: GuildWorkspace, conversationID: Int?, task: Run?) {
        self.workspace = workspace
        id = conversationID
        context = task
    }

    var canWrite: Bool {
        guard id != nil else { return true }
        guard let conversation else { return false }
        return conversation.canEdit(user: workspace.userID)
    }

    var canSend: Bool {
        canWrite && !sending && nameValid
            && !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    func load(earlier: Bool = false) async {
        guard id != nil else { return }
        if earlier {
            guard !loadingEarlier else { return }
            loadingEarlier = true
        }
        defer { if earlier { loadingEarlier = false } }
        // Derive each cursor after the previous load, never from overlapping snapshots.
        let previous = historyLoad
        let next = Task {
            await previous?.value
            if !Task.isCancelled { await loadPage(earlier: earlier) }
        }
        historyLoad = next
        await withTaskCancellationHandler {
            await next.value
        } onCancel: {
            next.cancel()
        }
    }

    private func loadPage(earlier: Bool) async {
        guard let id else { return }
        let cursor = earlier ? messages.first { !$0.isLog } : nil
        if earlier && (!hasEarlier || cursor == nil) { return }
        do {
            if !earlier || conversation == nil {
                conversation = try await workspace.api.conversation(id)
            }
            let since = earlier ? nil : resumeSince
            var page = try await workspace.api.history(
                id, since: since, before: cursor?.createdAt, beforeID: cursor?.id,
                limit: earlier ? 100 : nil)
            let hasPrevious = page.hasPrevious
            var fetched = page.messages
            // A bounded refresh can skip replies; fill the gap before advancing since.
            if since != nil {
                var before: ChatLine?
                while page.hasPrevious {
                    guard let oldest = page.oldestMessage, oldest.id != before?.id else {
                        throw URLError(.badServerResponse)
                    }
                    before = oldest
                    page = try await workspace.api.history(
                        id, since: since, before: oldest.createdAt, beforeID: oldest.id, limit: 100)
                    fetched += page.messages
                    try Task.checkCancellation()
                }
            }
            try Task.checkCancellation()
            messages = ChatLine.merged(messages, with: fetched)
            if earlier || since == nil { hasEarlier = hasPrevious }
            rows = PiConversationRow.project(messages, preserving: rows)
            if let latest = messages.last { resumeSince = latest.createdAt }
            loadError = nil
        } catch {
            if Task.isCancelled { return }
            if error is PioneerClient.Unavailable || error is PioneerClient.Unauthorized {
                messages = []
                rows = []
                conversation = nil
                resumeSince = nil
                hasEarlier = true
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
            let starting = id == nil && context == nil
            id = try await workspace.api.post(
                draft, to: id, taskID: context?.id,
                name: Conversation.normalizedName(name))
            draft = ""
            if !starting { await load() }
            await workspace.refresh(includeRoster: false)
        } catch {
            sendError = "Couldn’t confirm delivery. Check the conversation before trying again."
        }
    }
}

struct ThreadView: View {
    @State private var model: ThreadModel
    @State private var editingCheckIn = false

    init(workspace: GuildWorkspace, conversationID: Int?, task: Run?) {
        _model = State(
            initialValue: ThreadModel(
                workspace: workspace, conversationID: conversationID, task: task))
    }

    var body: some View {
        let rows = model.rows
        ScrollViewReader { scroll in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 16) {
                    if let id = model.id {
                        UsageDetails(workspace: model.workspace, scope: .conversation(id))
                            .id("\(model.workspace.id):\(id)")
                    }
                    if model.hasEarlier {
                        Button("Show more") { Task { await model.load(earlier: true) } }
                            .disabled(model.loadingEarlier)
                    }
                    if model.messages.isEmpty && model.id == nil {
                        Label(
                            "New conversation with the Foreman",
                            systemImage: "bubble.left.and.bubble.right"
                        )
                        .font(.headline)
                    }
                    ForEach(rows) { row in
                        messageView(row).id(row.id)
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
            .refreshable {
                await model.load()
                model.workspace.invalidateUsage()
            }
            .onChange(of: rows.last?.id) { _, id in
                if let id { scroll.scrollTo(id, anchor: .bottom) }
            }
        }
        .navigationTitle(
            model.conversation?.title ?? (model.id == nil ? "New conversation" : "Conversation")
        )
        .safeAreaInset(edge: .top) {
            if let conversation = model.conversation {
                HStack {
                    ConversationCheckInStatus(conversation: conversation)
                    Spacer()
                    if conversation.status == "active",
                        conversation.canEdit(user: model.workspace.userID)
                    {
                        Button("Manage", systemImage: "calendar.badge.clock") {
                            editingCheckIn = true
                        }
                        .accessibilityLabel("Manage Foreman check-in")
                    }
                }
                .padding().background(.bar)
            }
        }
        .safeAreaInset(edge: .bottom) { composer }
        .sheet(isPresented: $editingCheckIn) {
            if let conversation = model.conversation {
                ConversationCheckInEditor(workspace: model.workspace, conversation: conversation)
            }
        }
        .task(id: [
            model.workspace.syncRevision,
            model.workspace.conversationsRevision,
            model.id.flatMap { model.workspace.historyRevision[$0] } ?? 0,
        ]) {
            await model.load()
        }
    }

    private func messageView(_ row: PiConversationRow) -> some View {
        let message = row.message
        let mine = message.fromAgent == "user" && message.userId == model.workspace.userID
        return VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                if message.fromAgent == "foreman" {
                    Image(decorative: "Foreman").resizable().frame(width: 28, height: 28)
                        .clipShape(Circle())
                }
                Text(
                    mine ? "You" : message.authorName ?? message.fromAgent?.capitalized ?? "System"
                )
                .font(.caption.bold()).foregroundStyle(.secondary)
            }
            if let tool = row.tool {
                PiToolCard(tool: tool)
            } else if let widget = row.widget {
                PiWidgetPanel(widget: widget)
            } else if let role = message.role {
                DisclosureGroup(role.replacingOccurrences(of: "_", with: " ")) {
                    Text(message.content).font(.callout.monospaced()).textSelection(.enabled)
                }
            } else {
                MarkdownText(content: message.content, markdown: message.usesMarkdown)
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
