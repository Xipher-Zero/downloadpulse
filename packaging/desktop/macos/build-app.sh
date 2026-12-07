#!/usr/bin/env bash
# DownloadPulse.app and its DMG, from a layout assembled on this Mac
# (packaging/desktop/assemble.py), with Apple's own tools -- iconutil (the
# .icns from the derived icons), tiffutil (the window background's 1x+2x
# image), hdiutil (under dmgbuild) and, when an identity is given, codesign +
# notarytool -- and dmgbuild (packaging/desktop/macos/dmg-requirements.txt,
# $DMGBUILD) for the DMG's standard drag-to-install Finder window
# (dmg-settings.py): the application, an Applications link, the arrow
# between them, and Install DownloadPulse below them -- the installer that
# also updates a DownloadPulse that is running (installer/install.applescript,
# compiled by osacompile, which every macOS has: no toolchain to pin).
#   build-app.sh <stage-dir> <out-dir> [<Developer ID Application identity>]
# Without an identity the bundle (and the installer) is signed ad hoc: it runs on this Mac but is
# NOT notarizable and is not presented as trusted. With one, every Mach-O is
# signed with the hardened runtime and entitlements.plist (deno's V8 needs JIT;
# the bundled Python loads the wheels' extension modules), the installer with
# the same identity and the hardened runtime (it needs no entitlement), then the DMG is
# submitted with `xcrun notarytool submit --keychain-profile "$NOTARY_PROFILE"
# --wait` and stapled -- credentials the operator provides, never this script.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
stage="$(cd "$1" && pwd)"; mkdir -p "$2"; out="$(cd "$2" && pwd)"; identity="${3:-}"
version="$(tr -d '[:space:]' < "$stage/VERSION")"
app="$out/DownloadPulse.app"
rm -rf "$app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
cp -R "$stage" "$app/Contents/Resources/app"
# The native shell is the process that shows the window and the notices, so it lives
# where macOS looks for a bundle's code: Contents/MacOS. From there NSBundle's main
# bundle is DownloadPulse.app, and the notices carry its name and icon; from
# Resources it had no bundle, and Neutralino fell back to osascript (Script Editor's icon).
mv "$app/Contents/Resources/app/desktop/shell/downloadpulse-shell" "$app/Contents/MacOS/downloadpulse-shell"
# The DMG window's background is the DMG's, not the application's.
icons="$app/Contents/Resources/app/desktop/shell/resources/icons"
background="$out/dmg-background.tiff"; rm -f "$background"
tiffutil -cathidpicheck "$icons/dmg-background.png" "$icons/dmg-background@2x.png" -out "$background" >/dev/null
rm -f "$icons/dmg-background.png" "$icons/dmg-background@2x.png"
# The application icon: an iconset from the canonical logo's derived PNG.
iconset="$out/DownloadPulse.iconset"; rm -rf "$iconset"; mkdir "$iconset"
for size in 16 32 128 256 512; do
  sips -z $size $size "$stage/desktop/shell/resources/icons/app.png" --out "$iconset/icon_${size}x${size}.png" >/dev/null
  double=$((size * 2)); [ $double -le 1024 ] && sips -z $double $double "$stage/desktop/shell/resources/icons/app.png" \
    --out "$iconset/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "$iconset" -o "$app/Contents/Resources/DownloadPulse.icns"; rm -rf "$iconset"
cat > "$app/Contents/MacOS/DownloadPulse" <<'LAUNCH'
#!/bin/sh
# The bundle's executable: the supervisor on the bundled Python, nothing else.
# -B: no bytecode written into the bundle (its signature seals every file).
here="$(cd "$(dirname "$0")/../Resources/app" && pwd)"
exec "$here/runtime/python/bin/python3" -I -B "$here/desktop/supervisor.py"
LAUNCH
chmod 755 "$app/Contents/MacOS/DownloadPulse"
sed "s/@VERSION@/$version/g" "$here/Info.plist.in" > "$app/Contents/Info.plist"
plutil -lint "$app/Contents/Info.plist" >/dev/null
if [ -n "$identity" ]; then
  find "$app/Contents/Resources/app" -type f \( -perm -u+x -o -name '*.so' -o -name '*.dylib' \) -print0 |
    xargs -0 -I{} codesign --force --timestamp --options runtime --entitlements "$here/entitlements.plist" -s "$identity" {}
  codesign --force --timestamp --options runtime --entitlements "$here/entitlements.plist" -s "$identity" "$app/Contents/MacOS/downloadpulse-shell"
  codesign --force --timestamp --options runtime --entitlements "$here/entitlements.plist" -s "$identity" "$app"
else
  codesign --force --deep -s - "$app"
fi
codesign --verify --deep --strict "$app"
# Install DownloadPulse: an AppleScript applet (installer/install.applescript)
# with its steps (installer/install.sh) in its Resources, wearing the
# application's icon (osacompile's own Assets.car icon removed), under an
# identifier of DownloadPulse's own; signed with the application's identity.
installer="$out/Install DownloadPulse.app"
rm -rf "$installer"
osacompile -x -o "$installer" "$here/installer/install.applescript"
cp "$here/installer/install.sh" "$installer/Contents/Resources/install.sh"
cp "$app/Contents/Resources/DownloadPulse.icns" "$installer/Contents/Resources/applet.icns"
rm -f "$installer/Contents/Resources/Assets.car"
plutil -remove CFBundleIconName "$installer/Contents/Info.plist"
plutil -replace CFBundleIdentifier -string net.downloadpulse.installer "$installer/Contents/Info.plist"
plutil -replace CFBundleName -string "Install DownloadPulse" "$installer/Contents/Info.plist"
plutil -replace CFBundleShortVersionString -string "$version" "$installer/Contents/Info.plist"
plutil -replace CFBundleVersion -string "$version" "$installer/Contents/Info.plist"
if [ -n "$identity" ]; then
  codesign --force --timestamp --options runtime -s "$identity" "$installer"
else
  codesign --force -s - "$installer"
fi
codesign --verify --deep --strict "$installer"
dmg="$out/DownloadPulse-$version-macos-$(uname -m).dmg"
rm -f "$dmg"
"${DMGBUILD:-dmgbuild}" -s "$here/dmg-settings.py" -D app="$app" -D installer="$installer" -D background="$background" DownloadPulse "$dmg" >/dev/null
rm -f "$background"
[ -n "$identity" ] && codesign --force --timestamp -s "$identity" "$dmg"
(cd "$out" && shasum -a 256 "$(basename "$dmg")" | tee -a SHA256SUMS)
