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
            _ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse
        ) async {
            guard response.actionIdentifier == UNNotificationDefaultActionIdentifier,
                let tap = TaskAlert(response.notification.request.content.userInfo)
            else { return }
            await MainActor.run { alerts?.pending = tap }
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
                    "Get notified when a worker needs your input or a task finishes. Alerts omit task details."
                )
                Toggle(
                    "Allow task alerts",
                    isOn: Binding(get: { alerts.optedIn }, set: alerts.setEnabled))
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
