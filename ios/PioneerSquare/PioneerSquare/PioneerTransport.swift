import Foundation
import HTTPTypes
import OpenAPIRuntime

// A redirected POST must not forward the verifier or credentials to another origin.
private final class NoRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(
        _ session: URLSession, task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest
    ) async -> URLRequest? { nil }
}

private struct Failure: Decodable { let detail: PioneerClient.Rejected }

// One transport per operation keeps diagnostics open through response decoding.
actor PioneerTransport: ClientTransport {
    let client: PioneerClient
    let token: String?
    private var call: UUID?
    private var status: Int?

    init(client: PioneerClient, token: String?) {
        self.client = client
        self.token = token
    }

    func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        guard let url = request.url else { throw URLError(.badURL) }
        var request = request
        if let token { request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization") }
        call = await NetworkDiagnostics.shared.begin(url, method: request.httpMethod ?? "GET")
        let (data, response) = try await client.session.data(for: request, delegate: NoRedirects())
        guard let response = response as? HTTPURLResponse else {
            throw URLError(.badServerResponse)
        }
        status = response.statusCode
        if status == 401 { throw PioneerClient.Unauthorized() }
        if status == 403 || status == 404 { throw PioneerClient.Unavailable() }
        guard (200...299).contains(response.statusCode) else {
            if let failure = try? JSONDecoder().decode(Failure.self, from: data),
                failure.detail.code.hasPrefix("pull_")
            {
                throw failure.detail
            }
            throw URLError(.badServerResponse)
        }
        if response.mimeType == "text/html" { throw PioneerClient.HTMLResponse() }
        return (data, response)
    }

    func send(
        _ request: HTTPRequest, body: HTTPBody?, baseURL: URL, operationID: String
    ) async throws -> (HTTPResponse, HTTPBody?) {
        guard let path = request.path, let url = URL(string: path, relativeTo: baseURL)?.absoluteURL,
            url.scheme == client.origin.scheme, url.host == client.origin.host,
            url.port == client.origin.port
        else { throw URLError(.badURL) }
        var outgoing = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData)
        outgoing.httpMethod = request.method.rawValue
        for field in request.headerFields {
            outgoing.addValue(field.value, forHTTPHeaderField: field.name.rawName)
        }
        if let body { outgoing.httpBody = try await Data(collecting: body, upTo: .max) }
        let (data, response) = try await send(outgoing)
        var incoming = HTTPResponse(status: .init(code: response.statusCode))
        for (name, value) in response.allHeaderFields {
            if let name = HTTPField.Name(String(describing: name)) {
                incoming.headerFields[name] = String(describing: value)
            }
        }
        return (incoming, HTTPBody(data))
    }

    func finish(error: (any Error)? = nil) async {
        if let call {
            await NetworkDiagnostics.shared.finish(call, status: status, error: error)
        }
    }
}
