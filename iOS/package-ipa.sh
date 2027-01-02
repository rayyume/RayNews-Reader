#!/bin/bash
# Build a device IPA for later signing. Never request a signing identity or upload.
set -euo pipefail

root="$(cd "$(dirname "$0")" && pwd)"
output="$root/build"
mkdir -p "$output"
stage="$(mktemp -d "$output/.package.XXXXXXXX")"
trap 'rm -rf -- "$stage"' EXIT

xcodebuild -quiet -project "$root/RayNews/RayNews.xcodeproj" -scheme RayNews \
    -configuration Release -destination 'generic/platform=iOS' \
    -derivedDataPath "$stage/DerivedData" -archivePath "$stage/RayNews.xcarchive" \
    CODE_SIGNING_ALLOWED=NO CODE_SIGNING_REQUIRED=NO archive

app="$stage/RayNews.xcarchive/Products/Applications/RayNews.app"
info="$app/Info.plist"
plutil -lint "$info" "$app/PrivacyInfo.xcprivacy"
[[ "$(plutil -extract DTPlatformName raw "$info")" == iphoneos ]]
[[ -x "$app/RayNews" && ! -e "$app/embedded.mobileprovision" && ! -e "$app/_CodeSignature" ]]
xcrun lipo "$app/RayNews" -verify_arch arm64

version="$(plutil -extract CFBundleShortVersionString raw "$info")"
build="$(plutil -extract CFBundleVersion raw "$info")"
name="RayNews-$version-$build-unsigned.ipa"
mkdir "$stage/Payload"
ditto --norsrc --noextattr --noacl "$app" "$stage/Payload/RayNews.app"
(
    cd "$stage"
    zip -Xqry "$name" Payload
    unzip -tq "$name"
    shasum -a 256 "$name" > "$name.sha256"
    mv "$name" "$name.sha256" "$output/"
)
printf 'Unsigned device IPA (requires signing before installation)\n%s\n%s\n' \
    "$output/$name" "$output/$name.sha256"
