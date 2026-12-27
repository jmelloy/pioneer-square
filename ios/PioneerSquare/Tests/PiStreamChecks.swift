import Foundation

func piLog(_ value: [String: Any]) throws -> LogPage.Entry {
    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    return try decoder.decode(
        LogPage.Entry.self, from: JSONSerialization.data(withJSONObject: value))
}

func checkPiStreams() throws {
    let call = try piLog([
        "id": "call-log", "line": "bash", "timestamp": "2026-01-01T00:00:00Z", "agent_id": "a1",
        "data": NSNull(),
        "detail": [
            "toolType": "tool_use", "name": "bash", "toolCallId": "call-1",
            "input": ["command": "npm test"],
        ],
    ])
    let update = try piLog([
        "line": "running", "timestamp": "2026-01-01T00:00:01Z", "agent_id": "a1",
        "detail": [
            "toolType": "pi_json",
            "event": ["type": "tool_execution_update", "toolCallId": "call-1", "toolName": "bash"],
            "output": "first",
        ],
    ])
    let end = try piLog([
        "line": "done", "timestamp": "2026-01-01T00:00:02Z", "agent_id": "a1",
        "detail": [
            "toolType": "tool_result", "name": "bash", "toolCallId": "call-1", "output": "denied",
            "is_error": true,
        ],
    ])
    precondition(call.detail?.toolCallID == "call-1")
    precondition(call.detail?.input?["command"].string == "npm test")
    var state = PiStreamState()
    let first = state.ingest(call)
    precondition(state.ingest(update) == first)
    precondition(state.tools.count == 1 && state.tools[0].outputText == "first")
    state.ingest(end)
    state.ingest(update)
    precondition(state.tools[0].status == "failed" && state.tools[0].outputText == "denied")
    precondition(state.tools[0].title == "npm test")
    precondition(state.tools[0].events.count == 4)

    let restart = LogPage.Entry(
        line: "[pi] Starting: new run", timestamp: "2026-01-01T00:00:03Z", agentId: "a1")
    state.ingest(restart)
    let nextCall = LogPage.Entry(
        line: call.line, timestamp: "2026-01-01T00:00:04Z", detail: call.detail,
        agentId: "a1")
    precondition(state.ingest(nextCall) != first && state.tools.count == 2)

    let legacy = try piLog([
        "line": "legacy",
        "detail": ["toolType": "tool_result", "name": "bash", "output": "legacy"],
    ])
    precondition(!PiStreamState.recognizes(legacy))
    precondition(state.ingest(legacy) == nil)

    let widget = try piLog([
        "line": "widget", "timestamp": "2026-01-01T00:00:04Z", "agent_id": "a1",
        "detail": [
            "toolType": "pi_json",
            "event": [
                "type": "extension_ui_request", "method": "setWidget", "widgetKey": "custom",
                "widgetLines": ["old"],
            ],
        ],
    ])
    state.ingest(widget)
    var latest = widget
    latest.detail = try piLog([
        "line": "widget",
        "detail": [
            "toolType": "pi_json",
            "event": [
                "type": "extension_ui_request", "method": "setWidget", "widgetKey": "custom",
                "widgetLines": ["latest"],
            ],
        ],
    ]).detail
    state.ingest(latest)
    precondition(state.widgets.count == 1 && state.widgets[0].lines == ["latest"])
    var other = widget
    other.agentId = "a2"
    state.ingest(other)
    precondition(state.widgets.count == 2)
    state.ingest(restart)
    precondition(state.widgets.count == 1 && state.widgets[0].lines == ["old"])
    let clear = try piLog([
        "line": "clear", "agent_id": "a2",
        "detail": [
            "toolType": "pi_json",
            "event": [
                "type": "extension_ui_request", "method": "setWidget", "widgetKey": "custom",
            ],
        ],
    ])
    state.ingest(clear)
    precondition(state.widgets.isEmpty)

    var live = PiStreamState()
    live.ingest(call)
    live.ingest(end)
    for i in 0..<100 {
        live.ingest(LogPage.Entry(line: "ordinary \(i)", timestamp: nil))
        live.limitLiveHistory()
    }
    precondition(live.tools.first?.outputText == "denied")
    let merged = PiStreamState.replay([update], live: live)
    precondition(merged.tools.count == 1 && merged.tools[0].status == "failed")
    precondition(merged.tools[0].title == "npm test")

    var completed = PiStreamState.replay([call, end])
    let completedID = completed.tools[0].id
    for i in 0..<60 {
        completed.ingest(
            LogPage.Entry(
                line: "late progress", timestamp: String(format: "2026-01-01T00:01:%02dZ", i),
                detail: update.detail, agentId: "a1"))
        completed.limitLiveHistory()
    }
    precondition(completed.tools[0].events.count == 50 && completed.tools[0].eventCount == 62)
    let recovered = PiStreamState.replay([], live: completed)
    precondition(recovered.tools[0].id == completedID && recovered.tools[0].outputText == "denied")
    precondition(recovered.tools[0].status == "failed")

    var resultOnly = PiStreamState()
    resultOnly.ingest(end)
    let partialID = resultOnly.tools[0].id
    let backfilled = PiStreamState.replay([call, end], live: resultOnly)
    precondition(
        backfilled.tools[0].id == partialID,
        "Backfilling the input must preserve an already-visible tool card identity")

    var restarted = PiStreamState()
    restarted.ingest(
        LogPage.Entry(
            line: "[pi] Starting: new run", timestamp: "2026-01-01T00:00:05Z", agentId: "a1"))
    restarted.limitLiveHistory()
    precondition(
        PiStreamState.replay([widget], live: restarted).widgets.isEmpty,
        "A restart received before REST hydration must suppress pre-restart widgets")
    restarted.ingest(
        LogPage.Entry(
            line: call.line, timestamp: "2026-01-01T00:00:06Z", detail: call.detail, agentId: "a1"))
    let restartedTools = PiStreamState.replay([call, end], live: restarted)
    precondition(
        restartedTools.tools.count == 2 && restartedTools.tools.last?.status == "running",
        "A reused call ID after restart must not inherit an old failure")
    var widgetOnly = PiStreamState()
    widgetOnly.ingest(widget)
    widgetOnly.ingest(
        LogPage.Entry(
            line: "[pi] Starting: new run", timestamp: "2026-01-01T00:00:05Z", agentId: "a1"))
    widgetOnly.limitLiveHistory()
    precondition(PiStreamState.replay([widget], live: widgetOnly).widgets.isEmpty)

    var threeRuns = PiStreamState.replay([call, end])
    threeRuns.ingest(restart)
    threeRuns.ingest(nextCall)
    threeRuns.ingest(
        try piLog([
            "line": "second done", "timestamp": "2026-01-01T00:00:05Z", "agent_id": "a1",
            "detail": [
                "toolType": "tool_result", "name": "bash", "toolCallId": "call-1",
                "output": "passed",
            ],
        ]))
    threeRuns.ingest(
        LogPage.Entry(
            line: "[pi] Starting: third run", timestamp: "2026-01-01T00:00:06Z", agentId: "a1"))
    threeRuns.ingest(
        LogPage.Entry(
            line: call.line, timestamp: "2026-01-01T00:00:07Z", detail: call.detail, agentId: "a1"))
    threeRuns.limitLiveHistory()
    let replayedRuns = PiStreamState.replay([], live: threeRuns)
    precondition(
        replayedRuns.tools.map(\.status) == ["failed", "completed", "running"],
        "REST hydration must retain intervening boundaries between all retained runs")
    precondition(replayedRuns.tools.map(\.id) == threeRuns.tools.map(\.id))

    var cleared = PiStreamState()
    cleared.ingest(other)
    cleared.ingest(clear)
    precondition(
        PiStreamState.replay([other], live: cleared).widgets.isEmpty,
        "A retained clear must not resurrect a saved widget")
    let malformed = try piLog([
        "line": "unknown widget",
        "detail": [
            "toolType": "pi_json",
            "event": [
                "type": "extension_ui_request", "method": "setWidget", "widgetKey": "custom",
                "widgetLines": [1],
            ],
        ],
    ])
    precondition(!PiStreamState.recognizes(malformed))
    let unknown = try piLog([
        "line": "unknown tool",
        "detail": [
            "toolType": "custom",
            "future": ["value": 12, "enabled": true, "list": [NSNull(), "safe"]],
        ],
    ])
    let raw = try JSONDecoder().decode(LogJSON.self, from: Data(unknown.detail!.raw.text.utf8))
    precondition(raw == unknown.detail!.raw && raw["future"]["list"].array?.count == 2)
    precondition(raw["missing"].string == nil && raw["future"].bool == nil)
    for i in 0..<60 {
        completed.ingest(
            try piLog([
                "line": "call \(i)",
                "detail": ["toolType": "tool_use", "name": "read", "toolCallId": "call-\(i)"],
            ]))
        completed.limitLiveHistory()
    }
    precondition(completed.tools.count == 50)
    var limitedWidgets = PiStreamState()
    limitedWidgets.ingest(widget)
    for i in 0..<33 {
        limitedWidgets.ingest(
            try piLog([
                "line": "clear \(i)",
                "detail": [
                    "toolType": "pi_json",
                    "event": [
                        "type": "extension_ui_request", "method": "setWidget",
                        "widgetKey": "unused-\(i)",
                    ],
                ],
            ]))
        limitedWidgets.limitLiveHistory()
    }
    precondition(limitedWidgets.widgets.isEmpty)

    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    let messages = try decoder.decode(
        [ChatLine].self,
        from: Data(
            #"""
            [
              {"id":"m1","content":"bash","from_agent":"a1","source":"worker","task_id":"t1","created_at":"2026-01-01T00:00:00Z","detail":{"toolType":"tool_use","name":"bash","toolCallId":"same","input":{"command":"first"}}},
              {"id":"human","content":"Keep going","from_agent":"user","created_at":"2026-01-01T00:00:01Z"},
              {"id":"m2","content":"bash","from_agent":"a1","source":"worker","task_id":"t2","created_at":"2026-01-01T00:00:02Z","detail":{"toolType":"tool_use","name":"bash","toolCallId":"same","input":{"command":"second"}}},
              {"id":"m3","content":"done","from_agent":"a1","source":"worker","task_id":"t1","created_at":"2026-01-01T00:00:03Z","detail":{"toolType":"tool_result","name":"bash","toolCallId":"same","output":"passed"}}
            ]
            """#.utf8))
    let rows = PiConversationRow.project(messages)
    precondition(rows.count == 3 && rows[0].tool?.outputText == "passed")
    precondition(rows[1].message.id == "human" && rows[2].tool?.title == "second")
    let partialRows = PiConversationRow.project([messages[3]])
    let backfilledRows = PiConversationRow.project(
        [messages[0], messages[3]], preserving: partialRows)
    precondition(
        backfilledRows[0].id == partialRows[0].id && backfilledRows[0].tool?.title == "first",
        "Loading older events from the same call must retain its expanded row identity")
    let withOlder = PiConversationRow.project(
        [
            try decoder.decode(
                ChatLine.self,
                from: Data(
                    #"{"id":"older","content":"older reply","from_agent":"user","created_at":"2025-01-01T00:00:00Z"}"#
                        .utf8))
        ] + messages)
    precondition(withOlder[1].id == rows[0].id)
    let widgetMessages = try decoder.decode(
        [ChatLine].self,
        from: Data(
            #"""
            [
              {"id":"w1","content":"widget","from_agent":"a1","source":"worker","task_id":"t1","created_at":"2026-01-01T00:00:00Z","detail":{"toolType":"pi_json","event":{"type":"extension_ui_request","method":"setWidget","widgetKey":"custom","widgetLines":["first"]}}},
              {"id":"w2","content":"widget","from_agent":"a1","source":"worker","task_id":"t1","created_at":"2026-01-01T00:00:01Z","detail":{"toolType":"pi_json","event":{"type":"extension_ui_request","method":"setWidget","widgetKey":"custom","widgetLines":["second"]}}},
              {"id":"w3","content":"widget","from_agent":"a1","source":"worker","task_id":"t1","created_at":"2026-01-01T00:00:02Z","detail":{"toolType":"pi_json","event":{"type":"extension_ui_request","method":"setWidget","widgetKey":"custom","widgetLines":["third"]}}}
            ]
            """#.utf8))
    let partialWidget = PiConversationRow.project([widgetMessages[1]])
    let backfilledWidget = PiConversationRow.project(
        Array(widgetMessages.prefix(2)), preserving: partialWidget)
    let updatedWidget = PiConversationRow.project(widgetMessages, preserving: backfilledWidget)
    precondition(backfilledWidget[0].id == partialWidget[0].id)
    precondition(
        updatedWidget[0].id == partialWidget[0].id && updatedWidget[0].widget?.lines == ["third"],
        "A widget update after backfill must keep its visible disclosure identity")
    precondition(PiText.clean("\u{1b}[31mhello\u{1b}[0m\r\n<script>") == "hello\n<script>")
}
