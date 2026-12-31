import copy
import json
import unittest
from pathlib import Path

from prepare_openapi import (
    normalize_nullable,
    prepare_document,
    preserve_timestamp_strings,
    selected_operations,
)


class PrepareOpenAPITests(unittest.TestCase):
    def test_primitive_null_union_preserves_metadata_and_required(self):
        for primitive in ("string", "integer", "number", "boolean"):
            for reverse in (False, True):
                branches = [{"type": primitive, "description": "wire value"}, {"type": "null"}]
                if reverse:
                    branches.reverse()
                schema = {
                    "type": "object",
                    "required": ["value"],
                    "properties": {"value": {"anyOf": branches, "title": "Value", "default": None}},
                }
                original = copy.deepcopy(schema)
                normalized = normalize_nullable(schema)
                self.assertEqual(schema, original)
                self.assertEqual(normalized["required"], ["value"])
                self.assertEqual(
                    normalized["properties"]["value"],
                    {
                        "type": [primitive, "null"],
                        "description": "wire value",
                        "title": "Value",
                        "default": None,
                    },
                )

    def test_datetime_format_and_optional_property_preserved(self):
        schema = {
            "properties": {
                "time": {"anyOf": [{"type": "null"}, {"type": "string", "format": "date-time"}]}
            },
            "required": [],
        }
        normalized = normalize_nullable(schema)
        self.assertEqual(normalized["required"], [])
        self.assertEqual(
            normalized["properties"]["time"], {"type": ["string", "null"], "format": "date-time"}
        )

    def test_unsupported_unions_conflicts_and_examples_unchanged(self):
        schemas = [
            {"anyOf": [{"type": "object"}, {"type": "null"}]},
            {"anyOf": [{"$ref": "#/components/schemas/Other"}, {"type": "null"}]},
            {"anyOf": [{"type": "string"}, {"type": "integer"}, {"type": "null"}]},
            {"anyOf": [{"type": "string", "title": "Inner"}, {"type": "null"}], "title": "Outer"},
            {"example": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
            {"anyOf": [{"type": "string", "enum": ["x"]}, {"type": "null"}]},
            {"anyOf": [{"type": "string", "const": "x"}, {"type": "null"}]},
            {"anyOf": [{"type": "string", "allOf": [{"enum": ["x"]}]}, {"type": "null"}]},
            {"anyOf": [{"type": "string", "not": {"type": "null"}}, {"type": "null"}]},
        ]
        for schema in schemas:
            self.assertEqual(normalize_nullable(schema), schema)

    def test_timestamp_mapping_keeps_strings_and_leaves_examples_unchanged(self):
        schema = {
            "type": ["string", "null"],
            "format": "date-time",
            "description": "Exact cursor",
            "example": {"format": "date-time"},
        }
        original = copy.deepcopy(schema)
        self.assertEqual(
            preserve_timestamp_strings(schema),
            {
                "type": ["string", "null"],
                "description": "Exact cursor",
                "example": {"format": "date-time"},
            },
        )
        self.assertEqual(schema, original)

    def test_canonical_input_only_selected_schemas_and_operations_change(self):
        source = Path(__file__).resolve().parents[1] / "openapi.json"
        document = json.loads(source.read_text())
        original = copy.deepcopy(document)
        prepared = prepare_document(document)
        self.assertEqual(document, original)
        for name in ("AuthMeOut", "ConversationOut"):
            self.assertEqual(
                prepared["components"]["schemas"][name]["required"],
                original["components"]["schemas"][name]["required"],
            )
        parameters = prepared["paths"]["/api/guilds/{guild_id}/conversations"]["get"]["parameters"]
        limit = next(
            parameter["schema"] for parameter in parameters if parameter["name"] == "limit"
        )
        self.assertEqual(limit["type"], ["integer", "null"])
        self.assertEqual((limit["minimum"], limit["maximum"]), (1, 200))
        account = prepared["components"]["schemas"]["AuthMeOut"]
        self.assertEqual(account["properties"]["github_username"]["type"], ["string", "null"])
        self.assertEqual(account["properties"]["scope"]["type"], ["string", "null"])
        conversation = prepared["components"]["schemas"]["ConversationOut"]
        self.assertEqual(conversation["properties"]["created_at"]["type"], "string")
        self.assertNotIn("format", conversation["properties"]["created_at"])
        self.assertNotIn("format", conversation["properties"]["next_check_at"])
        self.assertEqual(
            prepared["components"]["schemas"]["WorkerTaskResponse"],
            original["components"]["schemas"]["WorkerTaskResponse"],
        )
        for path, item in prepared["paths"].items():
            for method, operation in item.items():
                if (
                    isinstance(operation, dict)
                    and operation.get("operationId") not in selected_operations()
                ):
                    self.assertEqual(operation, original["paths"][path][method])
        self.assertEqual(len(selected_operations()), 16)


if __name__ == "__main__":
    unittest.main()
