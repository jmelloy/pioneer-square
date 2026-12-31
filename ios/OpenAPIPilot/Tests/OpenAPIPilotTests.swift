import Foundation
import Synchronization
import XCTest
@testable import HandwrittenApp
import GeneratedAPI

private final class FixtureServer: URLProtocol, @unchecked Sendable {
    static let response = Mutex((data: Data(), status: 200, contentType: "application/json"))
    static let requests = Mutex<[URLRequest]>([])
    static let failure = Mutex<URLError?>(nil)
    static let hold = Mutex(false)

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        var recorded = request
        if let stream = request.httpBodyStream {
            stream.open()
            defer { stream.close() }
            var data = Data()
            var buffer = [UInt8](repeating: 0, count: 4096)
            while stream.hasBytesAvailable {
                let count = stream.read(&buffer, maxLength: buffer.count)
                guard count > 0 else { break }
                data.append(contentsOf: buffer.prefix(count))
            }
            recorded.httpBody = data
        }
        Self.requests.withLock { $0.append(recorded) }
        if Self.hold.withLock({ $0 }) { return }
        if let failure = Self.failure.withLock({ $0 }) {
            client?.urlProtocol(self, didFailWithError: failure)
            return
        }
        let response = Self.response.withLock { $0 }
        client?.urlProtocol(
            self,
            didReceive: HTTPURLResponse(
                url: request.url!, statusCode: response.status, httpVersion: nil,
                headerFields: ["Content-Type": response.contentType])!,
            cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: response.data)
        client?.urlProtocolDidFinishLoading(self)
    }
}

@MainActor
final class OpenAPIPilotTests: XCTestCase {
    private func fixture(_ name: String) throws -> Data {
        try Data(contentsOf: XCTUnwrap(
            Bundle.module.url(forResource: name, withExtension: "json", subdirectory: "Fixtures")))
    }

    private func client(_ data: Data, status: Int = 200, contentType: String = "application/json") -> PioneerClient {
        FixtureServer.response.withLock { $0 = (data, status, contentType) }
        FixtureServer.requests.withLock { $0 = [] }
        FixtureServer.failure.withLock { $0 = nil }
        FixtureServer.hold.withLock { $0 = false }
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [FixtureServer.self]
        return PioneerClient(
            origin: URL(string: "https://example.invalid")!,
            session: URLSession(configuration: configuration))
    }

    private func request() throws -> URLRequest {
        try XCTUnwrap(FixtureServer.requests.withLock { $0.last })
    }

    func testGeneratedAccountIsTheAppModelAndUsesWireKeys() async throws {
        for name in ["account", "account-null"] {
            let data = try fixture(name)
            let account: Components.Schemas.AuthMeOut = try await client(data).account(token: "session")
            XCTAssertEqual(account.githubUserId, "12345")
            XCTAssertEqual(account.githubUsername, name == "account" ? "octocat" : nil)
            XCTAssertEqual(account.scope, name == "account" ? "repo read:user" : nil)
            XCTAssertEqual(try request().url?.path, "/auth/me")
            XCTAssertEqual(try request().value(forHTTPHeaderField: "Authorization"), "Bearer session")
        }
    }

    func testGeneratedConversationsPreserveExactTimestampStringsAndUIBehavior() async throws {
        let api = WorkspaceAPI(client: client(try fixture("conversations")), guild: "pilot", token: "session")
        let conversations: [Components.Schemas.ConversationOut] = try await api.conversations(query: "a+b & c", activeOnly: true)
        let query = URLComponents(url: try XCTUnwrap(request().url), resolvingAgainstBaseURL: false)?.queryItems
        XCTAssertEqual(query?.first { $0.name == "q" }?.value, "a+b & c")
        XCTAssertEqual(query?.first { $0.name == "status" }?.value, "active")
        XCTAssertEqual(conversations[0].nextCheckAt, "2027-01-02T03:04:05.654321+00:00")
        XCTAssertEqual(conversations[0].createdAt, "2026-12-22T10:30:00.123456+00:00")
        XCTAssertNotNil(conversations[0].nextCheckDate)
        XCTAssertEqual(conversations[0].status, "waiting-on-external-system")
        XCTAssertEqual(conversations[1].title, "Conversation #8")
        XCTAssertTrue(conversations[1].canEdit(user: "another-user"))
        XCTAssertEqual(conversations[0].linkedIssues?.first?.issueNumber, 1871)
        XCTAssertEqual(conversations[0].participants, ["octocat", "foreman"])
        let taskData = try JSONEncoder().encode(conversations[0].tasks)
        let tasks = try XCTUnwrap(JSONSerialization.jsonObject(with: taskData) as? [[String: Any]])
        let details = try XCTUnwrap(tasks.first?["details"] as? [String: Any])
        XCTAssertEqual(details["blocked"] as? Bool, true)
        XCTAssertEqual(details["attempt"] as? Int, 2)
        XCTAssertTrue(details["missing"] is NSNull)
        let encoded = try JSONEncoder().encode(conversations[0])
        let roundTrip = try JSONDecoder().decode(Components.Schemas.ConversationOut.self, from: encoded)
        XCTAssertEqual(roundTrip.createdAt, conversations[0].createdAt)
        XCTAssertEqual(roundTrip.nextCheckAt, conversations[0].nextCheckAt)
        XCTAssertEqual(roundTrip.tasks, conversations[0].tasks)
    }

