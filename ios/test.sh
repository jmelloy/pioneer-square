#!/bin/bash
set -euo pipefail
bash "$(dirname "$0")/check-openapi.sh" --check
cd "$(dirname "$0")/PioneerSquare"

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
sources=()
for file in PioneerSquare/*.swift; do
    if [[ $file != PioneerSquare/PioneerSquareApp.swift ]]; then
        sources+=("$file")
    fi
done

# Exercise both the shipping HTTPS policy and the debug loopback exception.
echo '=== Release checks: compile ==='
/usr/bin/time -l -p swiftc -swift-version 6 "${sources[@]}" Tests/*.swift -o "$scratch/checks"
echo '=== Release checks: execute ==='
/usr/bin/time -p "$scratch/checks"
echo '=== Debug checks: compile ==='
/usr/bin/time -l -p swiftc -swift-version 6 -D DEBUG "${sources[@]}" Tests/*.swift -o "$scratch/debug-checks"
echo '=== Debug checks: execute ==='
PIONEER_BACKEND_URL=http://localhost:8000 /usr/bin/time -p "$scratch/debug-checks"

# CI runs simulator boot, build and execution as separate steps.
if [[ ${1:-} == --checks-only ]]; then exit 0; fi

destination=$(xcrun simctl list devices available -j | python3 -c '
import json, sys
for runtime, devices in json.load(sys.stdin)["devices"].items():
    if ".iOS-" in runtime:
        for device in devices:
            if "iPhone" in device["deviceTypeIdentifier"]:
                print(device["udid"])
                sys.exit(0)
sys.exit("Install an iPhone simulator in Xcode Settings > Components")
')
xcrun simctl bootstatus "$destination" -b
xcodebuild test -scheme PioneerSquare -destination "platform=iOS Simulator,id=$destination" \
    -parallel-testing-enabled NO -derivedDataPath "$scratch/build"
