#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/PioneerSquare"

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

# Preserve the app's ../ local package reference without changing the shipping sources.
cp -R ../Package.swift ../Package.resolved ../OpenAPIPilot "$scratch/"
fixture="$scratch/PioneerSquare"
mkdir "$fixture"
# Build the real views in a disposable fixture app, never an auth bypass in the shipping app.
cp -R PioneerSquare PioneerSquare.xcodeproj App.xcconfig Info.plist "$fixture/"
cp Tests/InteractiveControls/FixtureApp.swift "$fixture/PioneerSquare/PioneerSquareApp.swift"
cp Tests/InteractiveTaskChecks.swift Tests/AlertChecks.swift "$fixture/PioneerSquare/"
mkdir "$fixture/PioneerSquareUITests"
cp Tests/InteractiveControls/InteractiveControlsTests.swift "$fixture/PioneerSquareUITests/"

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
xcodebuild test -project "$fixture/PioneerSquare.xcodeproj" -scheme PioneerSquare \
    -destination "platform=iOS Simulator,id=$destination" -parallel-testing-enabled NO \
    -derivedDataPath "$scratch/build" CODE_SIGNING_ALLOWED=NO "$@"