    func testCheckInCancellationSendsExplicitNullThroughGeneratedClient() async throws {
        let rows = try XCTUnwrap(JSONSerialization.jsonObject(with: fixture("conversations")) as? [[String: Any]])
        let data = try JSONSerialization.data(withJSONObject: rows[0])
        let api = WorkspaceAPI(client: client(data), guild: "pilot", token: "session")
        try await api.updateConversation(7, change: .checkIn(nil))
        let sent = try request()
        XCTAssertEqual(sent.httpMethod, "PATCH")
        XCTAssertEqual(sent.url?.path, "/api/guilds/pilot/conversations/7/check-in")
        let body = try XCTUnwrap(JSONSerialization.jsonObject(with: XCTUnwrap(sent.httpBody)) as? [String: Any])
        XCTAssertEqual(body.count, 1)
        XCTAssertTrue(body["next_check_at"] is NSNull)
    }

    func testWireDateVariantsRemainByteForByteStrings() throws {
        for timestamp in ["2026-12-22T10:30:00Z", "2026-12-22T10:30:00.123456789+00:00", "2026-12-22T11:30:00.123456+01:00"] {
            let value = RequiredCheckInUpdate(nextCheckAt: timestamp)
            let encoded = try JSONEncoder().encode(value)
            XCTAssertEqual(try JSONDecoder().decode(RequiredCheckInUpdate.self, from: encoded).nextCheckAt, timestamp)
        }
    }

    func testEveryWireStringEnumHasAnUnknownCaseAndRoundTripsIt() throws {
        func check<T: Codable & Equatable & RawRepresentable & Sendable>(
            _ type: T.Type, unknown: T
        ) throws where T.RawValue == String {
            let value = try JSONDecoder().decode(T.self, from: Data("\"future-server-value\"".utf8))
            XCTAssertEqual(value, unknown)
            XCTAssertEqual(value.rawValue, "future-server-value")
            XCTAssertEqual(try JSONEncoder().encode(value), Data("\"future-server-value\"".utf8))
        }
        try check(Components.Schemas.AgentRunStartedResponse.StatusPayload.self, unknown: .unknown("future-server-value"))
        try check(Components.Schemas.ConversationStatusUpdate.StatusPayload.self, unknown: .unknown("future-server-value"))
        try check(Components.Schemas.LogoutOut.StatusPayload.self, unknown: .unknown("future-server-value"))
        try check(Components.Schemas.UsageContribution.SourcePayload.self, unknown: .unknown("future-server-value"))
        try check(Components.Schemas.UsageSummary.CurrencyPayload.self, unknown: .unknown("future-server-value"))
        try check(Components.Schemas.PullRequestFileOut.DiffStatePayload.self, unknown: .unknown("future-server-value"))
        try check(Components.Schemas.TaskActionCreate.ActionPayload.self, unknown: .unknown("future-server-value"))
        try check(Components.Schemas.TaskActionResponse.StatusPayload.self, unknown: .unknown("future-server-value"))
        try check(Components.Schemas.TaskActionsResponse.ActionsPayloadPayload.self, unknown: .unknown("future-server-value"))
        try check(Components.Schemas.TaskNotificationReadResponse.StatusPayload.self, unknown: .unknown("future-server-value"))
        XCTAssertEqual(try JSONDecoder().decode(
            Components.Schemas.UsageContribution.SourcePayload.self, from: Data("\"worker\"".utf8)), .worker)
    }

