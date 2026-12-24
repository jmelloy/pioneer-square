import Foundation
import Observation

@MainActor
protocol AlertDevice {
    func authorized(prompt: Bool) async throws -> Bool
    func register()
    func stop()
}

@MainActor @Observable
final class TaskAlerts {
    enum Status { case off, pending, enabled, denied, failed }
    private(set) var status = Status.off
    private(set) var optedIn = false
    private(set) var questions = true
    private(set) var results = true
    var pending: TaskAlert?
    private let client: PioneerClient
    private let device: any AlertDevice
    private let defaults: UserDefaults
    private var credential: String?
    private var key = ""
    private var deviceToken: String?
    private var registered: PushRegistration?
    private var authorized = false
    private var update: Task<Void, Never>?
    private var generation = 0

    init(client: PioneerClient, device: any AlertDevice, defaults: UserDefaults = .standard) {
        self.client = client
        self.device = device
        self.defaults = defaults
    }

    func start(user: String, credential: String) {
        self.credential = credential
        key = "alerts.\(client.origin.absoluteString).\(user)"
        optedIn = defaults.bool(forKey: key)
        questions = defaults.object(forKey: key + ".questions") as? Bool ?? true
        results = defaults.object(forKey: key + ".results") as? Bool ?? true
        refresh()
    }

    func setEnabled(_ enabled: Bool) {
        guard credential != nil else { return }
        optedIn = enabled
        defaults.set(enabled, forKey: key)
        if !enabled {
            generation += 1
            stopDevice()
        }
        refresh(prompt: enabled)
    }

    func setChoices(questions: Bool, results: Bool) {
        guard credential != nil else { return }
        self.questions = questions
        self.results = results
        defaults.set(questions, forKey: key + ".questions")
        defaults.set(results, forKey: key + ".results")
        if optedIn && authorized { sync() }
    }

    func refresh(prompt: Bool = false) {
        guard credential != nil else { return }
        if !optedIn {
            if previousToken == nil {
                status = .off
            } else {
                sync()
            }
            return
        }
        if status != .enabled { status = .pending }
        let generation = generation
        enqueue {
            let allowed = try await self.device.authorized(prompt: prompt)
            guard self.optedIn, self.generation == generation else { return }
            if !allowed {
                self.stopDevice()
                self.status = .denied
            } else {
                self.authorized = true
                if self.deviceToken == nil { self.device.register() }
            }
            try await self.reconcile()
        }
    }

    func received(_ data: Data) {
        deviceToken = data.map { String(format: "%02x", $0) }.joined()
        if optedIn && authorized && registered?.token != deviceToken { sync() }
    }

    func registrationFailed() {
        if optedIn && authorized { status = .failed }
    }

    private func stopDevice() {
        authorized = false
        deviceToken = nil
        registered = nil
        device.stop()
    }

    // Remember only the cleanup target. Never register a cached APNs token on relaunch.
    private var previousToken: String? {
        get { defaults.string(forKey: key + ".cleanup") }
        set { defaults.set(newValue, forKey: key + ".cleanup") }
    }

    private func sync() {
        status = .pending
        enqueue { try await self.reconcile() }
    }

    // A late POST must finish before a rotation or sign-out DELETE.
    private func enqueue(_ work: @escaping @MainActor () async throws -> Void) {
        let previous = update
        let generation = generation
        update = Task {
            await previous?.value
            guard self.generation == generation else { return }
            do { try await work() } catch {
                if self.generation == generation && status != .denied { status = .failed }
            }
        }
    }

    private func reconcile() async throws {
        guard let credential else { return }
        let generation = generation
        let desired = optedIn && authorized ? deviceToken : nil
        if optedIn && authorized && desired == nil { return }
        if let old = previousToken, old != desired {
            try await client.unregisterPush(device: old, token: credential)
            guard generation == self.generation else { return }
            previousToken = nil
            registered = nil
        }
        if let desired, optedIn && authorized {
            let wanted = PushRegistration(token: desired, questions: questions, results: results)
            if registered != wanted {
                previousToken = desired
                // A lost response leaves the server's choices unknown, so send again next time.
                registered = nil
                try await client.registerPush(wanted, token: credential)
                guard generation == self.generation else { return }
                registered = wanted
            }
        }
        if !optedIn {
            status = .off
        } else if authorized {
            status = .enabled
        }
    }

    func waitForUpdate() async { await update?.value }

    func expire() {
        generation += 1
        optedIn = false
        stopDevice()
        credential = nil
        status = .off
    }

    func signOut() async -> Bool {
        pending = nil
        guard credential != nil else {
            expire()
            return true
        }
        setEnabled(false)
        await waitForUpdate()
        let removed = previousToken == nil
        credential = nil
        status = .off
        return removed
    }
}
