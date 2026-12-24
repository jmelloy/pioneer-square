#if os(iOS)
    import SwiftUI
    import UserNotifications

    @MainActor
    private struct AppleAlertDevice: AlertDevice {
        func authorized(prompt: Bool) async throws -> Bool {
            let center = UNUserNotificationCenter.current()
            switch await center.notificationSettings().authorizationStatus {
            case .authorized, .provisional, .ephemeral: return true
            case .notDetermined where prompt:
                return try await center.requestAuthorization(options: [.alert, .sound])
            default: return false
            }
        }

        func register() { UIApplication.shared.registerForRemoteNotifications() }

        func stop() {
            UIApplication.shared.unregisterForRemoteNotifications()
            UNUserNotificationCenter.current().removeAllDeliveredNotifications()
        }
    }

    final class AlertDelegate: NSObject, UIApplicationDelegate, UNUserNotificationCenterDelegate {
        let alerts = AppConfig.backendURL.map {
            TaskAlerts(client: PioneerClient(origin: $0), device: AppleAlertDevice())
        }

        func application(
            _ application: UIApplication,
            didFinishLaunchingWithOptions options: [UIApplication.LaunchOptionsKey: Any]? = nil
        ) -> Bool {
            UNUserNotificationCenter.current().delegate = self
            return true
        }

        nonisolated func userNotificationCenter(
            _ center: UNUserNotificationCenter, willPresent notification: UNNotification
        ) async -> UNNotificationPresentationOptions {
            [.banner, .list, .sound]
        }

        nonisolated func userNotificationCenter(
            _ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse,
            withCompletionHandler completionHandler: @escaping @Sendable () -> Void
        ) {
            let tap = response.actionIdentifier == UNNotificationDefaultActionIdentifier
                ? TaskAlert(response.notification.request.content.userInfo) : nil
            // UIKit's snapshot completion must run on main, not the async bridge's executor.
            DispatchQueue.main.async {
                if let tap { self.alerts?.pending = tap }
                completionHandler()
            }
        }

        func application(
            _ application: UIApplication,
            didRegisterForRemoteNotificationsWithDeviceToken token: Data
        ) {
            alerts?.received(token)
        }

        func application(
            _ application: UIApplication,
            didFailToRegisterForRemoteNotificationsWithError error: Error
        ) {
            alerts?.registrationFailed()
        }
    }

    struct AlertSettings: View {
        let alerts: TaskAlerts
        @Environment(\.openURL) private var openURL

        var body: some View {
            Section("Task alerts") {
                Text(
                    "Get notified when a worker needs your input or a task finishes. Alerts show the status, a short task summary and any linked PR or issue."
                )
                Toggle(
                    "Allow task alerts",
                    isOn: Binding(get: { alerts.optedIn }, set: alerts.setEnabled))
                if alerts.optedIn {
                    Toggle(
                        "Worker questions",
                        isOn: Binding(
                            get: { alerts.questions },
                            set: { alerts.setChoices(questions: $0, results: alerts.results) }))
                    Toggle(
                        "Task results",
                        isOn: Binding(
                            get: { alerts.results },
                            set: { alerts.setChoices(questions: alerts.questions, results: $0) }))
                    Text("These choices apply to this device. Inbox still shows everything.")
                        .font(.footnote).foregroundStyle(.secondary)
                }
                switch alerts.status {
                case .off: EmptyView()
                case .pending: ProgressView("Updating alerts…")
                case .enabled: Label("Alerts enabled", systemImage: "checkmark.circle")
                case .denied:
                    Text("Notifications are disabled for Pioneer Square.")
                    Button("Open Settings") {
                        openURL(URL(string: UIApplication.openNotificationSettingsURLString)!)
                    }
                case .failed:
                    Text("Could not update task alerts.")
                    Button("Retry") { alerts.refresh(prompt: alerts.optedIn) }
                }
            }
        }
    }
#endif
