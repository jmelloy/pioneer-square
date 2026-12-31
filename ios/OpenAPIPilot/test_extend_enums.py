import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from extend_enums import extend_directory, extend_enums

ENUM_SOURCE = r"""@frozen public enum Status: String, Codable, Hashable, Sendable, CaseIterable {
    /// A renamed wire value.
    case loggedOut = "logged_out"
    case `default` = "default"
    case escaped = "quote\"\\\n\u{1F680}{}"
}
"""


class ExtendEnumsTests(unittest.TestCase):
    def test_known_renamed_and_backtick_cases(self):
        result = extend_enums(ENUM_SOURCE)
        self.assertIn(
            "enum Status: RawRepresentable, Codable, Hashable, Sendable, CaseIterable", result
        )
        self.assertIn("/// A renamed wire value.\n    case loggedOut", result)
        self.assertIn('case "logged_out": self = .loggedOut', result)
        self.assertIn('case .loggedOut: return "logged_out"', result)
        self.assertIn('case "default": self = .`default`', result)
        self.assertIn("[.loggedOut, .`default`, .escaped]", result)
        self.assertIn("case unknown(Swift.String)", result)

    def test_escaped_literals_preserved(self):
        result = extend_enums(ENUM_SOURCE)
        literal = r'"quote\"\\\n\u{1F680}{}"'
        self.assertIn(f"case {literal}: self = .escaped", result)
        self.assertIn(f"case .escaped: return {literal}", result)

    def test_repeated_names_and_idempotency(self):
        source = "struct First {\n" + ENUM_SOURCE + "}\nstruct Second {\n" + ENUM_SOURCE + "}\n"
        result = extend_enums(source)
        self.assertEqual(result.count("case unknown(Swift.String)"), 2)
        self.assertEqual(extend_enums(result), result)

    def test_unrelated_enums_and_sum_types_unchanged(self):
        source = """public enum CodingKeys: String, CodingKey {
    case status
}
@frozen public enum AcceptableContentType: AcceptableProtocol {
    case json
    case other(Swift.String)
}
public enum Number: Int, Codable {
    case one = 1
}
public enum JSONValue: Codable {
    case string(String)
    case null
}
public struct OneOf: Codable {
    var value1: String?
    var value2: Int?
}
"""
        self.assertEqual(extend_enums(source), source)

    def test_unhandled_raw_json_enum_fails(self):
        for source in (
            ENUM_SOURCE.replace("Hashable, ", ""),
            ENUM_SOURCE.replace("Codable", "Decodable"),
            ENUM_SOURCE.replace('case loggedOut = "logged_out"', "case loggedOut"),
            ENUM_SOURCE.replace("case loggedOut", "case unknown"),
            ENUM_SOURCE.replace('case loggedOut = "logged_out"', "var value: String"),
            ENUM_SOURCE.removesuffix("}\n"),
        ):
            with self.subTest(source=source), self.assertRaises(ValueError):
                extend_enums(source)

    def test_directory_validates_all_files_before_writing(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            with self.assertRaisesRegex(ValueError, "No generated Swift files"):
                extend_directory(directory)
            first = directory / "A.swift"
            second = directory / "B.swift"
            first.write_text(ENUM_SOURCE)
            second.write_text(ENUM_SOURCE.replace("Codable", "Decodable"))
            with self.assertRaises(ValueError):
                extend_directory(directory)
            self.assertEqual(first.read_text(), ENUM_SOURCE)
            second.write_text(ENUM_SOURCE)
            extend_directory(directory)
            self.assertEqual(first.read_text(), extend_enums(ENUM_SOURCE))
            extend_directory(directory)
            self.assertEqual(first.read_text(), extend_enums(ENUM_SOURCE))

    @unittest.skipUnless(shutil.which("swiftc"), "Swift compiler is not installed")
    def test_swift_string_codable_roundtrip(self):
        checks = r"""
let decoder = JSONDecoder()
let encoder = JSONEncoder()
for value in Status.allCases + [.unknown("future\"\\\n🚀"), .unknown("")] {
    let encoded = try encoder.encode(value)
    let wire = try decoder.decode(String.self, from: encoded)
    assert(wire == value.rawValue)
    let decoded = try decoder.decode(Status.self, from: encoded)
    assert(decoded == value)
}
assert(Status(rawValue: "logged_out") == .loggedOut)
assert(Status(rawValue: "default") == .`default`)
assert(Status(rawValue: "new-server-status") == .unknown("new-server-status"))
assert(Status.escaped.rawValue == "quote\"\\\n🚀{}")
assert(Status.allCases.count == 3)
func raw<T: RawRepresentable>(_ value: T) -> T.RawValue { value.rawValue }
assert(raw(Status.unknown("future")) == "future")
for invalid in ["null", "123", "true", "{}", "[]"] {
    do {
        _ = try decoder.decode(Status.self, from: Data(invalid.utf8))
        fatalError("Expected non-string decoding to fail")
    } catch DecodingError.typeMismatch { }
      catch DecodingError.valueNotFound { }
}
"""
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            source = directory / "main.swift"
            executable = directory / "checks"
            source.write_text("import Foundation\n" + extend_enums(ENUM_SOURCE) + checks)
            compiled = subprocess.run(
                ["swiftc", str(source), "-o", str(executable)], capture_output=True, text=True
            )
            self.assertEqual(compiled.returncode, 0, compiled.stdout + compiled.stderr)
            run = subprocess.run([str(executable)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == "__main__":
    unittest.main()
