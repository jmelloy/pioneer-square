import Foundation
import Synchronization

private final class PullServer: URLProtocol, @unchecked Sendable {
    static let mode = Mutex("ok")
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        let url = request.url!
        precondition(request.httpMethod == "GET", "Review is read-only")
        precondition(request.value(forHTTPHeaderField: "Authorization") == "Bearer session")
        let mode = Self.mode.withLock { $0 }
        var status = 200
        let json: String
        switch url.path {
        case _ where mode == "limited":
            status = 429
            json = #"{"detail":{"code":"pull_rate_limited","message":"Try later."}}"#
        case "/guilds/a/tasks/t1/pull-request":
            json = #"""
                {"repo":"a/b","number":1,"title":"Change","state":"open",
                 "url":"https://github.com/a/b/pull/1","base":"main","head":"work",
                 "head_sha":"abc","changed_files":1,"files_truncated":false,
                 "files":[{"path":"c++/a b.swift","previous_path":null,"status":"modified",
                           "additions":1,"deletions":0}],
                 "checks":{"items":[{"name":"ci","state":"failure","url":"file:1"},
                                    {"name":"future","state":"future_state","url":null}],
                           "unavailable":["commit statuses"],"truncated":false}}
                """#
        case "/guilds/a/tasks/t1/pull-request/file":
            precondition(url.query?.contains("c%2B%2B") == true)
            precondition(url.query?.contains("+") == false)
            let query = URLComponents(url: url, resolvingAgainstBaseURL: false)!.queryItems!
            precondition(query.first { $0.name == "path" }?.value == "c++/a b.swift")
            precondition(query.first { $0.name == "head_sha" }?.value == "abc")
            if mode == "moved" {
                status = 409
                json = #"{"detail":{"code":"pull_head_changed","message":"New commits."}}"#
            } else {
                json = #"""
                    {"path":"c++/a b.swift","head_sha":"abc",
                     "diff_state":"\#(mode == "future" ? "future_diff" : "too_large")",
                     "status":"modified","additions":1,"deletions":0,"previous_path":null,
                     "patch":null,"comments_truncated":false,
                     "comments":[{"id":1,"author":null,"body":"Why?","line":null,
                                  "original_line":4,"side":"RIGHT","file_level":false,
                                  "in_reply_to_id":null}]}
                    """#
            }
        default:
            status = 500
            json = "{}"
        }
        let response = HTTPURLResponse(
            url: url, statusCode: status, httpVersion: nil,
            headerFields: ["Content-Type": "application/json"])!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data(json.utf8))
        client?.urlProtocolDidFinishLoading(self)
    }
}

@MainActor
func checkPullRequest() async throws {
    let config = URLSessionConfiguration.ephemeral
    config.protocolClasses = [PullServer.self]
    let api = WorkspaceAPI(
        client: PioneerClient(
            origin: URL(string: "https://example.invalid")!,
            session: URLSession(configuration: config)),
        guild: "a", token: "session")
    let workspace = GuildWorkspace(api: api, userID: "user") {
        fatalError("Unexpected session expiry")
    }
    let summary = ReviewModel<PullRequest>()
    let load = { await summary.load(workspace) { try await api.pullRequest("t1") } }
    await load()
    let pull = summary.value!
    precondition(pull.headSha == "abc" && pull.files.map(\.path) == ["c++/a b.swift"])
    precondition(pull.checks.items[0].outcome == .failed && pull.checks.items[0].link == nil)
    precondition(pull.checks.unavailable == ["commit statuses"])
    precondition(pull.checks.items[1].outcome == .failed, "Unknown checks must not pass")
    precondition(pull.link == URL(string: "https://github.com/a/b/pull/1"))
    var unsafePull = pull
    unsafePull.url = "javascript:alert(1)"
    precondition(unsafePull.link == nil)

    let file = ReviewModel<PullRequestFile>()
    let open = {
        await file.load(workspace) {
            try await api.pullRequestFile("t1", path: "c++/a b.swift", headSHA: "abc")
        }
    }
    await open()
    precondition(file.value?.notice != nil && file.value?.patch == nil)
    precondition(file.value?.comments[0].location == "Outdated · line 4")
    PullServer.mode.withLock { $0 = "future" }
    await open()
    precondition(file.value?.diffState == .unknown("future_diff"))
    precondition(file.value?.notice == "Diff unavailable.")
    var diff = file.value!
    for state: PullRequestFile.DiffStatePayload in [.text, .truncated, .tooLarge, .binary, .unchanged] {
        diff.diffState = state
        precondition(diff.notice != nil, "Missing diffs must always be explained")
    }
    diff.diffState = .text
    diff.patch = "+text"
    precondition(diff.notice == nil)
    PullServer.mode.withLock { $0 = "moved" }
    await open()
    precondition(file.value == nil && file.headChanged && file.failure == "New commits.")

    PullServer.mode.withLock { $0 = "limited" }
    await load()
    precondition(summary.value == nil && summary.failure == "Try later.", "No stale content")

    PullServer.mode.withLock { $0 = "ok" }
    await load()
    await Task {
        await summary.load(workspace) {
            withUnsafeCurrentTask { $0?.cancel() }
            throw CancellationError()
        }
    }.value
    precondition(summary.value == nil && !summary.loading, "Cancellation clears GitHub content")
    await load()
    await Task {
        await summary.load(workspace) {
            withUnsafeCurrentTask { $0?.cancel() }
            return pull
        }
    }.value
    precondition(summary.value == nil, "Cancelled success must not retain GitHub content")
}
