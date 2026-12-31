"""Prepare temporary pilot input; never modify the canonical server export."""

import copy
import json
import sys


def normalize_nullable(schema):
    """Use equivalent OAS 3.1 type arrays for primitive-or-null anyOf schemas."""
    if isinstance(schema, list):
        return [normalize_nullable(value) for value in schema]
    if not isinstance(schema, dict):
        return schema
    result = {
        key: value
        if key in {"default", "example", "examples", "enum", "const"}
        else normalize_nullable(value)
        for key, value in schema.items()
    }
    branches = result.get("anyOf", [])
    if len(branches) != 2 or {"type": "null"} not in branches:
        return result
    primitive = branches[1] if branches[0] == {"type": "null"} else branches[0]
    if primitive.get("type") not in {"string", "integer", "number", "boolean"}:
        return result
    # Lifting enum/const or schema applicators could make the null branch invalid.
    if primitive.keys() - {
        "type",
        "format",
        "title",
        "description",
        "default",
        "example",
        "examples",
        "deprecated",
        "readOnly",
        "writeOnly",
        "minLength",
        "maxLength",
        "pattern",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
    }:
        return result
    # Do not flatten conflicting constraints or metadata.
    if any(key in result and result[key] != value for key, value in primitive.items()):
        return result
    del result["anyOf"]
    result.update(primitive)
    result["type"] = [primitive["type"], "null"]
    return result


def prepare_document(document):
    result = copy.deepcopy(document)
    # shortcut: only these pilot schemas/parameters are normalized; extend with the next pilot.
    for name in ("AuthMeOut", "ConversationOut"):
        schemas = result["components"]["schemas"]
        schemas[name] = normalize_nullable(schemas[name])
    for path in result["paths"].values():
        for operation in path.values():
            if isinstance(operation, dict) and operation.get("operationId") in {
                "getAccount",
                "listConversations",
            }:
                for parameter in operation.get("parameters", []):
                    if "schema" in parameter:
                        parameter["schema"] = normalize_nullable(parameter["schema"])
    return result


if __name__ == "__main__":
    with open(sys.argv[1]) as source:
        document = prepare_document(json.load(source))
    with open(sys.argv[2], "w") as output:
        json.dump(document, output, indent=2, sort_keys=True)
        output.write("\n")
