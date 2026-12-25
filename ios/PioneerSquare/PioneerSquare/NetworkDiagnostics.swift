import Foundation
import Observation
import SwiftUI

@MainActor @Observable
final class NetworkDiagnostics {
    static let shared = NetworkDiagnostics()
    static let capacity = 100

    struct Call: Identifiable {
        let id = UUID()
        let method: String
        let endpoint: String
        let started = Date()
        private let uptime = ProcessInfo.processInfo.systemUptime
        var duration: TimeInterval?
        var status: Int?
        var failure: String?

        var elapsed: TimeInterval { duration ?? ProcessInfo.processInfo.systemUptime - uptime }
        var label: String {
            let http = status.map { "HTTP \($0)" }
            let result = [http, failure].compactMap { $0 }.joined(separator: " · ")
            return result.isEmpty ? (duration == nil ? "Pending" : "Completed") : result
        }
    }

    private(set) var calls: [Call] = []

    func begin(_ url: URL, method: String) -> UUID {
        // Never retain query values, credentials, bodies or server-supplied error text.
        let endpoint = (url.host ?? "") + (url.port.map { ":\($0)" } ?? "") + url.path
        let call = Call(method: method, endpoint: endpoint)
        calls.insert(call, at: 0)
        if calls.count > Self.capacity { calls.removeLast(calls.count - Self.capacity) }
        return call.id
    }

    func finish(_ id: UUID, status: Int?, error: Error? = nil) {
        guard let index = calls.firstIndex(where: { $0.id == id }) else { return }
        calls[index].duration = calls[index].elapsed
        calls[index].status = status
        if let error {
            calls[index].failure = switch error {
            case is CancellationError: "Cancelled"
            case let error as URLError where error.code == .cancelled: "Cancelled"
            case let error as URLError where error.code == .timedOut: "Timed out"
            case let error as URLError: "Network error (\(error.code.rawValue))"
            case is PioneerClient.Unauthorized: "Unauthorized"
            case is PioneerClient.Unavailable: "Unavailable"
            case is PioneerClient.HTMLResponse: "Unexpected HTML"
            case is PioneerClient.Rejected: "Request rejected"
            case is DecodingError: "Invalid response"
            default: "Request failed"
            }
        }
    }

    func clear() { calls.removeAll() }
}

struct NetworkDiagnosticsView: View {
    private let diagnostics = NetworkDiagnostics.shared

    var body: some View {
        List {
            Section {
                Text("Last 100 HTTP calls, newest first. Kept in memory only. Query strings, headers and bodies are not recorded.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
            if diagnostics.calls.isEmpty {
                ContentUnavailableView("No network calls", systemImage: "network")
            }
            ForEach(diagnostics.calls) { call in
                VStack(alignment: .leading, spacing: 4) {
                    Text("\(call.method) \(call.endpoint)").font(.callout.monospaced())
                        .textSelection(.enabled)
                    Text(call.label).foregroundStyle(call.failure == nil ? Color.secondary : .red)
                    TimelineView(.periodic(from: .now, by: 1)) { _ in
                        Text("\(call.started.formatted(date: .omitted, time: .standard)) · \(call.elapsed, specifier: "%.2f") s")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                }
                .accessibilityElement(children: .combine)
            }
        }
        .navigationTitle("Network diagnostics")
        .toolbar {
            Button("Clear", action: diagnostics.clear).disabled(diagnostics.calls.isEmpty)
        }
    }
}
