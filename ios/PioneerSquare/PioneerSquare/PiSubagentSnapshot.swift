import Foundation

struct PiSubagentSnapshot: Equatable {
    struct Node: Identifiable, Equatable {
        let id: String
        let label: String
        let state: String
        let agent: String?
        let progressText: String?
        let activityState: String?
        let currentTool: String?
        let children: [Node]
    }

    let runs: [Node]
    let omittedRuns: Int
    let omittedChildren: Int
    let byteLimitExceeded: Bool

    static func parse(_ lines: [String]) -> PiSubagentSnapshot? {
        let prefix = "PI_SUBAGENT_ASYNC_JSON:"
        guard lines.count <= 64 else { return nil }
        let candidates = lines.filter { $0.hasPrefix(prefix) }
        guard candidates.count == 1 else { return nil }
        let json = candidates[0].dropFirst(prefix.count)
        guard json.utf8.count <= 64 * 1024,
            let value = try? JSONSerialization.jsonObject(with: Data(json.utf8)),
            let snapshot = value as? [String: Any]
        else { return nil }
        var jsonBudget = 4096
        guard boundedJSON(value, depth: 0, budget: &jsonBudget),
            snapshot["kind"] as? String == "pi-subagents.async-status-snapshot",
            count(snapshot["version"]) == 1,
            count(snapshot["generatedAt"]) != nil,
            let caps = snapshot["caps"] as? [String: Any],
            ["maxRuns", "maxChildrenPerNode", "maxDepth", "maxStringLength", "maxSerializedBytes"]
                .allSatisfy({ count(caps[$0]) != nil }),
            let omitted = snapshot["omitted"] as? [String: Any],
            let omittedRuns = count(omitted["runs"]),
            let omittedChildren = count(omitted["children"]),
            let byteLimitExceeded = boolean(omitted["byteLimitExceeded"]),
            let values = snapshot["runs"] as? [Any], values.count <= 20
        else { return nil }
        var nodeBudget = 256
        var runs: [Node] = []
        for value in values {
            guard let node = readNode(value, depth: 0, budget: &nodeBudget) else { return nil }
            runs.append(node)
        }
        return PiSubagentSnapshot(
            runs: runs, omittedRuns: omittedRuns, omittedChildren: omittedChildren,
            byteLimitExceeded: byteLimitExceeded)
    }

    private static func count(_ value: Any?) -> Int? {
        // JSONSerialization bridges booleans to NSNumber too; they are not counts.
        guard let number = value as? NSNumber, String(cString: number.objCType) != "c" else {
            return nil
        }
        let value = number.doubleValue
        guard value.isFinite, value >= 0, value <= 9_007_199_254_740_991,
            value.rounded(.towardZero) == value
        else { return nil }
        return Int(value)
    }

    private static func boolean(_ value: Any?) -> Bool? {
        guard let number = value as? NSNumber, String(cString: number.objCType) == "c" else {
            return nil
        }
        return number.boolValue
    }

    // Bound unknown metadata too; producer caps are descriptive, not trusted limits.
    private static func boundedJSON(_ value: Any, depth: Int, budget: inout Int) -> Bool {
        budget -= 1
        guard depth <= 16, budget >= 0 else { return false }
        if let text = value as? String { return text.utf16.count <= 2048 }
        if let number = value as? NSNumber { return number.doubleValue.isFinite }
        if let array = value as? [Any] {
            return array.count <= 64
                && array.allSatisfy { boundedJSON($0, depth: depth + 1, budget: &budget) }
        }
        if let object = value as? [String: Any] {
            return object.count <= 64
                && object.allSatisfy {
                    $0.key.utf16.count <= 2048
                        && boundedJSON($0.value, depth: depth + 1, budget: &budget)
                }
        }
        return value is NSNull
    }

    private static func readNode(_ value: Any, depth: Int, budget: inout Int) -> Node? {
        budget -= 1
        guard depth <= 3, budget >= 0, let node = value as? [String: Any],
            let id = node["id"] as? String, !id.isEmpty,
            let label = node["label"] as? String,
            let kind = node["kind"] as? String,
            ["subagent", "workflow", "step", "host-step"].contains(kind),
            let state = node["state"] as? String,
            ["queued", "running", "complete", "failed", "partial", "paused", "stopped", "rejected"]
                .contains(state)
        else { return nil }
        for key in ["agent", "model", "thinking", "runId", "progressText"] {
            if let value = node[key], !(value is String) { return nil }
        }
        for key in ["startedAt", "updatedAt", "endedAt", "progressUpdatedAt"] {
            if let value = node[key], count(value) == nil { return nil }
        }
        var activity: [String: Any] = [:]
        if let value = node["activity"] {
            guard let object = value as? [String: Any] else { return nil }
            for key in ["state", "currentTool"] {
                if let value = object[key], !(value is String) { return nil }
            }
            for key in ["lastActivityAt", "currentToolStartedAt", "turnCount", "toolCount"] {
                if let value = object[key], count(value) == nil { return nil }
            }
            activity = object
        }
        var children: [Node] = []
        if let value = node["children"] {
            guard let values = value as? [Any], values.count <= 8 else { return nil }
            for value in values {
                guard let child = readNode(value, depth: depth + 1, budget: &budget) else {
                    return nil
                }
                children.append(child)
            }
        }
        return Node(
            id: id, label: plainText(label), state: state,
            agent: (node["agent"] as? String).map(plainText),
            progressText: (node["progressText"] as? String).map(plainText),
            activityState: (activity["state"] as? String).map(plainText),
            currentTool: (activity["currentTool"] as? String).map(plainText), children: children)
    }

    private static func plainText(_ text: String) -> String {
        text.replacingOccurrences(
            of: #"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]"#,
            with: "", options: .regularExpression)
    }
}
