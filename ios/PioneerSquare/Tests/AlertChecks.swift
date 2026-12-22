import Foundation
import Synchronization

@MainActor
final class TestDevice: AlertDevice {
    var allowed = false
    var prompts = 0
    var registrations = 0
    var stopped = false

    func authorized(prompt: Bool) async throws -> Bool {
        if prompt { prompts += 1 }
        return allowed
    }

    func register() { registrations += 1 }
    func stop() { stopped = true }
}

extension URLRequest {
    func testBody() -> [String: String] {
        var data = httpBody ?? Data()
        if let stream = httpBodyStream {
            stream.open()
            defer { stream.close() }
            var buffer = [UInt8](repeating: 0, count: 512)
            while true {
                let count = stream.read(&buffer, maxLength: buffer.count)
                precondition(count >= 0)
                if count == 0 { break }
                data.append(contentsOf: buffer.prefix(count))
            }
        }
        return try! JSONDecoder().decode([String: String].self, from: data)
    }
}

private final class PushServer: URLProtocol, @unchecked Sendable {
    static let calls = Mutex<[String]>([])
    static let offline = Mutex(false)

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        let url = request.url!
        precondition(url.path == "/api/push/register" && url.query == nil)
        let auth = request.value(forHTTPHeaderField: "Authorization")!
        let body = request.testBody()
        Self.calls.withLock { $0.append("\(request.httpMethod!) \(auth) \(body["token"]!)") }
        let status = Self.offline.withLock { $0 } ? 503 : 200
        let response = HTTPURLResponse(
            url: url, statusCode: status, httpVersion: nil, headerFields: nil)!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data(#"{"status":"ok"}"#.utf8))
        client?.urlProtocolDidFinishLoading(self)
    }
}

@MainActor
func checkAlerts() async {
    let suite = UUID().uuidString
    let defaults = UserDefaults(suiteName: suite)!
    defer { defaults.removePersistentDomain(forName: suite) }
    let config = URLSessionConfiguration.ephemeral
    config.protocolClasses = [PushServer.self]
    let client = PioneerClient(
        origin: URL(string: "https://test.invalid")!, session: URLSession(configuration: config))
    let device = TestDevice()
    let alerts = TaskAlerts(client: client, device: device, defaults: defaults)
    alerts.start(user: "1", credential: "one")
    precondition(device.prompts == 0 && alerts.status == .off)
    alerts.setEnabled(true)
    await alerts.waitForUpdate()
    precondition(alerts.status == .denied && device.prompts == 1 && device.registrations == 0)
    device.allowed = true
    alerts.refresh()
    await alerts.waitForUpdate()
    precondition(alerts.status == .pending && device.registrations == 1)
    alerts.registrationFailed()
    precondition(alerts.status == .failed)
    PushServer.offline.withLock { $0 = true }
    alerts.received(Data([0, 255]))
    await alerts.waitForUpdate()
    precondition(alerts.status == .failed)
    PushServer.offline.withLock { $0 = false }
    alerts.refresh()
    await alerts.waitForUpdate()
    precondition(alerts.status == .enabled)
    alerts.received(Data([0, 255]))
    alerts.received(Data([1]))
    await alerts.waitForUpdate()
    precondition(
        PushServer.calls.withLock { $0 } == [
            "POST Bearer one 00ff", "POST Bearer one 00ff", "DELETE Bearer one 00ff",
            "POST Bearer one 01",
        ])

    let relaunched = TaskAlerts(client: client, device: device, defaults: defaults)
    relaunched.received(Data([1]))
    relaunched.start(user: "1", credential: "one")
    await relaunched.waitForUpdate()
    precondition(relaunched.status == .enabled && device.prompts == 1)
    PushServer.offline.withLock { $0 = true }
    device.stopped = false
    let removed = await relaunched.signOut()
    precondition(!removed && device.stopped && !relaunched.optedIn)
    PushServer.offline.withLock { $0 = false }
    relaunched.start(user: "2", credential: "two")
    relaunched.received(Data([1]))
    await relaunched.waitForUpdate()
    precondition(relaunched.status == .off && PushServer.calls.withLock { $0.count } == 6)
    relaunched.setEnabled(true)
    await relaunched.waitForUpdate()
    relaunched.setEnabled(false)
    await relaunched.waitForUpdate()
    precondition(relaunched.status == .off)
    precondition(
        PushServer.calls.withLock { $0.suffix(4) } == [
            "POST Bearer one 01", "DELETE Bearer one 01", "POST Bearer two 01",
            "DELETE Bearer two 01",
        ])
}