    func testUnknownUsageValuesLoadThroughTheGeneratedClient() async throws {
        let data = Data(#"{"currency":"EUR","input_tokens":1,"output_tokens":2,"cache_read_tokens":0,"cache_write_tokens":0,"estimated_cost":0.2,"known_cost":0.2,"pricing_complete":true,"usage_complete":true,"contributions":[{"id":"x","source":"future-provider","task_id":null,"session_id":null,"model":null,"input_tokens":1,"output_tokens":2,"cache_read_tokens":0,"cache_write_tokens":0,"estimated_cost":0.2,"pricing_complete":true,"usage_complete":true}]}"#.utf8)
        let api = WorkspaceAPI(client: client(data), guild: "pilot", token: "session")
        let summary = try await api.usage(.task("t-1"))
        XCTAssertEqual(summary.currency, .unknown("EUR"))
        XCTAssertEqual(summary.currencyLabel, "EUR")
        XCTAssertEqual(summary.contributions[0].source, .unknown("future-provider"))
        XCTAssertEqual(summary.contributions[0].modelLabel, "Unknown model")
    }

    func testGeneratedCancellationKeepsTheUnderlyingErrorAndFinishesDiagnostics() async throws {
        NetworkDiagnostics.shared.clear()
        let client = client(Data())
        FixtureServer.hold.withLock { $0 = true }
        let task = Task { try await client.account(token: "session") }
        let deadline = ContinuousClock.now + .seconds(5)
        while FixtureServer.requests.withLock({ $0.isEmpty }), ContinuousClock.now < deadline {
            await Task.yield()
        }
        task.cancel()
        XCTAssertEqual(FixtureServer.requests.withLock { $0.count }, 1)
        do {
            _ = try await task.value
            XCTFail("Expected cancellation")
        } catch let error as URLError {
            XCTAssertEqual(error.code, .cancelled)
        }
        let call = try XCTUnwrap(NetworkDiagnostics.shared.calls.first)
        XCTAssertEqual(call.failure, "Cancelled")
        XCTAssertNotNil(call.duration)
    }

    func testGeneratedLostWriteResponseIsNotRetried() async throws {
        NetworkDiagnostics.shared.clear()
        let api = WorkspaceAPI(client: client(Data()), guild: "pilot", token: "session")
        FixtureServer.failure.withLock { $0 = URLError(.networkConnectionLost) }
        do {
            _ = try await api.startRun(agentID: "a-1", body: .init(
                prompt: "Run once", requestId: UUID().uuidString, tool: "pi"))
            XCTFail("Expected connection loss")
        } catch let error as URLError {
            XCTAssertEqual(error.code, .networkConnectionLost)
        }
        let sent = try request()
        XCTAssertEqual(sent.httpMethod, "POST")
        XCTAssertEqual(sent.url?.path, "/guilds/pilot/agents/a-1/run")
        XCTAssertEqual(FixtureServer.requests.withLock { $0.count }, 1)
        let call = try XCTUnwrap(NetworkDiagnostics.shared.calls.first)
        XCTAssertEqual(call.failure, "Network error (-1005)")
        XCTAssertNotNil(call.duration)
    }

    func testGeneratedErrorsKeepExistingMappingAndDiagnostics() async throws {
        for (status, contentType, text, failure) in [
            (401, "application/json", "{}", "Unauthorized"),
            (404, "application/json", "{}", "Unavailable"),
            (200, "text/html", "<html>fallback</html>", "Unexpected HTML"),
            (200, "application/json", "{}", "Invalid response"),
        ] {
            NetworkDiagnostics.shared.clear()
            do {
                _ = try await client(Data(text.utf8), status: status, contentType: contentType).account(token: "session")
                XCTFail("Expected failure")
            } catch {
                switch failure {
                case "Unauthorized": XCTAssertTrue(error is PioneerClient.Unauthorized)
                case "Unavailable": XCTAssertTrue(error is PioneerClient.Unavailable)
                case "Unexpected HTML": XCTAssertTrue(error is PioneerClient.HTMLResponse)
                default: XCTAssertTrue(error is DecodingError)
                }
            }
            let call = try XCTUnwrap(NetworkDiagnostics.shared.calls.first)
            XCTAssertEqual(call.status, status)
            XCTAssertEqual(call.failure, failure)
            XCTAssertNotNil(call.duration)
        }
    }
}
