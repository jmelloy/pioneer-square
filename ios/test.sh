#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
bash check-openapi.sh --check
echo '=== Generated API library: build ==='
/usr/bin/time -p swift build --force-resolved-versions --product GeneratedAPI
echo '=== Generated API library: locate ==='
package_bin=$(/usr/bin/time -p swift build --force-resolved-versions --show-bin-path)
link_flags=(-target "$(uname -m)-apple-macosx15.0" -I "$package_bin" -I "$package_bin/Modules"
    -L "$package_bin" -lGeneratedAPI -Xlinker -rpath -Xlinker "$package_bin")
cd PioneerSquare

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
/usr/bin/time -p swiftc -swift-version 6 "${link_flags[@]}" "${sources[@]}" Tests/*.swift -o "$scratch/checks"
echo '=== Release checks: execute ==='
/usr/bin/time -p "$scratch/checks"
echo '=== Debug checks: compile ==='
/usr/bin/time -p swiftc -swift-version 6 -D DEBUG "${link_flags[@]}" "${sources[@]}" Tests/*.swift -o "$scratch/debug-checks"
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
