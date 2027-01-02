"""Prepare temporary generator input; never modify the canonical server export."""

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


def preserve_timestamp_strings(schema):
    """Date-time is a wire string; Date conversion would lose its original precision/offset."""
    if isinstance(schema, list):
        return [preserve_timestamp_strings(value) for value in schema]
    if not isinstance(schema, dict):
        return schema
    result = {
        key: value
        if key in {"default", "example", "examples", "enum", "const"}
        else preserve_timestamp_strings(value)
        for key, value in schema.items()
    }
    if result.get("format") == "date-time":
        del result["format"]
    return result


def selected_operations():
    from pathlib import Path

    # JSON is valid YAML; both tools read the same config without another parser dependency.
    config = json.loads(Path(__file__).with_name("openapi-generator-config.yaml").read_text())
    return set(config["filter"]["operations"])


def prepare_document(document):
    result = copy.deepcopy(document)
    selected = selected_operations()
    pending = []

    def collect_references(value):
        if isinstance(value, dict):
            reference = value.get("$ref", "")
            if reference.startswith("#/components/schemas/"):
                pending.append(reference.rsplit("/", 1)[1])
            for child in value.values():
                collect_references(child)
        elif isinstance(value, list):
            for child in value:
                collect_references(child)

    for path in result["paths"].values():
        for method, operation in path.items():
            if isinstance(operation, dict) and operation.get("operationId") in selected:
                collect_references(operation)
                path[method] = preserve_timestamp_strings(normalize_nullable(operation))
    visited = set()
    while pending:
        name = pending.pop()
        if name in visited:
            continue
        visited.add(name)
        schema = result["components"]["schemas"][name]
        collect_references(schema)
        result["components"]["schemas"][name] = preserve_timestamp_strings(
            normalize_nullable(schema)
        )
    return result


if __name__ == "__main__":
    with open(sys.argv[1]) as source:
        document = prepare_document(json.load(source))
    with open(sys.argv[2], "w") as output:
        json.dump(document, output, indent=2, sort_keys=True)
        output.write("\n")
