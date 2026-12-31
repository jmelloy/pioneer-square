#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"

case ${1:-} in
    ""|--check) ;;
    *) echo "Usage: bash ios/check-openapi.sh [--check]" >&2; exit 2 ;;
esac

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

python3 -B -m unittest discover -s OpenAPIPilot -p 'test_*.py'
python3 -B OpenAPIPilot/prepare_openapi.py openapi.json "$scratch/openapi.json"
swift run --force-resolved-versions swift-openapi-generator generate "$scratch/openapi.json" \
    --config OpenAPIPilot/openapi-generator-config.yaml --output-directory "$scratch/generated"
python3 -B OpenAPIPilot/extend_enums.py "$scratch/generated"

if [[ ${1:-} == --check ]]; then
    diff -ru OpenAPIPilot/Generated "$scratch/generated"
else
    rm -f OpenAPIPilot/Generated/*.swift
    cp "$scratch/generated/"*.swift OpenAPIPilot/Generated/
fi

swift test --force-resolved-versions
