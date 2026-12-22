import AuthenticationServices
import SwiftUI

@main
struct PioneerSquareApp: App {
    @State private var session = AppConfig.backendURL.map {
        WorkspaceSession(client: PioneerClient(origin: $0), keychain: SessionKeychain(origin: $0))
    }

    var body: some Scene {
        WindowGroup {
            if let session {
                WorkspaceView(session: session)
                    .task { await session.restore() }
            } else {
                Text("Set PIONEER_BACKEND_URL to an HTTPS origin in Info.plist.")
            }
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
        case .more: "Manage your account and guild."
        }
    }
}

private struct WorkspaceView: View {
    let session: WorkspaceSession
    @State private var selection = SectionTab.inbox
    @State private var connection = ServerConnection()

    var body: some View {
        TabView(selection: $selection) {
            ForEach(SectionTab.allCases, id: \.self) { tab in
                Tab(tab.rawValue, systemImage: tab.icon, value: tab) {
                    NavigationStack {
                        if tab == .more {
                            AccountView(session: session, connection: connection)
                        } else {
                            ContentUnavailableView {
                                Label(tab.rawValue, systemImage: tab.icon)
                            } description: {
                                Text(tab.summary)
                            } actions: {
                                if session.account == nil {
                                    Button("Go to sign-in") { selection = .more }
                                }
                            }
                            .navigationTitle(
                                session.guilds.first { $0.id == session.guildID }?.name
                                    ?? session.guildID ?? "Pioneer Square")
                        }
                    }
                    .id(session.guildID)
                }
            }
        }
        .tabViewStyle(.sidebarAdaptable)
    }
}

private struct AccountView: View {
    let session: WorkspaceSession
    let connection: ServerConnection
    @Environment(\.webAuthenticationSession) private var browser

    var body: some View {
        Form {
            Section("GitHub") {
                if let account = session.account {
                    LabeledContent("Account", value: account.githubUsername ?? account.githubUserId)
                    if let selected = session.guildID {
                        Picker(
                            "Guild",
                            selection: Binding(
                                get: { session.guildID ?? selected }, set: session.selectGuild
                            )
                        ) {
                            ForEach(session.guilds) { guild in
                                Text(guild.name ?? guild.id).tag(guild.id)
                            }
                        }
                    } else {
                        Text("No guilds available for this account.")
                    }
                } else if session.needsRestore {
                    Button("Retry") { Task { await session.restore() } }
                } else {
                    Button("Sign in with GitHub") {
                        Task {
                            await session.signIn { url in
                                try await browser.authenticate(
                                    using: url, callbackURLScheme: NativeLogin.scheme,
                                    preferredBrowserSession: .ephemeral)
                            }
                        }
                    }
                }
                if session.account != nil || session.needsRestore {
                    Button("Sign out", role: .destructive) { Task { await session.signOut() } }
                }
                if session.busy { ProgressView() }
                if let message = session.message { Text(message) }
            }
            .disabled(session.busy)
            NavigationLink("Server details") {
                ServerView(connection: connection)
            }
        }
        .formStyle(.grouped)
        .navigationTitle("More")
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
