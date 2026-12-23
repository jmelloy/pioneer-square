import Foundation

func checkMarkdown() throws {
    let source = "**Passed** with `pytest`\n\n[Pull request](https://github.com/a/b/pull/1)"
    let rendered = MarkdownText.parse(source)
    precondition(String(rendered.characters) == "Passed with pytest\n\nPull request")
    precondition(
        rendered.runs.contains {
            $0.inlinePresentationIntent?.contains(.stronglyEmphasized) == true
        })
    precondition(rendered.runs.contains { $0.inlinePresentationIntent?.contains(.code) == true })
    precondition(rendered.runs.contains { $0.link == URL(string: "https://github.com/a/b/pull/1") })
    precondition(
        String(MarkdownText.parse("Unclosed **markup\nnext line").characters)
            == "Unclosed **markup\nnext line")

    for link in ["javascript:alert(1)", "data:text/html,unsafe", "pioneersquare://oauth/callback"] {
        precondition(MarkdownText.parse("[unsafe](\(link))").runs.allSatisfy { $0.link == nil })
    }

    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    for sender in ["foreman", "a-worker", "user", "system"] {
        let chat = try decoder.decode(
            ChatLine.self,
            from: Data(
                """
                {"id":1,"content":"**Passed**","from_agent":"\(sender)","created_at":"now"}
                """.utf8))
        precondition(chat.usesMarkdown == (sender != "user" && sender != "system"))
    }
    let tool = try decoder.decode(
        ChatLine.self,
        from: Data(
            #"{"id":2,"content":"**raw**","from_agent":"foreman","role":"tool_result","created_at":"now"}"#
                .utf8))
    precondition(!tool.usesMarkdown)

    for (json, markdown) in [
        (#"{"line":"**Passed**"}"#, true),
        (#"{"line":"**Passed**","level":"claude"}"#, true),
        (#"{"line":"[thinking] **plan**"}"#, true),
        (#"{"line":"[worker] **status**"}"#, false),
        (#"{"line":"**status**","level":"worker"}"#, false),
        (#"{"line":"**login**","level":"auth"}"#, false),
        (#"{"line":"✓ **tool**","level":"claude"}"#, false),
        (#"{"line":"  → **tool**"}"#, false),
        (
            #"{"line":"[Report](https://example.org)","detail":{"toolType":"assistant_message"}}"#,
            true
        ),
        (#"{"line":"**raw**","detail":{"toolType":"tool_result"}}"#, false),
        (#"{"line":"**raw**","detail":{"toolType":"tool_use"}}"#, false),
        (#"{"line":""}"#, false),
    ] {
        let entry = try decoder.decode(LogPage.Entry.self, from: Data(json.utf8))
        precondition(entry.usesMarkdown == markdown, json)
    }
}
