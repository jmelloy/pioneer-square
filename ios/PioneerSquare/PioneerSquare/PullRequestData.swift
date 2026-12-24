import Foundation
import Observation

struct PullRequest: Decodable {
    struct File: Decodable, Identifiable {
        let path: String
        let previousPath: String?
        let status: String
        let additions: Int
        let deletions: Int
        var id: String { path }
    }

    struct Check: Decodable {
        let name: String
        let state: String
        let url: String?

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

    struct Checks: Decodable {
        let items: [Check]
        /// Sources the server could not read. Their absence is not a passing result.
        let unavailable: [String]
        let truncated: Bool
    }

    let repo: String
    let number: Int
    let title: String
    let state: String
    let url: URL
    let base: String
    let head: String
    let headSha: String
    let files: [File]
    let changedFiles: Int
    let filesTruncated: Bool
    let checks: Checks
}

struct PullRequestFile: Decodable {
    struct Comment: Decodable, Identifiable {
        let id: Int
        let author: String?
        let body: String
        let line: Int?
        let originalLine: Int?
        let side: String?
        let fileLevel: Bool
        let inReplyToId: Int?

        var location: String {
            if fileLevel { return "File comment" }
            let side = side == "LEFT" ? "old line" : "line"
            if let line { return "\(side.capitalized) \(line)" }
            if let originalLine { return "Outdated · \(side) \(originalLine)" }
            return "Outdated"
        }
    }

    let path: String
    let headSha: String
    let diffState: String
    let patch: String?
    let comments: [Comment]
    let commentsTruncated: Bool

    /// Why there is no diff, or why it is incomplete. A diff is never silently blank.
    var notice: String? {
        switch diffState {
        case "text": patch == nil ? "Diff unavailable." : nil
        case "truncated": "This diff is truncated. Open in GitHub to see the rest."
        case "too_large": "This diff is too large to show here. Open in GitHub to see it."
        case "binary": "Binary or empty file. There is no text diff."
        case "unchanged": "Renamed or copied without content changes."
        default: "Diff unavailable."
        }
    }
}

extension WorkspaceAPI {
    private func pullRequestURL(_ taskID: String) -> URL {
        base.appending(path: "tasks").appending(component: taskID).appending(path: "pull-request")
    }

    func pullRequest(_ taskID: String) async throws -> PullRequest {
        try await client.request(pullRequestURL(taskID), token: token)
    }

    func pullRequestFile(_ taskID: String, path: String, headSHA: String) async throws
        -> PullRequestFile
    {
        var url = URLComponents(
            url: pullRequestURL(taskID).appending(path: "file"), resolvingAgainstBaseURL: false)!
        url.queryItems = [
            URLQueryItem(name: "path", value: path),
            URLQueryItem(name: "head_sha", value: headSHA),
        ]
        // Servers read a literal plus as a space, and file names may contain one.
        url.percentEncodedQuery = url.percentEncodedQuery?.replacingOccurrences(
            of: "+", with: "%2B")
        return try await client.request(url.url!, token: token)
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
            guard current == revision, !Task.isCancelled else { return }
            value = result
        } catch {
            guard current == revision, !Task.isCancelled else { return }
            value = nil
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
