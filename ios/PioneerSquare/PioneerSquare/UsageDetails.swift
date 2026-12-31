import Foundation
import Observation
import SwiftUI

struct UsageSummary: Decodable {
    let currency: String
    let inputTokens: Int
    let outputTokens: Int
    let cacheReadTokens: Int
    let cacheWriteTokens: Int
    let estimatedCost: Double?
    let knownCost: Double?
    let pricingComplete: Bool
    let usageComplete: Bool
    let contributions: [Contribution]

    struct Contribution: Decodable, Identifiable {
        let id: String
        let source: String
        let taskId: String?
        let sessionId: String?
        let model: String?
        let models: [String]?
        let inputTokens: Int
        let outputTokens: Int
        let cacheReadTokens: Int
        let cacheWriteTokens: Int
        let estimatedCost: Double?
        let pricingComplete: Bool
        let usageComplete: Bool

        var modelLabel: String {
            let names = (models ?? []).filter { !$0.isEmpty }
            if !names.isEmpty { return names.joined(separator: ", ") }
            return model.flatMap { $0.isEmpty ? nil : $0 } ?? "Unknown model"
        }
    }

    var costLabel: String {
        if let estimatedCost { return Self.money(estimatedCost, currency: currency) }
        if let knownCost {
            return "\(Self.money(knownCost, currency: currency)) known subtotal · total incomplete"
        }
        return "Unavailable · pricing missing or usage incomplete"
    }

    static func money(_ amount: Double, currency: String) -> String {
        if amount > 0 && amount < 0.0001 { return "<0.0001 \(currency)" }
        return "\(amount.formatted(.number.precision(.fractionLength(4)))) \(currency)"
    }
}

enum UsageScope: Hashable {
    case task(String)
    case conversation(Int)

    var query: URLQueryItem {
        switch self {
        case .task(let id): URLQueryItem(name: "task_id", value: id)
        case .conversation(let id): URLQueryItem(name: "conversation_id", value: String(id))
        }
    }
}

extension WorkspaceAPI {
    func usage(_ scope: UsageScope) async throws -> UsageSummary {
        try await client.request(
            base.appending(path: "usage/summary").appending(queryItems: [scope.query]), token: token)
    }
}

@MainActor @Observable
final class UsageDetailsModel {
    private(set) var summary: UsageSummary?
    private(set) var failed = false
    private var requestID = UUID()

    func load(_ api: WorkspaceAPI, scope: UsageScope) async {
        let current = UUID()
        requestID = current
        // Do not leave a stale zero or subtotal looking current while reconciling.
        summary = nil
        failed = false
        do {
            let value = try await api.usage(scope)
            guard current == requestID, !Task.isCancelled else { return }
            summary = value
        } catch {
            guard current == requestID, !Task.isCancelled else { return }
            failed = true
        }
    }
}

struct UsageDetails: View {
    let workspace: GuildWorkspace
    let scope: UsageScope
    @State private var model = UsageDetailsModel()
    @State private var retry = 0
    @State private var expanded: Bool

    init(workspace: GuildWorkspace, scope: UsageScope, expanded: Bool = false) {
        self.workspace = workspace
        self.scope = scope
        _expanded = State(initialValue: expanded)
    }

    private struct Refresh: Equatable {
        let workspace: UUID
        let scope: UsageScope
        let revision: Int
        let retry: Int
    }

    var body: some View {
        DisclosureGroup("Token usage and estimated cost", isExpanded: $expanded) {
            if let summary = model.summary {
                VStack(alignment: .leading, spacing: 8) {
                    LabeledContent("Estimated cost", value: summary.costLabel)
                    counts(
                        input: summary.inputTokens, output: summary.outputTokens,
                        read: summary.cacheReadTokens, write: summary.cacheWriteTokens)
                    if !summary.usageComplete {
                        Text("Usage incomplete · totals may increase.").foregroundStyle(.secondary)
                    }
                    if !summary.pricingComplete {
                        Text("Some usage has no price. This is not a zero-cost total.")
                            .foregroundStyle(.secondary)
                    }
                    ForEach(summary.contributions) { item in
                        VStack(alignment: .leading, spacing: 4) {
                            Text("\(item.source == "worker" ? "Worker run" : "Foreman turn") · \(item.id)")
                                .font(.subheadline.bold())
                            Text(
                                [item.taskId, item.sessionId, item.modelLabel]
                                    .compactMap { $0 }.joined(separator: " · ")
                            ).font(.caption).textSelection(.enabled)
                            counts(
                                input: item.inputTokens, output: item.outputTokens,
                                read: item.cacheReadTokens, write: item.cacheWriteTokens)
                            Text(item.estimatedCost.map {
                                UsageSummary.money($0, currency: summary.currency)
                            } ?? "Cost unavailable")
                            if !item.usageComplete { Text("Usage incomplete") }
                        }
                        .padding(.top, 8)
                    }
                }
                .font(.callout)
            } else if model.failed {
                Text("Couldn’t load usage. No total is available.")
                Button("Retry usage") { retry += 1 }
                    .buttonStyle(.borderless)
                    .accessibilityLabel("Retry usage")
            } else {
                ProgressView("Loading usage")
            }
        }
        .task(id: Refresh(
            workspace: workspace.id, scope: scope, revision: workspace.usageRevision, retry: retry)
        ) {
            await model.load(workspace.api, scope: scope)
        }
    }

    private func counts(input: Int, output: Int, read: Int, write: Int) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            LabeledContent("Input tokens", value: input.formatted())
            LabeledContent("Output tokens", value: output.formatted())
            LabeledContent("Cache read tokens", value: read.formatted())
            LabeledContent("Cache write tokens", value: write.formatted())
        }
    }
}
