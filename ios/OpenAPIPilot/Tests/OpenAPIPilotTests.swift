import Foundation
import Synchronization
import XCTest
@testable import HandwrittenApp
import PilotTypes

private final class FixtureServer: URLProtocol, @unchecked Sendable {
    static let response = Mutex((data: Data(), status: 200))
    static let requests = Mutex<[URLRequest]>([])

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        Self.requests.withLock { $0.append(request) }
        let response = Self.response.withLock { $0 }
        client?.urlProtocol(
            self,
            didReceive: HTTPURLResponse(
                url: request.url!, statusCode: response.status, httpVersion: nil,
                headerFields: ["Content-Type": "application/json"])!,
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

    private func client(_ data: Data, status: Int = 200) -> PioneerClient {
        FixtureServer.response.withLock { $0 = (data, status) }
        FixtureServer.requests.withLock { $0 = [] }
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [FixtureServer.self]
        return PioneerClient(
            origin: URL(string: "https://example.invalid")!,
            session: URLSession(configuration: configuration))
    }

    private func generatedDecoder() -> JSONDecoder {
        let decoder = JSONDecoder() // Generated CodingKeys already use the wire spelling.
        decoder.dateDecodingStrategy = .custom { decoder in
            let value = try decoder.singleValueContainer().decode(String.self)
            return try Date.ISO8601FormatStyle(includingFractionalSeconds: value.contains("."))
                .parse(value)
        }
        return decoder
    }

    private func checkRequest(path: String, query: String? = nil) throws {
        let request = try XCTUnwrap(FixtureServer.requests.withLock { $0.last })
        XCTAssertEqual(request.httpMethod, "GET")
        XCTAssertEqual(request.url?.path, path)
        XCTAssertEqual(request.url?.query, query)
        XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer session")
    }

    func testAccountParityThroughExistingURLSessionClient() async throws {
        XCTAssertEqual(Operations.getAccount.id, "getAccount")
        for name in ["account", "account-null"] {
            let data = try fixture(name)
            let generated = try generatedDecoder().decode(Components.Schemas.AuthMeOut.self, from: data)
            let handwritten = try await client(data).account(token: "session")
            XCTAssertEqual(generated.github_user_id, handwritten.githubUserId)
            XCTAssertEqual(generated.github_username, handwritten.githubUsername)
            XCTAssertEqual(generated.github_user_id, "12345")
            XCTAssertEqual(generated.github_username, name == "account" ? "octocat" : nil)
            XCTAssertEqual(generated.scope, name == "account" ? "repo read:user" : nil)
            try checkRequest(path: "/auth/me")
        }
    }

    func testConversationParityThroughExistingWorkspaceAPI() async throws {
        XCTAssertEqual(Operations.listConversations.id, "listConversations")
        let data = try fixture("conversations")
        let generated = try generatedDecoder().decode([Components.Schemas.ConversationOut].self, from: data)
        let api = WorkspaceAPI(client: client(data), guild: "pilot", token: "session")
        let handwritten = try await api.conversations(query: "pilot", activeOnly: true)
        try checkRequest(path: "/api/guilds/pilot/conversations", query: "q=pilot&status=active")
        XCTAssertEqual(generated.count, handwritten.count)
        for (wire, app) in zip(generated, handwritten) {
            XCTAssertEqual(wire.id, app.id)
            XCTAssertEqual(wire.user_id, app.userId)
            XCTAssertEqual(wire.name, app.name)
            XCTAssertEqual(wire.preview, app.preview)
            XCTAssertEqual(wire.status, app.status)
            XCTAssertEqual(wire.next_check_at, app.nextCheckDate)
        }
        XCTAssertEqual(generated[0].status, "waiting-on-external-system")
        XCTAssertEqual(handwritten[0].nextCheckAt, "2027-01-02T03:04:05.654321+00:00")
        XCTAssertNotNil(generated[0].next_check_at)
        XCTAssertNil(generated[1].next_check_at)
        XCTAssertEqual(handwritten[1].title, "Conversation #8")
        XCTAssertTrue(handwritten[1].canEdit(user: "another-user"))
        XCTAssertEqual(generated[0].linked_issues?.first?.issue_number, 1871)
        XCTAssertEqual(generated[0].participants, ["octocat", "foreman"])
        // Open-ended task dictionaries survive generation rather than becoming a closed enum/DTO.
        let encoded = try JSONEncoder().encode(generated[0].tasks)
        let tasks = try XCTUnwrap(JSONSerialization.jsonObject(with: encoded) as? [[String: Any]])
        let details = try XCTUnwrap(tasks.first?["details"] as? [String: Any])
        XCTAssertEqual(details["blocked"] as? Bool, true)
        XCTAssertEqual(details["attempt"] as? Int, 2)
        XCTAssertTrue(details["missing"] is NSNull)
        XCTAssertEqual(generated[0].created_at,
                       try Date.ISO8601FormatStyle(includingFractionalSeconds: true)
                        .parse("2026-12-22T10:30:00.123456+00:00"))
    }

    func testGeneratedCodingKeysCannotUseAppSnakeCaseDecoder() throws {
        let data = try fixture("account")
        XCTAssertNoThrow(try JSONDecoder().decode(Components.Schemas.AuthMeOut.self, from: data))
        let appDecoder = JSONDecoder()
        appDecoder.keyDecodingStrategy = .convertFromSnakeCase
        XCTAssertThrowsError(try appDecoder.decode(Components.Schemas.AuthMeOut.self, from: data))
        XCTAssertThrowsError(try JSONDecoder().decode(Account.self, from: data))
        XCTAssertNoThrow(try appDecoder.decode(Account.self, from: data))
    }

    func testRequiredAndNullableDecodingLimitationsAreExplicit() throws {
        let decoder = generatedDecoder()
        // The canonical schema requires these nullable keys; synthesized Codable also accepts omission.
        let missingNullable = Data(#"{"github_user_id":"12345"}"#.utf8)
        let account = try decoder.decode(Components.Schemas.AuthMeOut.self, from: missingNullable)
        XCTAssertNil(account.github_username)
        XCTAssertNil(account.scope)
        XCTAssertThrowsError(try decoder.decode(Components.Schemas.AuthMeOut.self, from: Data("{}".utf8)))
        let appDecoder = JSONDecoder()
        appDecoder.keyDecodingStrategy = .convertFromSnakeCase
        XCTAssertThrowsError(try appDecoder.decode(Account.self, from: Data("{}".utf8)))
        let incomplete = Data(#"[{"id":7,"status":"future-state"}]"#.utf8)
        XCTAssertThrowsError(try decoder.decode([Components.Schemas.ConversationOut].self, from: incomplete))
        XCTAssertNoThrow(try appDecoder.decode([Conversation].self, from: incomplete))
        var rows = try XCTUnwrap(JSONSerialization.jsonObject(with: fixture("conversations")) as? [[String: Any]])
        for key in ["user_id", "name", "discord_thread_id", "next_check_at"] {
            rows[0].removeValue(forKey: key)
        }
        let omitted = try decoder.decode([Components.Schemas.ConversationOut].self,
                                         from: JSONSerialization.data(withJSONObject: rows))
        XCTAssertNil(omitted[0].user_id)
        XCTAssertNil(omitted[0].name)
        XCTAssertNil(omitted[0].next_check_at)
    }

    func testConcreteAccountErrorsKeepExistingHTTPMapping() async throws {
        for status in [401, 404] {
            let data = Data(#"{"detail":"Account unavailable"}"#.utf8)
            let error = try JSONDecoder().decode(Components.Schemas.AccountError.self, from: data)
            XCTAssertEqual(error.detail, "Account unavailable")
            do {
                _ = try await client(data, status: status).account(token: "session")
                XCTFail("Expected existing HTTP error mapping")
            } catch is PioneerClient.Unauthorized {
                XCTAssertEqual(status, 401)
            } catch is PioneerClient.Unavailable {
                XCTAssertEqual(status, 404)
            }
        }
    }
}
