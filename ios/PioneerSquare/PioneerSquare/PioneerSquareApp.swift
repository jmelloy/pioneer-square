import AuthenticationServices
import SwiftUI

#if !NOTIFICATION_NAVIGATION_CHECKS
    @main
#endif
struct PioneerSquareApp: App {
    @Environment(\.scenePhase) private var scenePhase
    #if os(iOS)
        @UIApplicationDelegateAdaptor(AlertDelegate.self) private var delegate
    #endif
    @State private var session = AppConfig.backendURL.map {
        WorkspaceSession(client: PioneerClient(origin: $0), keychain: SessionKeychain(origin: $0))
    }

    var body: some Scene {
        WindowGroup {
            if let session {
                WorkspaceView(session: session)
                    .task {
                        #if os(iOS)
                            session.alerts = delegate.alerts
                        #endif
                        await session.restore()
                    }
            } else {
                Text(AppConfig.configurationError)
            }
        }
        // App-level phase combines all windows on iPad and Mac.
        .onChange(of: scenePhase, initial: true) { _, phase in
            if phase != .inactive { session?.setForeground(phase == .active) }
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
        case .inbox: "Your questions, reviews and unread notifications will appear here."
        case .conversations: "Start a conversation with the Foreman or return to a thread."
        case .work: "Track active workers, task progress and pull requests."
        case .more: "Manage your account and guild."
        }
    }
}

struct WorkspaceView: View {
    let session: WorkspaceSession
    @State private var selection = SectionTab.inbox
    @State private var connection = ServerConnection()
    @State private var unavailable = false
    @State private var navigationIDs: [SectionTab: UUID] = [:]

    private func showUnavailable() {
        selection = .inbox
        navigationIDs[.inbox] = UUID()
        unavailable = true
    }

    var body: some View {
        TabView(selection: $selection) {
            ForEach(SectionTab.allCases, id: \.self) { tab in
                Tab(tab.rawValue, systemImage: tab.icon, value: tab) {
                    NavigationStack {
                        if tab == .more {
                            AccountView(session: session, connection: connection)
                        } else if let workspace = session.workspace {
                            workspaceContent(workspace, tab: tab)
                                .navigationTitle(tab.rawValue)
                                .toolbar {
                                    ToolbarItem(placement: .primaryAction) {
                                        Menu {
                                            ForEach(session.guilds) { guild in
                                                Button(guild.name ?? guild.id) {
                                                    session.selectGuild(guild.id)
                                                }
                                            }
                                        } label: {
                                            Text(
                                                session.guilds.first {
                                                    $0.id == workspace.api.guild
                                                }?.name ?? workspace.api.guild
                                            )
                                            .lineLimit(1)
                                        }
                                        .accessibilityHint("Switch guilds")
                                    }
                                }
                        } else {
                            ContentUnavailableView {
                                BoilerRobot().frame(height: 112)
                                Text(tab.rawValue)
                            } description: {
                                Text(
                                    session.account == nil
                                        ? tab.summary : "No guilds available for this account.")
                            } actions: {
                                if session.account == nil {
                                    Button("Go to sign-in") { selection = .more }
                                        .buttonStyle(.borderedProminent)
                                }
                            }
                            .navigationTitle("Pioneer Square")
                        }
                    }
                    .id(session.workspace?.id)
                    .id(navigationIDs[tab])
                }
                .badge(tab == .inbox ? session.workspace?.unreadCount ?? 0 : 0)
            }
        }
        .tabViewStyle(.sidebarAdaptable)
        .onChange(of: session.alerts?.pending?.id, initial: true) { _, id in
            if id != nil && session.account == nil { selection = .more }
        }
        .task(id: session.readyAlertID) {
            switch await session.openAlert() {
            case .opened:
                unavailable = false
                // Replacing the stack here tears down the task destination just opened above.
                selection = .work
            case .unavailable: showUnavailable()
            case .ignored:
                if session.alerts?.pending != nil && session.account == nil { selection = .more }
            }
        }
        .onChange(of: session.workspace?.alertUnavailable) { _, failed in
            if failed == true {
                session.workspace?.alertUnavailable = false
                showUnavailable()
            }
        }
        .alert("Task unavailable", isPresented: $unavailable) {
            Button("OK", role: .cancel) {}
        } message: {
            Text("This task could not be opened for your account.")
        }
        .safeAreaInset(edge: .top) {
            if let workspace = session.workspace, let error = workspace.error {
                HStack {
                    Text(error).font(.callout)
                    Spacer()
                    Button("Retry") { workspace.retry() }
                }.padding().background(.bar)
            }
        }
    }

    @ViewBuilder
    private func workspaceContent(_ workspace: GuildWorkspace, tab: SectionTab) -> some View {
        VStack(spacing: 0) {
            if workspace.loading {
                ProgressView("Loading workspace…")
            } else {
                if workspace.error != nil && workspace.syncRevision == 0 && workspace.runs.isEmpty
                    && workspace.conversations.isEmpty
                {
                    ContentUnavailableView(
                        "Workspace unavailable", systemImage: "wifi.exclamationmark")
                } else if tab == .work {
                    RunsView(workspace: workspace, inbox: false)
                } else {
                    Group {
                        if tab == .conversations {
                            ConversationsView(workspace: workspace)
                        } else {
                            RunsView(workspace: workspace, inbox: true)
                        }
                    }
                    .modifier(
                        ConversationStarter(
                            workspace: workspace,
                            guildName: session.guilds.first { $0.id == workspace.api.guild }?.name
                                ?? workspace.api.guild,
                            inbox: tab == .inbox))
                }
            }
        }
        .navigationDestination(
            item: Binding<String?>(
                get: { tab == .work ? workspace.alertRun?.id : nil },
                set: { if $0 == nil && tab == .work { workspace.dismissAlert() } }
            )
        ) { id in
            RunDetail(workspace: workspace, taskID: id, fromAlert: true).id(id)
        }
    }
}

private struct AccountView: View {
    let session: WorkspaceSession
    let connection: ServerConnection
    @Environment(\.webAuthenticationSession) private var browser

    #if os(iOS)
        // GitHub can land on its home page after mobile 2FA. Reuse the login on retry.
        private let browserSession: WebAuthenticationSession.BrowserSession = .shared
    #else
        private let browserSession: WebAuthenticationSession.BrowserSession = .ephemeral
    #endif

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
                                    preferredBrowserSession: browserSession)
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
            #if os(iOS)
                if session.account != nil, let alerts = session.alerts {
                    AlertSettings(alerts: alerts).disabled(session.busy)
                }
            #endif
            NavigationLink("Server details") {
                ServerView(connection: connection)
            }
            Section("Debug") {
                NavigationLink("Network diagnostics") {
                    NetworkDiagnosticsView()
                }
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
                Text(AppConfig.configurationError)
            }
        }
        .formStyle(.grouped)
        .navigationTitle("Server details")
    }
}
