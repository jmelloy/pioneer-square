#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
bash check-openapi.sh --check
swift build --force-resolved-versions --product GeneratedAPI
package_bin=$(swift build --force-resolved-versions --show-bin-path)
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
swiftc -swift-version 6 "${link_flags[@]}" "${sources[@]}" Tests/*.swift -o "$scratch/checks"
"$scratch/checks"
swiftc -swift-version 6 -D DEBUG "${link_flags[@]}" "${sources[@]}" Tests/*.swift -o "$scratch/debug-checks"
PIONEER_BACKEND_URL=http://localhost:8000 "$scratch/debug-checks"

# CI runs simulator boot, build and execution as separately timed steps.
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
