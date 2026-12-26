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

    checkMarkdownBlocks()

    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    for sender in ["foreman", "a-worker", "user", "system"] {
        let chat = try decoder.decode(
            ChatLine.self,
            from: Data(
                """
                {"id":"00000000000000000000000001","content":"**Passed**","from_agent":"\(sender)","created_at":"now"}
                """.utf8))
        precondition(chat.usesMarkdown == (sender != "user" && sender != "system"))
    }
    let tool = try decoder.decode(
        ChatLine.self,
        from: Data(
            #"{"id":"00000000000000000000000002","content":"**raw**","from_agent":"foreman","role":"tool_result","created_at":"now"}"#
                .utf8))
    precondition(!tool.usesMarkdown)

    for (sender, source, line, markdown) in [
        ("github", "github", "**GitHub comment**", true),
        ("w-1", "worker", "**Done**", true),
        ("w-1", "worker", "✓ # not a heading", false),
    ] {
        let chat = try decoder.decode(
            ChatLine.self,
            from: Data(
                """
                {"id":"00000000000000000000000003","content":"\(line)","from_agent":"\(sender)","source":"\(source)","created_at":"now"}
                """.utf8))
        precondition(chat.usesMarkdown == markdown, line)
    }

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

func checkMarkdownBlocks() {
    typealias Block = MarkdownBlock
    precondition(Block.parse("one\ntwo\n\nthree") == [.paragraph("one\ntwo"), .paragraph("three")])
    precondition(
        Block.parse("## Summary\r\n- one\r\n  more\r\n  - [x] two\r\n3. three\r\n---")
            == [
                .heading(level: 2, text: "Summary"),
                .item(marker: "•", depth: 0, text: "one\nmore"),
                .item(marker: "☑", depth: 1, text: "two"),
                .item(marker: "3.", depth: 0, text: "three"),
                .rule,
            ])
    precondition(
        Block.parse(
            "Results:\n| Check | Status | Time |\n|:--|:-:|--:|\n| a \\| b | **ok** |\nafter")
            == [
                .paragraph("Results:"),
                .table(
                    header: ["Check", "Status", "Time"],
                    columns: [.leading, .center, .trailing],
                    rows: [["a | b", "**ok**", ""]]),
                .paragraph("after"),
            ])
    precondition(
        Block.parse("a | b\n--- | ---\n1 | 2")
            == [.table(header: ["a", "b"], columns: [.leading, .leading], rows: [["1", "2"]])])
    for plain in [
        "a | b", "cat x | grep y\n---more", "#1796 is open", "-5 degrees",
        "Released in\n2026. Done", "```inline``` code",
    ] {
        precondition(Block.parse(plain) == [.paragraph(plain)], plain)
    }
    precondition(
        Block.parse("```sh\n# not a heading\n\n| x |\n```\nend")
            == [.code("# not a heading\n\n| x |"), .paragraph("end")])
    precondition(Block.parse("~~~\nunclosed") == [.code("unclosed")])
    precondition(
        Block.parse("> quoted\n> - item")
            == [.quote([.paragraph("quoted"), .item(marker: "•", depth: 0, text: "item")])])
    precondition(Block.parse("<!-- hidden\nmarker -->\nshown") == [.paragraph("shown")])
    precondition(Block.parse("<!-- unclosed") == [.paragraph("<!-- unclosed")])
}
