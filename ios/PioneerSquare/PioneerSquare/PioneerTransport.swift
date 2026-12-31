import Foundation
import HTTPTypes
import OpenAPIRuntime

// One transport per operation keeps diagnostics open through generated response decoding.
actor PioneerTransport: ClientTransport {
    let client: PioneerClient
    let token: String?
    private var call: UUID?
    private var status: Int?

    init(client: PioneerClient, token: String?) {
        self.client = client
        self.token = token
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
        if let token {
            outgoing.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }
        if let body { outgoing.httpBody = try await Data(collecting: body, upTo: .max) }
        call = await NetworkDiagnostics.shared.begin(url, method: request.method.rawValue)
        let (data, response) = try await client.send(outgoing)
        status = response.statusCode
        try client.validate(data, response: response)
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
