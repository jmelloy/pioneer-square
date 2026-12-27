import Foundation

func checkPiSubagents() throws {
    let prefix = "PI_SUBAGENT_ASYNC_JSON:"
    let leaf: [String: Any] = [
        "id": "step-1", "kind": "step", "label": "Check", "state": "running",
    ]
    let child = leaf.merging([
        "activity": [
            "state": "needs_attention", "currentTool": "contact_supervisor",
            "lastActivityAt": 123, "currentToolStartedAt": 122, "turnCount": 2, "toolCount": 1,
        ],
        "progressText": "Waiting for a decision",
    ]) { _, new in new }
    let root: [String: Any] = [
        "id": "run-1", "kind": "subagent", "label": "Review", "state": "running",
        "agent": "reviewer", "model": "test-model", "thinking": "high", "runId": "run-1",
        "startedAt": 100, "updatedAt": 123, "progressUpdatedAt": 122, "children": [child],
    ]
    let caps: [String: Any] = [
        "maxRuns": 20, "maxChildrenPerNode": 8, "maxDepth": 3,
        "maxStringLength": 160, "maxSerializedBytes": 32768,
    ]
    let snapshot: [String: Any] = [
        "kind": "pi-subagents.async-status-snapshot", "version": 1, "generatedAt": 123,
        "caps": caps, "omitted": ["runs": 2, "children": 3, "byteLimitExceeded": true],
        "runs": [root],
    ]
    func lines(_ value: Any) -> [String] {
        [
            prefix
                + String(
                    decoding: try! JSONSerialization.data(
                        withJSONObject: value, options: [.sortedKeys, .fragmentsAllowed]),
                    as: UTF8.self)
        ]
    }
    func changed(_ key: String, _ value: Any) -> [String: Any] {
        snapshot.merging([key: value]) { _, new in new }
    }
    func reject(_ value: Any, _ reason: String) {
        precondition(PiSubagentSnapshot.parse(lines(value)) == nil, reason)
    }
    func node(_ key: String, _ value: Any) -> [String: Any] {
        changed("runs", [root.merging([key: value]) { _, new in new }])
    }

    let input = lines(snapshot)
    guard let parsed = PiSubagentSnapshot.parse(["Human readable heading"] + input) else {
        fatalError("Accept the producer's v1 subagent root and step child")
    }
    precondition(parsed == PiSubagentSnapshot.parse(input))
    precondition(parsed.omittedRuns == 2 && parsed.omittedChildren == 3 && parsed.byteLimitExceeded)
    precondition(parsed.runs.count == 1 && parsed.runs[0].id == "run-1")
    precondition(parsed.runs[0].label == "Review" && parsed.runs[0].agent == "reviewer")
    precondition(parsed.runs[0].state == "running" && parsed.runs[0].progressText == nil)
    precondition(parsed.runs[0].activityState == nil && parsed.runs[0].currentTool == nil)
    let step = parsed.runs[0].children[0]
    precondition(step.label == "Check" && step.state == "running" && step.children.isEmpty)
    precondition(
        step.activityState == "needs_attention" && step.currentTool == "contact_supervisor")
    precondition(step.progressText == "Waiting for a decision" && step.agent == nil)
    for kind in ["subagent", "workflow", "step", "host-step"] {
        precondition(PiSubagentSnapshot.parse(lines(node("kind", kind))) != nil)
    }
    for state in [
        "queued", "running", "complete", "failed", "partial", "paused", "stopped", "rejected",
    ] {
        precondition(PiSubagentSnapshot.parse(lines(node("state", state))) != nil)
    }
    precondition(PiSubagentSnapshot.parse(lines(changed("runs", [])))?.runs.isEmpty == true)

    for bad in [
        [], ["plain text"], [prefix + "{"], input + input,
        Array(repeating: "heading", count: 64) + input, [" " + input[0]],
    ] {
        precondition(PiSubagentSnapshot.parse(bad) == nil)
    }
    precondition(PiSubagentSnapshot.parse(Array(repeating: "heading", count: 63) + input) != nil)
    for (key, value) in [
        ("kind", "future"), ("version", 2), ("version", true), ("version", "1"),
        ("generatedAt", NSNull()), ("generatedAt", -1), ("generatedAt", 1.5),
        ("generatedAt", true), ("generatedAt", 9_007_199_254_740_992 as Int64),
        ("caps", NSNull()), ("caps", [:]), ("omitted", NSNull()),
        ("runs", [:]), ("runs", [NSNull()]),
    ] as [(String, Any)] {
        reject(changed(key, value), "Reject malformed \(key): \(value)")
    }
    var missing = snapshot
    missing.removeValue(forKey: "omitted")
    reject(missing, "Omission metadata is required")
    for key in caps.keys {
        for bad in [-1, 1.5, true, "3", NSNull()] as [Any] {
            reject(
                changed("caps", caps.merging([key: bad]) { _, new in new }), "Validate cap \(key)")
        }
    }
    for omitted in [
        ["runs": -1, "children": 0, "byteLimitExceeded": false],
        ["runs": false, "children": 0, "byteLimitExceeded": false],
        ["runs": 0, "children": 1.5, "byteLimitExceeded": false],
        ["runs": 0, "children": 0, "byteLimitExceeded": 1],
        ["runs": 0, "children": 0],
    ] as [[String: Any]] {
        reject(changed("omitted", omitted), "Validate omission metadata")
    }
    for (key, value) in [
        ("id", ""), ("id", 1), ("label", NSNull()), ("kind", "unknown"), ("kind", ["step"]),
        ("state", "needs_attention"), ("children", NSNull()), ("activity", []),
        ("activity", ["currentTool": []]), ("activity", ["state": NSNull()]),
    ] as [(String, Any)] {
        reject(node(key, value), "Validate node \(key)")
    }
    for key in ["agent", "model", "thinking", "runId", "progressText"] {
        reject(node(key, NSNull()), "Validate optional string \(key)")
    }
    for key in ["startedAt", "updatedAt", "endedAt", "progressUpdatedAt"] {
        reject(node(key, -1), "Validate optional timestamp \(key)")
    }
    for key in ["lastActivityAt", "currentToolStartedAt", "turnCount", "toolCount"] {
        reject(node("activity", [key: 1.5]), "Validate activity count \(key)")
    }
    precondition(
        PiSubagentSnapshot.parse(lines(changed("generatedAt", 9_007_199_254_740_991 as Int64)))
            != nil)

    let safeText = "<img src=x> **literal** [link](javascript:alert(1))"
    let styled =
        "\u{1b}[32m\(safeText)\u{1b}[0m\u{1b}]0;hidden\u{7}\u{1b}]8;;https://example.org\u{1b}\\visible\u{1b}]8;;\u{1b}\\"
    let safeNode = root.merging([
        "label": styled, "agent": styled, "progressText": styled,
        "activity": ["state": styled, "currentTool": styled],
    ]) { _, new in new }
    let safe = PiSubagentSnapshot.parse(lines(changed("runs", [safeNode])))!.runs[0]
    for text in [safe.label, safe.agent, safe.progressText, safe.activityState, safe.currentTool] {
        precondition(
            text == safeText + "visible", "Strip decoded CSI/OSC only; preserve plain markup")
    }
    let escaped = #"literal \u001b[31m and \"quote\""#
    precondition(PiSubagentSnapshot.parse(lines(node("label", escaped)))?.runs[0].label == escaped)

    for text in [String(repeating: "x", count: 2048), String(repeating: "😀", count: 1024)] {
        precondition(PiSubagentSnapshot.parse(lines(node("label", text))) != nil)
    }
    for text in [String(repeating: "x", count: 2049), String(repeating: "😀", count: 1025)] {
        reject(changed("unknown", text), "Use the frontend's UTF-16 string limit")
    }
    reject(changed("unknown", Array(repeating: 0, count: 65)), "Unknown arrays are bounded")
    reject(
        changed("unknown", Dictionary(uniqueKeysWithValues: (0..<65).map { (String($0), 0) })),
        "Unknown object properties are bounded")
    reject(changed(String(repeating: "k", count: 2049), 0), "Unknown keys are bounded")
    var metadata: Any = 0
    for _ in 0..<15 { metadata = ["nested": metadata] }
    precondition(PiSubagentSnapshot.parse(lines(changed("unknown", metadata))) != nil)
    metadata = ["nested": metadata]
    reject(changed("unknown", metadata), "Unknown metadata depth is bounded")
    reject(
        changed("unknown", Array(repeating: Array(repeating: 0, count: 64), count: 64)),
        "Unknown metadata node budget is bounded")
    precondition(PiSubagentSnapshot.parse([prefix + String(repeating: " ", count: 65537)]) == nil)
    let multibyte = lines(
        changed("padding", Array(repeating: String(repeating: "界", count: 1000), count: 40)))
    precondition(multibyte[0].utf16.count < 65536 && multibyte[0].utf8.count > 65536)
    precondition(PiSubagentSnapshot.parse(multibyte) == nil, "Limit serialized UTF-8 bytes")
    let padded =
        input[0] + String(repeating: " ", count: 65536 - (input[0].utf8.count - prefix.utf8.count))
    precondition(PiSubagentSnapshot.parse([padded]) != nil)
    precondition(PiSubagentSnapshot.parse([padded + " "]) == nil)

    var deep = leaf
    for _ in 0..<3 { deep = leaf.merging(["children": [deep]]) { _, new in new } }
    precondition(PiSubagentSnapshot.parse(lines(changed("runs", [deep]))) != nil)
    deep = leaf.merging(["children": [deep]]) { _, new in new }
    reject(changed("runs", [deep]), "Root depth is zero; reject depth four")
    let eightChildren = leaf.merging(["children": Array(repeating: leaf, count: 8)]) { _, new in new
    }
    precondition(
        PiSubagentSnapshot.parse(lines(changed("runs", Array(repeating: leaf, count: 20)))) != nil)
    precondition(PiSubagentSnapshot.parse(lines(changed("runs", [eightChildren]))) != nil)
    reject(changed("runs", Array(repeating: leaf, count: 21)), "Limit root runs")
    reject(node("children", Array(repeating: leaf, count: 9)), "Limit children per node")
    let wide = leaf.merging(["children": Array(repeating: eightChildren, count: 8)]) { _, new in new
    }
    var nodes =
        Array(repeating: wide, count: 3) + Array(repeating: eightChildren, count: 4) + [leaf]
    precondition(PiSubagentSnapshot.parse(lines(changed("runs", nodes))) != nil, "Accept 256 nodes")
    nodes.append(leaf)
    reject(changed("runs", nodes), "Reject 257 nodes independently of depth and width")
    let generousCaps = Dictionary(
        uniqueKeysWithValues: caps.keys.map { ($0, 9_007_199_254_740_991 as Int64) })
    reject(
        changed("caps", generousCaps).merging(["runs": Array(repeating: leaf, count: 21)]) {
            _, new in
            new
        }, "Do not trust advertised caps")
    let tinyCaps = Dictionary(uniqueKeysWithValues: caps.keys.map { ($0, 0) })
    precondition(
        PiSubagentSnapshot.parse(lines(changed("caps", tinyCaps))) != nil,
        "Caps are metadata, not host limits")
}
