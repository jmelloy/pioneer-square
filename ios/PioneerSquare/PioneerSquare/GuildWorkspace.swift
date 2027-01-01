import Foundation
import Network
import Observation

enum Connectivity: Equatable {
    case background, offline
    case online(NWInterface.InterfaceType)
}

protocol GuildChannel: Sendable {
    func resume()
    func send(_ message: URLSessionWebSocketTask.Message) async throws
    func receive() async throws -> URLSessionWebSocketTask.Message
    func cancel(with: URLSessionWebSocketTask.CloseCode, reason: Data?)
}

extension URLSessionWebSocketTask: GuildChannel {}

@MainActor @Observable
final class GuildWorkspace: Identifiable {
    let id = UUID()
    let api: WorkspaceAPI
    let userID: String
    private(set) var runs: [Run] = []
    var unreadCount: Int { runs.count { $0.notificationId != nil } }

    func inboxItems(_ section: Run.Inbox) -> [Run] {
        runs.filter { $0.section == section }.sorted {
            ($0.timestamp(inbox: true) ?? .distantPast)
                > ($1.timestamp(inbox: true) ?? .distantPast)
        }
    }

    /// Unread results listed under an Inbox filter. `nil` means every section.
    func unreadResults(in filter: Run.Inbox?) -> [Run] {
        runs.filter {
            $0.notificationId != nil && $0.section != nil
                && (filter == nil || $0.section == filter)
        }
    }

    private(set) var alertRun: Run?
    var alertUnavailable = false

    private(set) var supportsInbox = false
    private(set) var roster = GuildRoster(agents: [], canStartInteractive: false)
    var workers: [String: String] { roster.workers }
    private(set) var conversations: [Conversation] = []
    var allConversations: [Conversation]?
    private(set) var conversationsRevision = 0
    var showAllConversations = false
    private let pinsKey: String
    private(set) var pinned: Set<Int>
    var visibleConversations: [Conversation] { ordered(conversations) }

    func ordered(_ items: [Conversation], includingArchived: Bool = false) -> [Conversation] {
        let visible =
            showAllConversations || includingArchived
            ? items : items.filter { $0.status == "active" }
        return visible.sorted { pinned.contains($0.id) && !pinned.contains($1.id) }
    }

    func togglePin(_ id: Int) {
        if !pinned.insert(id).inserted { pinned.remove(id) }
        UserDefaults.standard.set(Array(pinned), forKey: pinsKey)
    }

    func change(_ thread: Conversation, to change: WorkspaceAPI.ConversationChange) async throws {
        guard thread.canEdit(user: userID) else { throw PioneerClient.Unavailable() }
        if case .checkIn = change, thread.status != "active" {
            throw PioneerClient.Unavailable()
        }
        try await api.updateConversation(thread.id, change: change)
        await refresh(includeRoster: false)
    }

    private(set) var historyRevision: [Int: Int] = [:]
    private(set) var conversationDetailsRevision = 0
    private(set) var livePreviews: [Int: String] = [:]
    private(set) var liveOutput: [String: [LogPage.Entry]] = [:]
    private(set) var piStreams: [String: PiStreamState] = [:]

    func seedPiStream(taskID: String, logs: [LogPage.Entry]) {
        var state = PiStreamState.replay(logs, live: piStreams[taskID])
        state.limitLiveHistory()
        piStreams[taskID] = state
    }
    private(set) var syncRevision = 0
    private(set) var usageRevision = 0
    private(set) var loading = true
    private var refreshError: String?
    private var reconnecting = false
    var error: String? {
        if connectivity == .offline { return "Offline. Updates will resume when connected." }
        return reconnecting ? "Live updates paused. Reconnecting…" : refreshError
    }
    private var connectivity = Connectivity.background
    private var connection: Task<Void, Never>?
    private var pending: Task<Void, Never>?
    private var refreshID = 0
    private var refreshTask: Task<Void, Never>?
    private var refreshWaiters: [CheckedContinuation<Void, Never>] = []
    private var refreshQueued = false
    private var rosterDirty = true
    private var resyncPending = false
    private let expired: () -> Void
    private let makeChannel: () throws -> any GuildChannel

    init(
        api: WorkspaceAPI, userID: String, makeChannel: (() throws -> any GuildChannel)? = nil,
        expired: @escaping () -> Void
    ) {
        self.api = api
        self.userID = userID
        let key = "pinned.\(api.client.origin.absoluteString).\(userID).\(api.guild)"
        pinsKey = key
        pinned = Set(UserDefaults.standard.array(forKey: key) as? [Int] ?? [])
        self.expired = expired
        self.makeChannel =
            makeChannel ?? {
                try api.client.guildSocket(guild: api.guild, token: api.token)
            }
    }

    func showAlert(_ run: Run) {
        liveOutput[run.id] = nil
        piStreams[run.id] = nil
        alertUnavailable = false
        alertRun = run
    }

    func dismissAlert() { alertRun = nil }

