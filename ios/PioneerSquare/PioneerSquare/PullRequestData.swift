import Foundation
import GeneratedAPI
import Observation

typealias PullRequest = Components.Schemas.PullRequestOut
typealias PullRequestFile = Components.Schemas.PullRequestFileOut

extension PullRequest {
    typealias File = Components.Schemas.PullRequestFileSummaryOut
    typealias Check = Components.Schemas.PullRequestCheckOut

    var link: URL? {
        guard let link = URL(string: url), link.scheme == "https" else { return nil }
        return link
    }
}

extension GeneratedAPI.Components.Schemas.PullRequestFileSummaryOut: Swift.Identifiable {
    public var id: String { path }
}

extension PullRequest.Check {
    enum Outcome { case passed, failed, waiting }
    var outcome: Outcome {
        switch state {
        case "success", "neutral", "skipped": .passed
        case "queued", "in_progress", "pending", "waiting", "requested": .waiting
        default: .failed
        }
    }
    var link: URL? {
        guard let url, let link = URL(string: url), link.scheme == "https" else { return nil }
        return link
    }
}

extension GeneratedAPI.Components.Schemas.PullRequestCommentOut: Swift.Identifiable {
    var location: String {
        if fileLevel { return "File comment" }
        let side = side == "LEFT" ? "old line" : "line"
        if let line { return "\(side.capitalized) \(line)" }
        if let originalLine { return "Outdated · \(side) \(originalLine)" }
        return "Outdated"
    }
}

extension PullRequestFile {
    /// Why there is no diff, or why it is incomplete. A diff is never silently blank.
    var notice: String? {
        switch diffState {
        case .text: patch == nil ? "Diff unavailable." : nil
        case .truncated: "This diff is truncated. Open in GitHub to see the rest."
        case .tooLarge: "This diff is too large to show here. Open in GitHub to see it."
        case .binary: "Binary or empty file. There is no text diff."
        case .unchanged: "Renamed or copied without content changes."
        case .unknown: "Diff unavailable."
        }
    }
}

extension WorkspaceAPI {
    func pullRequest(_ taskID: String) async throws -> PullRequest {
        try await client.generated(token: token) {
            try await $0.getPullRequest(path: .init(guildId: guild, taskId: taskID)).ok.body.json
        }
    }

    func pullRequestFile(_ taskID: String, path: String, headSHA: String) async throws
        -> PullRequestFile
    {
        try await client.generated(token: token) {
            try await $0.getPullRequestFile(
                path: .init(guildId: guild, taskId: taskID),
                query: .init(path: path, headSha: headSHA)).ok.body.json
        }
    }
}

/// Holds GitHub content only while the latest request for it succeeded.
@MainActor @Observable
final class ReviewModel<Value> {
    private(set) var value: Value?
    private(set) var failure: String?
    private(set) var headChanged = false
    private(set) var loading = false
    private var revision = 0

    func load(_ workspace: GuildWorkspace, fetch: () async throws -> Value) async {
        revision += 1
        let current = revision
        loading = true
        failure = nil
        headChanged = false
        defer { if current == revision { loading = false } }
        do {
            let result = try await fetch()
            guard current == revision else { return }
            value = Task.isCancelled ? nil : result
        } catch {
            guard current == revision else { return }
            value = nil
            guard !Task.isCancelled else { return }
            if let rejected = error as? PioneerClient.Rejected {
                failure = rejected.message
                headChanged =
                    rejected.code == "pull_head_changed" || rejected.code == "pull_file_missing"
            } else if error is PioneerClient.Unauthorized || error is PioneerClient.Unavailable {
                failure = "This pull request is unavailable."
                // Lets the workspace expire the session or drop a guild we no longer belong to.
                await workspace.refresh()
            } else {
                failure = "Couldn’t load from GitHub. Check your connection and try again."
            }
        }
    }
}
