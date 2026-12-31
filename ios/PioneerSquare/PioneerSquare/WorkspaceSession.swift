import AuthenticationServices
import Network
import Observation

@MainActor @Observable
final class WorkspaceSession {
    private let client: PioneerClient
    private let keychain: any SessionStorage
    private var token: String?
    private var monitor: NWPathMonitor?
    private var connectivity = Connectivity.background
    var alerts: TaskAlerts?
    private(set) var account: Account?
    private(set) var guilds: [Guild] = []
    private(set) var workspace: GuildWorkspace?
    private var workspaces: [String: GuildWorkspace] = [:]
    var guildID: String? { workspace?.api.guild }
    private(set) var busy = false
    private(set) var needsRestore = true
    private(set) var message: String?

    init(client: PioneerClient, keychain: any SessionStorage) {
        self.client = client
        self.keychain = keychain
    }

    func setForeground(_ active: Bool) {
        guard active else {
            monitor?.cancel()
            monitor = nil
            connectivity = .background
            workspace?.setConnectivity(.background)
            return
        }
        if account != nil && !busy { alerts?.refresh() }
        guard monitor == nil else { return }
        let watch = NWPathMonitor()
        monitor = watch
        watch.pathUpdateHandler = { [weak self, weak watch] path in
            Task { @MainActor in
                guard let self, let watch, self.monitor === watch else { return }
                let type = path.availableInterfaces.first { path.usesInterfaceType($0.type) }?.type
                self.connectivity = path.status == .unsatisfied ? .offline : .online(type ?? .other)
                self.workspace?.setConnectivity(self.connectivity)
            }
        }
        watch.start(queue: .main)
    }

    private var selectionKey: String {
        "guild.\(client.origin.absoluteString).\(account?.githubUserId ?? "")"
    }

    func selectGuild(_ id: String) {
        guard guildID != id, let account, let token, guilds.contains(where: { $0.id == id }) else {
            return
        }
        workspace?.setConnectivity(.background)
        workspace?.dismissAlert()
        if let cached = workspaces[id] {
            workspace = cached
        } else {
            let created = GuildWorkspace(
                api: WorkspaceAPI(client: client, guild: id, token: token), userID: account.githubUserId
            ) { [weak self] in
                guard self?.token == token, self?.guildID == id else { return }
                self?.handle(PioneerClient.Unauthorized())
            }
            workspaces[id] = created
            workspace = created
        }
        workspace?.setConnectivity(connectivity)
        UserDefaults.standard.set(id, forKey: selectionKey)
    }

    var readyAlertID: UUID? { account == nil || busy ? nil : alerts?.pending?.id }

    enum AlertResult { case opened, unavailable, ignored }

    func openAlert() async -> AlertResult {
        guard let tap = alerts?.pending, readyAlertID == tap.id, let token else { return .ignored }
        do {
            let api = WorkspaceAPI(client: client, guild: tap.guild, token: token)
            async let task = api.alertTask(tap.task)
            async let lookup = guilds.contains(where: { $0.id == tap.guild })
                ? guilds : client.guilds(token: token)
            let (run, memberships) = try await (task, lookup)
            guard memberships.contains(where: { $0.id == tap.guild }) else {
                throw PioneerClient.Unavailable()
            }
            guard readyAlertID == tap.id, self.token == token, !Task.isCancelled else {
                return .ignored
            }
            alerts?.pending = nil
            guilds = memberships
            selectGuild(tap.guild)
            workspace?.showAlert(run)
            return .opened
        } catch {
            guard readyAlertID == tap.id, self.token == token, !Task.isCancelled else {
                return .ignored
            }
            if error is PioneerClient.Unauthorized {
                handle(error)
                return .ignored
            }
            alerts?.pending = nil
            workspace?.discardAlert(tap)
            return .unavailable
        }
    }

    func restore() async {
        guard needsRestore, !busy else { return }
        busy = true
        message = nil
        defer { busy = false }
        do {
            token = try keychain.read()
            if let token { try await loadWorkspace(token) }
            needsRestore = false
        } catch {
            handle(error)
        }
    }

    func signIn(authenticate: (URL) async throws -> URL) async {
        guard !busy, !needsRestore, account == nil else { return }
        busy = true
        message = nil
        defer { busy = false }
        do {
            let verifier = NativeLogin.newVerifier()
            let login = try await client.startLogin(verifier: verifier)
            let callback = try await authenticate(login.authorizationURL)
            let credential = try await client.exchange(
                login: login, callback: callback, verifier: verifier)
            do {
                try keychain.save(credential)
            } catch {
                try? await client.logout(token: credential)
                throw error
            }
            token = credential
            needsRestore = true
            try await loadWorkspace(credential)
            needsRestore = false
        } catch ASWebAuthenticationSessionError.canceledLogin {
            #if os(iOS)
                message =
                    "If GitHub showed its home page after verification, tap Sign in with GitHub again."
            #else
                message = "Sign-in canceled. You can try again."
            #endif
        } catch {
            handle(error)
        }
    }

    private func loadWorkspace(_ credential: String) async throws {
        async let profile = client.account(token: credential)
        async let groups = client.guilds(token: credential)
        let (user, memberships) = try await (profile, groups)
        account = user
        alerts?.start(user: user.githubUserId, credential: credential)
        guilds = memberships
        let last = UserDefaults.standard.string(forKey: selectionKey)
        if let selected = memberships.first(where: { $0.id == last }) ?? memberships.first {
            selectGuild(selected.id)
        }
    }

    func signOut() async {
        guard !busy else { return }
        busy = true
        message = nil
        defer { busy = false }
        let credential = token
        clearSession()
        if await alerts?.signOut() == false && !needsRestore {
            message = "Signed out locally. The server could not confirm alert removal."
        }
        if let credential {
            do {
                try await client.logout(token: credential)
            } catch {
                if !needsRestore {
                    message = "Signed out locally. The server could not confirm session removal."
                }
            }
        }
    }

    private func clearSession() {
        if account != nil { UserDefaults.standard.removeObject(forKey: selectionKey) }
        token = nil
        account = nil
        for cached in workspaces.values { cached.stop() }
        workspaces = [:]
        workspace = nil
        guilds = []
        do {
            try keychain.remove()
            needsRestore = false
        } catch {
            needsRestore = true
            message = "Could not remove the saved session from Keychain. Try signing out again."
        }
    }

    private func handle(_ error: Error) {
        switch error {
        case is PioneerClient.Unauthorized:
            message = "Session expired. Sign in again."
            alerts?.expire()
            clearSession()
        case is SessionKeychain.Failure:
            message = "Could not access Keychain. Unlock it and try again."
        default:
            message =
                needsRestore
                ? "Could not load your account. Check the connection and retry."
                : "GitHub sign-in failed. Check that the server supports native sign-in and try again."
        }
    }
}
