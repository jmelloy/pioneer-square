#!/bin/bash
# Run only on a fresh GitHub-hosted Mac, from ios/PioneerSquare.
set -euo pipefail
umask 077
[[ ${GITHUB_ACTIONS:-} == true && ${GITHUB_REF:-} == refs/heads/main && ${RUNNER_ENVIRONMENT:-} == github-hosted ]] || exit 1
for name in DISTRIBUTION_P12 DISTRIBUTION_PASSWORD APP_STORE_PROFILE ASC_PRIVATE_KEY ASC_KEY_ID ASC_ISSUER_ID; do
    if [[ -z ${!name:-} ]]; then
        echo "::error::Missing $name in the testflight environment. See ios/README.md."
        exit 1
    fi
done

bundle=life.melloy.PioneerSquare
tmp=$(mktemp -d "$RUNNER_TEMP/testflight.XXXXXXXX")
keychain="$tmp/signing.keychain-db"
cleanup() {
    security delete-keychain "$keychain" 2>/dev/null || true
    if [[ -n ${installed:-} ]]; then rm -f "$installed"; fi
    rm -rf "$tmp"
}
trap cleanup EXIT

printf '%s' "$APP_STORE_PROFILE" | base64 -D > "$tmp/app.mobileprovision"
security cms -D -i "$tmp/app.mobileprovision" > "$tmp/profile.plist"
profile() { plutil -extract "$1" raw "$tmp/profile.plist"; }
team=$(profile TeamIdentifier.0)
uuid=$(profile UUID)
if [[ $(profile Entitlements.application-identifier) != "$team.$bundle" || $(profile Entitlements.aps-environment) != production ]]; then
    echo "::error::Expected an App Store Connect profile for $bundle with production push enabled."
    exit 1
fi
profiles="$HOME/Library/Developer/Xcode/UserData/Provisioning Profiles"
mkdir -p "$profiles"
installed="$profiles/$uuid.mobileprovision"
cp "$tmp/app.mobileprovision" "$installed"

password=$(openssl rand -hex 32)
security create-keychain -p "$password" "$keychain"
security set-keychain-settings -lut 3600 "$keychain"
security unlock-keychain -p "$password" "$keychain"
printf '%s' "$DISTRIBUTION_P12" | base64 -D > "$tmp/distribution.p12"
security import "$tmp/distribution.p12" -k "$keychain" -P "$DISTRIBUTION_PASSWORD" -T /usr/bin/codesign
security set-key-partition-list -S apple-tool:,apple:,codesign: -s -k "$password" "$keychain" >/dev/null
security list-keychains -d user -s "$keychain" "$HOME/Library/Keychains/login.keychain-db"
printf '%s\n' "$ASC_PRIVATE_KEY" > "$tmp/key.p8"
unset ASC_PRIVATE_KEY APP_STORE_PROFILE DISTRIBUTION_P12 DISTRIBUTION_PASSWORD

# Leave local device signing and the development push entitlement alone.
cp Push.entitlements "$tmp/store.entitlements"
plutil -replace aps-environment -string production "$tmp/store.entitlements"
if [[ ${EXPORT_COMPLIANCE:-} == exempt ]]; then
    plutil -replace ITSAppUsesNonExemptEncryption -bool NO Info.plist
fi
# Command-line build settings also reach Swift packages, which cannot use app profiles.
printf '\n%s\n' \
    "PRODUCT_BUNDLE_IDENTIFIER = $bundle" \
    "CURRENT_PROJECT_VERSION = $GITHUB_RUN_NUMBER.$GITHUB_RUN_ATTEMPT" \
    'CODE_SIGN_STYLE = Manual' \
    'CODE_SIGN_IDENTITY = Apple Distribution' \
    "DEVELOPMENT_TEAM = $team" \
    "PROVISIONING_PROFILE_SPECIFIER = $uuid" \
    "CODE_SIGN_ENTITLEMENTS[sdk=iphone*] = $tmp/store.entitlements" >> App.xcconfig
xcodebuild archive -project PioneerSquare.xcodeproj -scheme PioneerSquare \
    -configuration Release -destination 'generic/platform=iOS' -archivePath "$tmp/app.xcarchive"

app="$tmp/app.xcarchive/Products/Applications/PioneerSquare.app"
[[ $(plutil -extract CFBundleIdentifier raw "$app/Info.plist") == "$bundle" ]]
[[ $(codesign -d --entitlements - --xml "$app" 2>/dev/null | plutil -extract aps-environment raw -) == production ]] || {
    echo '::error::Archive does not have the production APNs entitlement.'
    exit 1
}

options="$tmp/export.plist"
plutil -create xml1 "$options"
plutil -insert method -string app-store-connect "$options"
plutil -insert destination -string upload "$options"
plutil -insert signingStyle -string manual "$options"
plutil -insert teamID -string "$team" "$options"
plutil -insert testFlightInternalTestingOnly -bool YES "$options"
plutil -insert manageAppVersionAndBuildNumber -bool YES "$options"
/usr/libexec/PlistBuddy -c "Add :provisioningProfiles:$bundle string $uuid" "$options"
xcodebuild -exportArchive -allowProvisioningUpdates -archivePath "$tmp/app.xcarchive" -exportPath "$tmp/export" \
    -exportOptionsPlist "$options" -authenticationKeyPath "$tmp/key.p8" \
    -authenticationKeyID "$ASC_KEY_ID" -authenticationKeyIssuerID "$ASC_ISSUER_ID"
