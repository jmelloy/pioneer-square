"""Make generated JSON string enums losslessly tolerate future server values."""

import re
import sys
from pathlib import Path

# shortcut: parse the pinned generator's declarations, fail on new raw-enum shapes on upgrade.
ENUM = re.compile(
    r"^(?P<indent>[ \t]*)(?P<prefix>(?:@\w+\s+)*(?:(?:public|internal|private|fileprivate)\s+)?)"
    r"enum\s+(?P<name>`[^`]+`|\w+)\s*:\s*(?P<protocols>[^{}]+)\{",
    re.MULTILINE,
)
CASE = re.compile(r'case\s+(?P<name>`[^`]+`|\w+)\s*=\s*(?P<raw>"(?:[^"\\\n]|\\.)*")')


def extend_enums(source: str) -> str:
    """Rewrite only raw String Codable enums; reject unsupported JSON enum declarations."""
    replacements = []
    for declaration in ENUM.finditer(source):
        protocols = [part.strip() for part in declaration["protocols"].split(",")]
        if not {"String", "Swift.String"}.intersection(protocols) or not {
            "Codable",
            "Decodable",
            "Swift.Codable",
            "Swift.Decodable",
        }.intersection(protocols):
            continue
        name = declaration["name"]
        if protocols not in (
            ["String", "Codable", "Hashable", "Sendable", "CaseIterable"],
            ["Swift.String", "Codable", "Hashable", "Sendable", "CaseIterable"],
        ):
            raise ValueError(f"Unsupported raw JSON enum {name}: {protocols}")
        indent = declaration["indent"]
        closing = re.search(
            r"^" + re.escape(indent) + r"\}", source[declaration.end() :], re.MULTILINE
        )
        if closing is None:
            raise ValueError(f"Unterminated raw JSON enum {name}")
        body_end = declaration.end() + closing.start()
        cases = []
        case_lines = []
        for line in source[declaration.end() : body_end].splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("///"):
                case_lines.append(line)
                continue
            case = CASE.fullmatch(stripped)
            if case is None or case["name"].strip("`") == "unknown":
                raise ValueError(f"Unsupported case in raw JSON enum {name}: {stripped}")
            cases.append((case["name"], case["raw"]))
            case_lines.append(f"{indent}    case {case['name']}")
        if not cases:
            raise ValueError(f"Empty raw JSON enum {name}")
        # Keep the generator's Swift literal verbatim; decoding it in Python changes escaping.
        initializer = "\n".join(
            f"{indent}        case {raw}: self = .{case}" for case, raw in cases
        )
        raw_values = "\n".join(f"{indent}        case .{case}: return {raw}" for case, raw in cases)
        all_cases = ", ".join(f".{case}" for case, _ in cases)
        prefix = declaration["prefix"]
        lines = "\n".join(case_lines).strip("\n")
        replacement = f"""{indent}{prefix}enum {name}: RawRepresentable, Codable, Hashable, Sendable, CaseIterable {{
{lines}
{indent}    case unknown(Swift.String)

{indent}    public init(rawValue: Swift.String) {{
{indent}        switch rawValue {{
{initializer}
{indent}        default: self = .unknown(rawValue)
{indent}        }}
{indent}    }}

{indent}    public var rawValue: Swift.String {{
{indent}        switch self {{
{raw_values}
{indent}        case .unknown(let value): return value
{indent}        }}
{indent}    }}

{indent}    public init(from decoder: any Decoder) throws {{
{indent}        self.init(rawValue: try decoder.singleValueContainer().decode(Swift.String.self))
{indent}    }}

{indent}    public func encode(to encoder: any Encoder) throws {{
{indent}        var container = encoder.singleValueContainer()
{indent}        try container.encode(rawValue)
{indent}    }}

{indent}    public static var allCases: [Self] {{ [{all_cases}] }}
{indent}}}"""
        replacements.append((declaration.start(), body_end + len(indent) + 1, replacement))
    for start, end, replacement in reversed(replacements):
        source = source[:start] + replacement + source[end:]
    return source


def extend_directory(directory: Path) -> None:
    files = sorted(directory.glob("*.swift"))
    if not files:
        raise ValueError(f"No generated Swift files in {directory}")
    # Validate everything before writing, so an upgrade cannot leave a half-rewritten tree.
    rewritten = [(path, extend_enums(path.read_text())) for path in files]
    for path, source in rewritten:
        path.write_text(source)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python3 extend_enums.py GENERATED_DIRECTORY")
    extend_directory(Path(sys.argv[1]))
