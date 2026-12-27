import Foundation

indirect enum LogJSON: Codable, Equatable {
    case object([String: LogJSON])
    case array([LogJSON])
    case string(String)
    case number(Double)
    case bool(Bool)
    case null

    init(from decoder: any Decoder) throws {
        let value = try decoder.singleValueContainer()
        if value.decodeNil() {
            self = .null
        } else if let object = try? value.decode([String: LogJSON].self) {
            self = .object(object)
        } else if let array = try? value.decode([LogJSON].self) {
            self = .array(array)
        } else if let string = try? value.decode(String.self) {
            self = .string(string)
        } else if let bool = try? value.decode(Bool.self) {
            self = .bool(bool)
        } else {
            self = .number(try value.decode(Double.self))
        }
    }

    func encode(to encoder: any Encoder) throws {
        var value = encoder.singleValueContainer()
        switch self {
        case .object(let object): try value.encode(object)
        case .array(let array): try value.encode(array)
        case .string(let string): try value.encode(string)
        case .number(let number): try value.encode(number)
        case .bool(let bool): try value.encode(bool)
        case .null: try value.encodeNil()
        }
    }

    subscript(_ key: String) -> LogJSON {
        if case .object(let object) = self { return object[key] ?? .null }
        return .null
    }
    var string: String? {
        if case .string(let value) = self { return value }
        return nil
    }
    var bool: Bool? {
        if case .bool(let value) = self { return value }
        return nil
    }
    var array: [LogJSON]? {
        if case .array(let value) = self { return value }
        return nil
    }
    var text: String {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes]
        return (try? encoder.encode(self)).flatMap { String(data: $0, encoding: .utf8) } ?? "null"
    }
}

enum PiText {
    static func clean(_ text: String) -> String {
        text.replacingOccurrences(
            of: "\u{1b}\\][^\u{7}\u{1b}]*(?:\u{7}|\u{1b}\\\\)", with: "",
            options: .regularExpression
        )
        .replacingOccurrences(
            of: "\u{1b}\\[[0-?]*[ -/]*[@-~]", with: "", options: .regularExpression
        )
        .replacingOccurrences(of: "\r\n", with: "\n")
        .components(separatedBy: "\n").map { $0.components(separatedBy: "\r").last ?? "" }.joined(
            separator: "\n")
    }
}

extension LogPage.Entry.Detail {
    var toolCallID: String? {
        let id = toolType == "pi_json" ? event?["toolCallId"].string : raw["toolCallId"].string
        return id?.isEmpty == false ? id : nil
    }
    var name: String? { raw["name"].string ?? event?["toolName"].string }
    var input: LogJSON? { raw["input"] == .null ? nil : raw["input"] }
    var output: String? { raw["output"].string }
    var isError: Bool { raw["is_error"].bool ?? raw["isError"].bool ?? false }
    var event: LogJSON? { raw["event"] == .null ? nil : raw["event"] }

    var isTool: Bool {
        guard toolCallID != nil else { return false }
        return toolType == "tool_use" || toolType == "tool_result"
            || (toolType == "pi_json" && event?["type"].string == "tool_execution_update")
    }

    var widget: (key: String, lines: [String])? {
        guard toolType == "pi_json", let event,
            event["type"].string == "extension_ui_request", event["method"].string == "setWidget",
            let key = event["widgetKey"].string, !key.isEmpty, key.count <= 2048
        else { return nil }
        if event["widgetLines"] == .null { return (key, []) }
        guard let values = event["widgetLines"].array else { return nil }
        let lines = values.compactMap(\.string)
        return lines.count == values.count ? (key, lines) : nil
    }
}

struct PiToolState: Identifiable {
    var id: String
    let scope: String
    let callID: String
    let restart: LogPage.Entry?
    var name: String
    var call: LogPage.Entry?
    var output: LogPage.Entry?
    var priority = -1
    var events: [LogPage.Entry] = []
    var eventCount = 0

    var title: String { PiText.clean(call?.detail?.input?["command"].string ?? name) }
    var status: String { priority == 3 ? "failed" : priority == 2 ? "completed" : "running" }
    var outputText: String { PiText.clean(output?.detail?.output ?? "") }

