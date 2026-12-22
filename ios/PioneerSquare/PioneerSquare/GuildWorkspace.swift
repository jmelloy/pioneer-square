import Foundation
import Observation

@MainActor @Observable
final class GuildWorkspace: Identifiable {
    let id = UUID()
    let api: WorkspaceAPI
    let userID: String
    private(set) var runs: [Run] = []
    private(set) var supportsInbox = false
    private(set) var workers: [String: String] = [:]
    private(set) var conversations: [Conversation] = []
    private(set) var historyRevision: [Int: Int] = [:]
    private(set) var liveOutput: [String: [String]] = [:]
    private(set) var loading = true
    private(set) var error: String?
    private(set) var disconnected = false
    private var socket: URLSessionWebSocketTask?
    private var pending: Task<Void, Never>?
    private var refreshID = 0
    private var rosterDirty = true
    private let expired: () -> Void

    init(api: WorkspaceAPI, userID: String, expired: @escaping () -> Void) {
        self.api = api
        self.userID = userID
        self.expired = expired
    }

    func refresh(includeRoster: Bool = true) async {
        rosterDirty = rosterDirty || includeRoster
        refreshID += 1
        let current = refreshID
        do {
            async let tasks = api.runs()
            async let threads = api.conversations()
            // The roster endpoint also returns recent messages. Don't reload those for every task event.
            let names = rosterDirty ? try await api.roster().workers : workers
            let (newRuns, newThreads) = try await (tasks, threads)
            guard current == refreshID, !Task.isCancelled else { return }
            workers = names
            rosterDirty = false
            runs = newRuns.items
            supportsInbox = newRuns.supportsInbox
            let active = Set(runs.filter { $0.finishedAt == nil }.map(\.id))
            liveOutput = liveOutput.filter { active.contains($0.key) }
            conversations = newThreads
            error = nil
        } catch {
            guard current == refreshID, !Task.isCancelled else { return }
            if error is PioneerClient.Unauthorized {
                expired()
                return
            }
            if error is PioneerClient.Unavailable {
                runs = []
                conversations = []
                workers = [:]
                liveOutput = [:]
                stop()
            }
            self.error = "Couldn’t load this guild. Check the connection and your access."
        }
        loading = false
    }

    func start() async {
        guard socket == nil else { return }
        let expected = refreshID + 1
        await refresh()
        guard refreshID == expected, error == nil, !Task.isCancelled, socket == nil else { return }
        guard let channel = try? api.client.guildSocket(guild: api.guild, token: api.token) else {
            disconnected = true
            return
        }
        do {
            socket = channel
            disconnected = false
            channel.resume()
            try await withTaskCancellationHandler {
                while !Task.isCancelled {
                    let data: Data
                    switch try await channel.receive() {
                    case .string(let text): data = Data(text.utf8)
                    case .data(let bytes): data = bytes
                    @unknown default: continue
                    }
                    guard socket === channel else { return }
                    if let event = try? JSONDecoder().decode(GuildEvent.self, from: data) {
                        receive(event)
                    }
                }
            } onCancel: {
                channel.cancel(with: .goingAway, reason: nil)
            }
        } catch {
            if socket === channel { disconnected = true }
        }
        if socket === channel { stop() }
    }

    func stop() {
        refreshID += 1
        pending?.cancel()
        pending = nil
        socket?.cancel(with: .goingAway, reason: nil)
        socket = nil
    }

    func receive(_ event: GuildEvent) {
        if event.type == "terminal-output" {
            if let id = event.taskId, let line = event.line, runs.contains(where: { $0.id == id }) {
                liveOutput[id] = Array((liveOutput[id, default: []] + [line]).suffix(50))
            }
            return
        }
        if event.type == "agent-joined" || event.type == "worker-disconnect"
            || (event.type == "agent-state" && event.state == "offline")
        {
            rosterDirty = true
        } else if event.type != "chat" && event.type != "needs-input"
            && !event.type.hasPrefix("task-")
            && !event.type.hasPrefix("conversation-")
        {
            return
        }
        if event.type == "chat", let id = event.conversationId {
            historyRevision[id, default: 0] += 1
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
