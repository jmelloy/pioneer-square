"""The complete app schema remains exportable with resolvable local references."""

import json

from main import app


def test_openapi_export_is_deterministic_and_references_resolve():
    cached = app.openapi_schema
    try:
        app.openapi_schema = None
        first = app.openapi()
        exported = json.dumps(first, sort_keys=True)
        app.openapi_schema = None
        assert json.dumps(app.openapi(), sort_keys=True) == exported
        assert json.loads(exported) == first

        def check_references(value):
            if isinstance(value, dict):
                if "$ref" in value:
                    reference = value["$ref"]
                    assert reference.startswith("#/"), reference
                    target = first
                    for part in reference[2:].split("/"):
                        target = target[part.replace("~1", "/").replace("~0", "~")]
                    assert target
                for item in value.values():
                    check_references(item)
            elif isinstance(value, list):
                for item in value:
                    check_references(item)

        check_references(first)
    finally:
        app.openapi_schema = cached
