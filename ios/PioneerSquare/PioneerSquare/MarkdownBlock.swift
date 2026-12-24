import Foundation

/// The block layout SwiftUI `Text` cannot draw. Inline syntax stays in the strings.
/// Covers what GitHub comments commonly use; anything else remains a paragraph with its line breaks.
indirect enum MarkdownBlock: Equatable, Sendable {
    enum Column: Equatable, Sendable { case leading, center, trailing }

    case paragraph(String)
    case heading(level: Int, text: String)
    case code(String)
    case item(marker: String, depth: Int, text: String)
    case quote([MarkdownBlock])
    case table(header: [String], columns: [Column], rows: [[String]])
    case rule

    static func parse(_ content: String) -> [MarkdownBlock] {
        // GitHub bodies use CRLF, which Swift treats as a single character.
        let lines = content.replacingOccurrences(of: "\r\n", with: "\n")
            .split(separator: "\n", omittingEmptySubsequences: false).map(String.init)
        return parse(lines[...], quoteDepth: 0)
    }

    private static func parse(_ lines: ArraySlice<String>, quoteDepth: Int) -> [MarkdownBlock] {
        var blocks: [MarkdownBlock] = []
        var paragraph: [String] = []
        var index = lines.startIndex

        func flush() {
            if !paragraph.isEmpty { blocks.append(.paragraph(paragraph.joined(separator: "\n"))) }
            paragraph = []
        }

        while index < lines.endIndex {
            let line = lines[index]
            let text = line.trimmingCharacters(in: .whitespaces)

            if text.isEmpty {
                flush()
                index += 1
            } else if text.hasPrefix("<!--"),
                let end = lines[index...].firstIndex(where: { $0.contains("-->") }),
                lines[end].trimmingCharacters(in: .whitespaces).hasSuffix("-->")
            {
                // GitHub hides comments, such as task markers in issue bodies.
                flush()
                index = end + 1
            } else if let fence = fence(text) {
                flush()
                let indent = line.prefix { $0 == " " }.count
                var code: [String] = []
                index += 1
                while index < lines.endIndex {
                    let next = lines[index].trimmingCharacters(in: .whitespaces)
                    if next.hasPrefix(fence) && next.allSatisfy({ $0 == fence.first }) {
                        index += 1
                        break
                    }
                    let spaces = lines[index].prefix { $0 == " " }.count
                    code.append(String(lines[index].dropFirst(min(indent, spaces))))
                    index += 1
                }
                blocks.append(.code(code.joined(separator: "\n")))
            } else if let heading = heading(text) {
                flush()
                blocks.append(heading)
                index += 1
            } else if isRule(text) {
                flush()
                blocks.append(.rule)
                index += 1
            } else if text.hasPrefix(">") && quoteDepth < 4 {
                flush()
                var quoted: [String] = []
                while index < lines.endIndex {
                    let next = lines[index].trimmingCharacters(in: .whitespaces)
                    guard next.hasPrefix(">") else { break }
                    let body = next.dropFirst()
                    quoted.append(String(body.first == " " ? body.dropFirst() : body))
                    index += 1
                }
                blocks.append(.quote(parse(quoted[...], quoteDepth: quoteDepth + 1)))
            } else if let columns = columns(at: index, in: lines) {
                flush()
                let header = cells(line)
                var rows: [[String]] = []
                index += 2
                while index < lines.endIndex && lines[index].contains("|") {
                    let row = cells(lines[index])
                    rows.append(header.indices.map { $0 < row.count ? row[$0] : "" })
                    index += 1
                }
                blocks.append(.table(header: header, columns: columns, rows: rows))
            } else if let item = item(line),
                // As on GitHub, only "1." may start a numbered list in the middle of a paragraph.
                paragraph.isEmpty || item.marker == "•" || item.marker == "1."
            {
                flush()
                var body = [item.text]
                index += 1
                while index < lines.endIndex {
                    let next = lines[index]
                    let trimmed = next.trimmingCharacters(in: .whitespaces)
                    guard next.hasPrefix("  "), !trimmed.isEmpty, self.item(next) == nil,
                        fence(trimmed) == nil, !trimmed.hasPrefix(">"),
                        columns(at: index, in: lines) == nil
                    else { break }
                    body.append(trimmed)
                    index += 1
                }
                blocks.append(
                    .item(
                        marker: item.marker, depth: item.depth,
                        text: body.joined(separator: "\n")))
            } else {
                paragraph.append(line)
                index += 1
            }
        }
        flush()
        return blocks
    }

    private static func fence(_ text: String) -> String? {
        guard let mark = text.first, mark == "`" || mark == "~" else { return nil }
        let fence = text.prefix { $0 == mark }
        // A backtick later on the line means this is inline code, not a fence.
        guard fence.count >= 3, mark == "~" || !text.dropFirst(fence.count).contains("`")
        else { return nil }
        return String(fence)
    }

    private static func heading(_ text: String) -> MarkdownBlock? {
        let level = text.prefix { $0 == "#" }.count
        let rest = text.dropFirst(level)
        guard (1...6).contains(level), rest.first == " " else { return nil }
        return .heading(level: level, text: rest.trimmingCharacters(in: .whitespaces))
    }

    private static func isRule(_ text: String) -> Bool {
        let marks = text.filter { $0 != " " }
        guard marks.count >= 3, let first = marks.first, "-*_".contains(first) else { return false }
        return marks.allSatisfy { $0 == first }
    }

    private static func item(_ line: String) -> (marker: String, depth: Int, text: String)? {
        let indent = line.prefix { $0 == " " || $0 == "\t" }
        var rest = line.dropFirst(indent.count)
        var marker: String
        if let first = rest.first, "-*+".contains(first) {
            marker = "•"
            rest = rest.dropFirst()
        } else {
            let digits = rest.prefix { $0.isASCII && $0.isNumber }
            rest = rest.dropFirst(digits.count)
            guard (1...9).contains(digits.count), rest.first == "." || rest.first == ")" else {
                return nil
            }
            marker = "\(digits)."
            rest = rest.dropFirst()
        }
        guard rest.first == " " else { return nil }
        var text = rest.trimmingCharacters(in: .whitespaces)
        for (box, symbol) in [("[ ] ", "☐"), ("[x] ", "☑"), ("[X] ", "☑")] where text.hasPrefix(box)
        {
            marker = symbol
            text = String(text.dropFirst(box.count))
        }
        let width = indent.reduce(0) { $0 + ($1 == "\t" ? 4 : 1) }
        return (marker, min(width / 2, 4), text)
    }

    /// A table is a row followed by a delimiter row with the same number of cells.
    private static func columns(at index: Int, in lines: ArraySlice<String>) -> [Column]? {
        guard index + 1 < lines.endIndex, lines[index].contains("|"), lines[index + 1].contains("|")
        else { return nil }
        let delimiters = cells(lines[index + 1])
        guard delimiters.count == cells(lines[index]).count,
            delimiters.allSatisfy({ cell in
                cell.contains("-") && cell.allSatisfy { $0 == "-" || $0 == ":" }
            })
        else { return nil }
        return delimiters.map {
            if !$0.hasSuffix(":") { return .leading }
            return $0.hasPrefix(":") ? .center : .trailing
        }
    }

    private static func cells(_ line: String) -> [String] {
        var text = Substring(line.trimmingCharacters(in: .whitespaces))
        if text.hasPrefix("|") { text = text.dropFirst() }
        if text.hasSuffix("|") && !text.hasSuffix("\\|") { text = text.dropLast() }
        var cells = [""]
        var escaped = false
        for character in text {
            if character == "|" && !escaped {
                cells.append("")
            } else {
                if character == "|" { cells[cells.count - 1].removeLast() }
                cells[cells.count - 1].append(character)
            }
            escaped = character == "\\" && !escaped
        }
        return cells.map { $0.trimmingCharacters(in: .whitespaces) }
    }
}
