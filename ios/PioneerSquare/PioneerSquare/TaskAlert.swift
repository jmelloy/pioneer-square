import Foundation

struct TaskAlert: Identifiable, Sendable {
    let id = UUID()
    let guild: String
    let task: String

    init?(_ payload: [AnyHashable: Any]) {
        guard let version = payload["version"] as? NSNumber,
            CFGetTypeID(version) != CFBooleanGetTypeID(), version == 1,
            let kind = payload["kind"] as? String, ["needs-input", "task-result"].contains(kind),
            let guild = payload["guild_id"] as? String,
            let task = payload["task_id"] as? String, task.hasPrefix("t-"), task.count > 2,
            [guild, task].allSatisfy({ value in
                (1...128).contains(value.utf8.count)
                    && value.allSatisfy {
                        $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "-" || $0 == "_")
                    }
            })
        else { return nil }
        self.guild = guild
        self.task = task
    }
}

extension WorkspaceAPI {
    func alertTask(_ id: String) async throws -> Run {
        let url = client.origin.appending(path: "guilds").appending(component: guild)
            .appending(path: "tasks").appending(component: id).appending(path: "alert")
        let run: Run = try await client.request(url, token: token)
        guard run.id == id else { throw PioneerClient.Unavailable() }
        return run
    }
}