    func discardAlert(_ tap: TaskAlert) {
        dismissAlert()
        guard tap.guild == api.guild else { return }
        runs.removeAll { $0.id == tap.task }
        liveOutput[tap.task] = nil
        piStreams[tap.task] = nil
    }

    func setConnectivity(_ value: Connectivity) {
        guard value != connectivity else { return }
        connectivity = value
        retry()
    }

    func retry() {
        stop()
        switch connectivity {
        case .background: return
        case .offline: loading = false
        case .online:
            reconnecting = !loading
            connection = Task { await listen() }
        }
    }

    func stop() {
        refreshID += 1
        refreshTask?.cancel()
        refreshTask = nil
        refreshQueued = false
        let waiters = refreshWaiters
        refreshWaiters = []
        for waiter in waiters { waiter.resume() }
        reconnecting = false
        pending?.cancel()
        pending = nil
        connection?.cancel()
        connection = nil
    }

    private func listen() async {
        var delay = 1
        while !Task.isCancelled {
            do {
                // Check membership before opening the socket. Subscribe before reading the
                // snapshot so changes made during the fetch are queued, not lost.
                let roster = try await api.roster()
                try Task.checkCancellation()
                self.roster = roster
                rosterDirty = false
                let channel = try makeChannel()
                try await withTaskCancellationHandler {
                    channel.resume()
                    defer { channel.cancel(with: .goingAway, reason: nil) }
                    try await channel.send(.string(#"{"type":"ping"}"#))
                    try Task.checkCancellation()
                    // A concurrent pull-to-refresh can supersede this request. The first
                    // accepted snapshot must still invalidate open history and log pages.
                    resyncPending = true
                    await refresh()
                    try Task.checkCancellation()
                    reconnecting = false
                    while !Task.isCancelled {
                        let data: Data
                        switch try await channel.receive() {
                        case .string(let text): data = Data(text.utf8)
                        case .data(let bytes): data = bytes
                        @unknown default: continue
                        }
                        try Task.checkCancellation()
                        delay = 1
                        if let event = try? JSONDecoder().decode(GuildEvent.self, from: data) {
                            receive(event)
                        }
                    }
                } onCancel: {
                    channel.cancel(with: .goingAway, reason: nil)
                }
            } catch {
                guard !Task.isCancelled else { return }
                if handleAccessError(error) { return }
                if loading && !rosterDirty { await refresh(includeRoster: false) }
                guard !Task.isCancelled else { return }
                loading = false
                reconnecting = true
                do { try await Task.sleep(for: .seconds(delay)) } catch { return }
                delay = min(delay * 2, 30)
            }
        }
    }

    private func handleAccessError(_ failure: Error) -> Bool {
        if failure is PioneerClient.Unauthorized {
            stop()
            expired()
            return true
        }
        guard failure is PioneerClient.Unavailable else { return false }
        stop()
        if alertRun != nil {
            dismissAlert()
            alertUnavailable = true
        }
        runs = []
        conversations = []
        allConversations = nil
        livePreviews = [:]
        conversationsRevision += 1
        conversationDetailsRevision += 1
        roster = GuildRoster(agents: [], canStartInteractive: false)
        liveOutput = [:]
        piStreams = [:]
        loading = false
        syncRevision = 0
        refreshError = "This guild is no longer available."
        return true
    }

    func markRead(_ run: Run) async throws {
        guard let id = run.notificationId else { return }
        do {
            try await api.markRead(taskID: run.id, notificationID: id)
            await refresh(includeRoster: false)
        } catch {
            if error is PioneerClient.Unauthorized { expired() }
            // Another device may already have reopened the task and replaced this result.
            if error is PioneerClient.Unavailable { await refresh() }
            throw error
        }
    }

    /// Reads exactly the results passed in, so anything arriving meanwhile stays unread.
    func markAllRead(_ runs: [Run]) async throws {
        let ids = runs.compactMap(\.notificationId)
        guard !ids.isEmpty else { return }
        do {
            try await api.markRead(notificationIDs: ids)
            await refresh(includeRoster: false)
        } catch {
            if error is PioneerClient.Unauthorized {
                expired()
            } else {
                // Some batches may have been saved before the failure.
                await refresh(includeRoster: error is PioneerClient.Unavailable)
            }
            throw error
        }
    }

    func refresh(includeRoster: Bool = true) async {
        guard !Task.isCancelled else { return }
        rosterDirty = rosterDirty || includeRoster
        refreshQueued = true
        await withCheckedContinuation { continuation in
            refreshWaiters.append(continuation)
            if refreshTask == nil { startRefresh() }
        }
    }

    private func startRefresh() {
        let current = refreshID
        refreshTask = Task {
            defer {
                if current == refreshID { refreshTask = nil }
            }
            while refreshQueued && !Task.isCancelled && current == refreshID {
                // Callers need this snapshot, not every later event-driven snapshot in the drain.
                let waiters = refreshWaiters
                refreshWaiters = []
                refreshQueued = false
                await loadSnapshot()
                for waiter in waiters { waiter.resume() }
            }
        }
    }

    private func loadSnapshot() async {
        let current = refreshID
        let history = historyRevision
        do {
            async let tasks = api.runs()
            async let threads = api.conversations(activeOnly: true)
            let newRoster = rosterDirty ? try await api.roster() : roster
            let (newRuns, newThreads) = try await (tasks, threads)
            if let id = alertRun?.id, current == refreshID {
                // A notification can point outside the Inbox window. Never fall back to a
                // guild-visible row when the owner-only lookup no longer succeeds.
                do {
                    let fresh = try await api.alertTask(id)
                    if current == refreshID && alertRun?.id == id { alertRun = fresh }
                } catch is PioneerClient.Unavailable {
                    if current == refreshID && alertRun?.id == id {
                        dismissAlert()
                        alertUnavailable = true
                    }
                }
            }
            guard current == refreshID, !Task.isCancelled else { return }
            roster = newRoster
            // A newer slot change may be waiting in the next batch or snapshot.
            if pending == nil && !refreshQueued { rosterDirty = false }
            runs = newRuns.items
            supportsInbox = newRuns.supportsInbox
            if resyncPending || conversations != newThreads {
                conversationsRevision += 1
            }
            if resyncPending {
                resyncPending = false
                livePreviews = [:]
                liveOutput = [:]
                piStreams = [:]
                syncRevision += 1
            } else {
                let active = Set(runs.filter(\.isActive).map(\.id))
                liveOutput = liveOutput.filter { active.contains($0.key) }
                piStreams = piStreams.filter { active.contains($0.key) }
            }
            // Keep replies received during this fetch; the snapshot replaces older previews.
            let listed = Set(newThreads.map(\.id))
            livePreviews = livePreviews.filter {
                !listed.contains($0.key) || history[$0.key] != historyRevision[$0.key]
            }
            if !loading {
                let previous = Dictionary(uniqueKeysWithValues: conversations.map { ($0.id, $0) })
                for thread in newThreads where previous[thread.id] != thread {
                    historyRevision[thread.id, default: 0] += 1
                }
                for thread in conversations where !listed.contains(thread.id) {
                    historyRevision[thread.id, default: 0] += 1
                }
            }
            conversations = newThreads
            usageRevision += 1
            refreshError = nil
        } catch {
            guard current == refreshID, !Task.isCancelled, !handleAccessError(error) else { return }
            refreshError = "Couldn’t refresh this guild."
        }
        loading = false
    }

    func invalidateUsage() { usageRevision += 1 }

    func receive(_ event: GuildEvent) {
        // Usage events invalidate stored totals; adding broadcasts would double-count replays.
        if event.type == "claude-usage" {
            usageRevision += 1
            return
        }
        if event.type == "terminal-output" {
            guard let id = event.taskId, let line = event.line,
                runs.contains(where: { $0.id == id })
            else { return }
            let entry = LogPage.Entry(
                line: line, timestamp: event.timestamp, level: event.level, detail: event.detail,
                agentId: event.agentId)
            var tail = liveOutput[id] ?? []
            if let key = entry.key, tail.contains(where: { $0.key == key }) { return }
            var state = piStreams[id] ?? PiStreamState()
            state.ingest(entry)
            state.limitLiveHistory()
            piStreams[id] = state
            tail.append(entry)
            liveOutput[id] = Array(tail.suffix(50))
            return
        }
        if event.type == "chat" {
            if let id = event.conversationId {
                historyRevision[id, default: 0] += 1
                if event.from == "foreman", event.role == nil, let content = event.content {
                    livePreviews[id] = String(content.unicodeScalars.prefix(200))
                }
            }
            // An owner's task reply can dismiss a question before its snapshot arrives.
            guard event.from == "user", event.userId == userID, event.taskId != nil else { return }
        }
        if event.type == "agent-state" || event.type == "agent-joined"
            || event.type == "worker-disconnect" || event.type == "worker-state"
        {
            // Activity changes also emit agent-state, without changing the slot.
            if event.type == "agent-state", !rosterDirty, let id = event.agentId,
                let agent = roster.agents.first(where: { $0.id == id }),
                agent.state == event.state, agent.currentTaskId == event.taskId
            {
                return
            }
            rosterDirty = true
        } else if event.type != "chat" && event.type != "needs-input"
            && !event.type.hasPrefix("task-") && !event.type.hasPrefix("conversation-")
        {
            return
        }
        // Archive-only changes are absent from the active snapshot.
        if event.type.hasPrefix("conversation-") {
            conversationsRevision += 1
            if let id = event.conversationId {
                historyRevision[id, default: 0] += 1
            } else {
                conversationDetailsRevision += 1
            }
        }
        // Slow snapshots coalesce invalidations into one trailing fetch, not overlapping requests.
        if refreshTask != nil {
            refreshQueued = true
            return
        }
        // Batch bursts of worker changes without delaying them indefinitely.
        guard pending == nil else { return }
        pending = Task {
            do { try await Task.sleep(for: .milliseconds(500)) } catch { return }
            pending = nil
            await refresh(includeRoster: false)
        }
    }
}
