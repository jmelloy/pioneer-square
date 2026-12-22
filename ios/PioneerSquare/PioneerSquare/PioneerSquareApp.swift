import SwiftUI

@main
struct PioneerSquareApp: App {
    var body: some Scene {
        WindowGroup {
            WorkspaceView()
        }
    }
}

private enum SectionTab: String, CaseIterable {
    case inbox = "Inbox"
    case conversations = "Conversations"
    case work = "Work"
    case more = "More"

    var icon: String {
        switch self {
        case .inbox: "tray"
        case .conversations: "bubble.left.and.bubble.right"
        case .work: "hammer"
        case .more: "ellipsis.circle"
        }
    }

    var summary: String {
        switch self {
        case .inbox: "Worker questions and task results will appear here."
        case .conversations: "Start a conversation with the Foreman or return to a thread."
        case .work: "Track active workers, task progress and pull requests."
        case .more: "Check the connection to your Pioneer Square server."
        }
    }
}

private struct WorkspaceView: View {
    @State private var selection = SectionTab.inbox
    @State private var connection = ServerConnection()

    var body: some View {
        TabView(selection: $selection) {
            ForEach(SectionTab.allCases, id: \.self) { tab in
                Tab(tab.rawValue, systemImage: tab.icon, value: tab) {
                    NavigationStack {
                        ContentUnavailableView {
                            Label(tab.rawValue, systemImage: tab.icon)
                        } description: {
                            Text(tab.summary)
                        } actions: {
                            NavigationLink("Server details") {
                                ServerView(connection: connection)
                            }
                        }
                        .navigationTitle("Pioneer Square")
                    }
                }
            }
        }
        .tabViewStyle(.sidebarAdaptable)
    }
}

@MainActor @Observable
private final class ServerConnection {
    var checking = false
    var result: String?

    func check(_ url: URL) async {
        guard !checking else { return }
        checking = true
        defer { checking = false }
        do {
            let card = try await PioneerClient(origin: url).agentCard()
            result = "Connected to \(card.name) (\(card.version))"
        } catch {
            result =
                "Could not read the server’s agent card. Check the address and network, then try again."
        }
    }
}

private struct ServerView: View {
    let connection: ServerConnection

    var body: some View {
        Form {
            if let url = AppConfig.backendURL {
                LabeledContent("Server", value: url.absoluteString)
                Button(connection.checking ? "Checking…" : "Check connection") {
                    Task { await connection.check(url) }
                }
                .disabled(connection.checking)
                if let result = connection.result {
                    Text(result)
                }
            } else {
                Text("Set PIONEER_BACKEND_URL to an HTTPS origin in Info.plist.")
            }
        }
        .formStyle(.grouped)
        .navigationTitle("Server details")
    }
}