    func sharesRun(with other: PiToolState) -> Bool {
        guard scope == other.scope, callID == other.callID else { return false }
        let keys = Set(events.compactMap(\.key))
        return other.events.contains { $0.key.map(keys.contains) == true }
    }
}

struct PiWidgetState: Identifiable {
    let id: String
    let scope: String
    let key: String
    var entry: LogPage.Entry
    var sourceLines: [String]
    var snapshot: PiSubagentSnapshot? { PiSubagentSnapshot.parse(sourceLines) }
    var lines: [String] { sourceLines.prefix(64).map { PiText.clean(String($0.prefix(2048))) } }
    var truncated: Bool { sourceLines.count > 64 || sourceLines.contains { $0.count > 2048 } }
}

struct PiStreamState {
    enum Reference: Hashable {
        case tool(String)
        case widget(String)
    }

    private(set) var tools: [PiToolState] = []
    private(set) var widgets: [PiWidgetState] = []
    private var calls: [String: [String: String]] = [:]
    private var widgetUpdates: [(scope: String, key: String, entry: LogPage.Entry)] = []
    private var restarts: [(scope: String, entry: LogPage.Entry)] = []

    static func recognizes(_ entry: LogPage.Entry) -> Bool {
        entry.detail?.isTool == true || entry.detail?.widget != nil
    }

    @discardableResult
    mutating func ingest(
        _ entry: LogPage.Entry, scope explicitScope: String? = nil, anchor: String? = nil
    ) -> Reference? {
        let scope = explicitScope ?? entry.agentId ?? ""
        let anchor = anchor ?? entry.key ?? UUID().uuidString
        if entry.detail == nil && entry.line.hasPrefix("[pi] Starting:") {
            calls[scope] = [:]
            widgets.removeAll { $0.scope == scope }
            widgetUpdates.removeAll { $0.scope == scope }
            restarts.removeAll { $0.scope == scope }
            restarts.append((scope, entry))
            return nil
        }
        guard let detail = entry.detail else { return nil }
        if let widget = detail.widget {
            widgetUpdates.removeAll { $0.scope == scope && $0.key == widget.key }
            widgetUpdates.append((scope, widget.key, entry))
            let index = widgets.firstIndex { $0.scope == scope && $0.key == widget.key }
            if widget.lines.isEmpty {
                if let index { widgets.remove(at: index) }
                return nil
            }
            if let index {
                widgets[index].entry = entry
                widgets[index].sourceLines = widget.lines
                return .widget(widgets[index].id)
            }
            let value = PiWidgetState(
                id: scope + "\n" + anchor, scope: scope, key: widget.key, entry: entry,
                sourceLines: widget.lines)
            widgets.append(value)
            return .widget(value.id)
        }
        guard detail.isTool, let callID = detail.toolCallID else { return nil }
        let id = calls[scope]?[callID]
        let index: Int
        if let found = tools.firstIndex(where: { $0.id == id }) {
            index = found
        } else {
            let value = PiToolState(
                id: scope + "\n" + anchor, scope: scope, callID: callID,
                restart: restarts.last(where: { $0.scope == scope })?.entry,
                name: detail.name ?? "Tool"
            )
            tools.append(value)
            index = tools.count - 1
            calls[scope, default: [:]][callID] = value.id
        }
        tools[index].events.append(entry)
        tools[index].eventCount += 1
        let isCall = detail.toolType == "tool_use"
        let isResult = detail.toolType == "tool_result"
        let priority = isResult ? (detail.isError ? 3 : 2) : isCall ? 1 : 0
        if isCall { tools[index].call = entry }
        if let name = detail.name { tools[index].name = name }
        if (isResult && priority >= tools[index].priority)
            || (!isCall && !isResult && tools[index].priority < 2)
        {
            tools[index].output = entry
        }
        tools[index].priority = max(priority, tools[index].priority)
        return .tool(tools[index].id)
    }

    // Retain current state independently of the raw 50-line transport buffer.
    mutating func limitLiveHistory() {
        tools = Array(tools.suffix(50))
        for index in tools.indices { tools[index].events = Array(tools[index].events.suffix(50)) }
        widgetUpdates = Array(widgetUpdates.suffix(32))
        widgets.removeAll { widget in
            !widgetUpdates.contains { $0.scope == widget.scope && $0.key == widget.key }
        }
        // Empty-run boundaries must survive an in-flight pre-restart REST snapshot.
        let scopes = Set(
            tools.map(\.scope) + widgetUpdates.map(\.scope) + restarts.suffix(32).map(\.scope))
        restarts.removeAll { !scopes.contains($0.scope) }
        let ids = Set(tools.map(\.id))
        calls = calls.mapValues { $0.filter { ids.contains($0.value) } }.filter {
            !$0.value.isEmpty
        }
    }

