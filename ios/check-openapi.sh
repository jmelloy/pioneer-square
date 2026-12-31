#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"

case ${1:-} in
    ""|--check) ;;
    *) echo "Usage: bash ios/check-openapi.sh [--check]" >&2; exit 2 ;;
esac

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

echo '=== OpenAPI preparation tests ==='
/usr/bin/time -p python3 -B -m unittest discover -s OpenAPIPilot -p 'test_*.py'
echo '=== OpenAPI schema preparation ==='
/usr/bin/time -p python3 -B OpenAPIPilot/prepare_openapi.py openapi.json "$scratch/openapi.json"
generator=${OPENAPI_GENERATOR:-}
if [[ -z $generator ]]; then
    echo '=== OpenAPI generator: build ==='
    /usr/bin/time -p swift build --force-resolved-versions --product swift-openapi-generator
    generator="$PWD/.build/debug/swift-openapi-generator"
fi
echo '=== OpenAPI generator: execute ==='
/usr/bin/time -p "$generator" generate "$scratch/openapi.json" \
    --config OpenAPIPilot/openapi-generator-config.yaml --output-directory "$scratch/generated"
echo '=== OpenAPI enum extensions ==='
/usr/bin/time -p python3 -B OpenAPIPilot/extend_enums.py "$scratch/generated"

if [[ ${1:-} == --check ]]; then
    diff -ru OpenAPIPilot/Generated "$scratch/generated"
else
    rm -f OpenAPIPilot/Generated/*.swift
    cp "$scratch/generated/"*.swift OpenAPIPilot/Generated/
fi

echo '=== OpenAPI pilot: build and test ==='
/usr/bin/time -p swift test --force-resolved-versions