    static func replay(_ saved: [LogPage.Entry], live: PiStreamState? = nil) -> PiStreamState {
        var entries = saved
        if let live {
            for tool in live.tools {
                if let restart = tool.restart { entries.append(restart) }
                if let call = tool.call { entries.append(call) }
                if let output = tool.output { entries.append(output) }
                entries += tool.events
            }
            entries += live.widgetUpdates.map(\.entry)
            entries += live.restarts.map(\.entry)
        }
        let dated: [(index: Int, entry: LogPage.Entry, date: Date)] = entries.enumerated().map {
            index, entry in
            var date = Date.distantFuture
            if let value = entry.timestamp {
                let format = Date.ISO8601FormatStyle(
                    includingFractionalSeconds: value.contains("."))
                date = (try? format.parse(value)) ?? .distantFuture
            }
            return (index, entry, date)
        }
        let sorted = dated.sorted { $0.date == $1.date ? $0.index < $1.index : $0.date < $1.date }
        var state = PiStreamState()
        var seen = Set<String>()
        for (_, entry, _) in sorted {
            if let key = entry.key, !seen.insert(key).inserted { continue }
            state.ingest(entry)
        }
        if let live {
            for index in state.tools.indices {
                if let previous = live.tools.first(where: { $0.sharesRun(with: state.tools[index]) }
                ) {
                    let current = state.tools[index]
                    state.tools[index].id = previous.id
                    state.tools[index].eventCount = max(current.eventCount, previous.eventCount)
                    if state.calls[current.scope]?[current.callID] == current.id {
                        state.calls[current.scope]?[current.callID] = previous.id
                    }
                }
            }
        }
        return state
    }
}

struct PiConversationRow: Identifiable {
    let message: ChatLine
    var tool: PiToolState?
    var widget: PiWidgetState?
    var preservedID: String?
    var id: String { preservedID ?? message.id }

    static func project(_ messages: [ChatLine], preserving previous: [PiConversationRow] = [])
        -> [PiConversationRow]
    {
        var state = PiStreamState()
        var seen = Set<PiStreamState.Reference>()
        var rows: [(ChatLine, PiStreamState.Reference?)] = []
        for message in messages {
            guard message.source == "worker", let task = message.taskId else {
                rows.append((message, nil))
                continue
            }
            let entry = LogPage.Entry(
                line: message.content, timestamp: message.createdAt, level: message.level,
                detail: message.detail, agentId: message.fromAgent)
            let reference = state.ingest(
                entry, scope: task + "\n" + (message.fromAgent ?? "worker"), anchor: message.id)
            if let reference {
                if seen.insert(reference).inserted { rows.append((message, reference)) }
            } else if !PiStreamState.recognizes(entry) {
                rows.append((message, nil))
            }
        }
        let tools = Dictionary(uniqueKeysWithValues: state.tools.map { ($0.id, $0) })
        let widgets = Dictionary(uniqueKeysWithValues: state.widgets.map { ($0.id, $0) })
        return rows.compactMap { message, reference in
            switch reference {
            case .tool(let id):
                return tools[id].map { PiConversationRow(message: message, tool: $0) }
            case .widget(let id):
                return widgets[id].map { PiConversationRow(message: message, widget: $0) }
            case nil: return PiConversationRow(message: message)
            }
        }.map { row in
            var row = row
            if let tool = row.tool,
                let old = previous.first(where: { $0.tool?.sharesRun(with: tool) == true })
            {
                row.preservedID = old.id
            } else if let widget = row.widget,
                let old = previous.first(where: {
                    $0.widget?.scope == widget.scope && $0.widget?.key == widget.key
                        && ($0.widget?.id == widget.id
                            || (widget.entry.key != nil && $0.widget?.entry.key == widget.entry.key))
                })
            {
                row.preservedID = old.id
            }
            return row
        }
    }
}
