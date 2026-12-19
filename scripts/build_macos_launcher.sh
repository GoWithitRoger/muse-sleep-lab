#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD="$ROOT/.build/macos-launcher"
ARCH="${MUSE_SLEEP_LAB_ARCH:-arm64}"

APP="${MUSE_SLEEP_LAB_APP_PATH:-$ROOT/dist/Muse Sleep Lab Center.app}"
mkdir -p "$BUILD/clang-module-cache" "$BUILD/swift-module-cache" "$(dirname "$APP")"
export CLANG_MODULE_CACHE_PATH="$BUILD/clang-module-cache"
STAGING_ROOT="$(mktemp -d "$BUILD/staging.XXXXXX")"
STAGING_APP="$STAGING_ROOT/Muse Sleep Lab Center.app"
CONTENTS="$STAGING_APP/Contents"
MACOS="$CONTENTS/MacOS"
RESOURCES="$CONTENTS/Resources"
mkdir -p "$MACOS" "$RESOURCES"
cleanup() { rm -rf "$STAGING_ROOT"; }
trap cleanup EXIT
swiftc "$ROOT/macos/MuseSleepLabCenterLauncher/main.swift" \
  -o "$MACOS/MuseSleepLabCenter" \
  -target "$ARCH-apple-macosx14.0" \
  -module-cache-path "$BUILD/swift-module-cache" \
  -framework AppKit \
  -framework CoreBluetooth
cp "$ROOT/macos/MuseSleepLabCenterLauncher/Info.plist" "$CONTENTS/Info.plist"
printf "%s\n" "$ROOT" > "$RESOURCES/project_path.txt"
chmod +x "$MACOS/MuseSleepLabCenter"
codesign --force --deep --sign - "$STAGING_APP"
expected_files=(
  "$STAGING_APP/Contents/Info.plist"
  "$STAGING_APP/Contents/MacOS/MuseSleepLabCenter"
  "$STAGING_APP/Contents/Resources/project_path.txt"
  "$STAGING_APP/Contents/_CodeSignature/CodeResources"
)
for expected in "${expected_files[@]}"; do test -f "$expected"; done
while IFS= read -r file; do
  case "$file" in
    "$STAGING_APP/Contents/Info.plist"|"$STAGING_APP/Contents/MacOS/MuseSleepLabCenter"|"$STAGING_APP/Contents/Resources/project_path.txt"|"$STAGING_APP/Contents/_CodeSignature/CodeResources") ;;
    *) echo "Unexpected file in launcher bundle: $file" >&2; exit 1 ;;
  esac
done < <(find "$STAGING_APP" -type f -print)
if find "$STAGING_APP" -type l -print -quit | grep -q .; then
  echo "Launcher bundle must not contain symlinks" >&2
  exit 1
fi
codesign --verify --deep --strict "$STAGING_APP"
BACKUP=""
if [[ -e "$APP" ]]; then
  BACKUP="$BUILD/previous-launcher.$$.app"
  mv "$APP" "$BACKUP"
fi
if ! mv "$STAGING_APP" "$APP"; then
  if [[ -n "$BACKUP" && -e "$BACKUP" ]]; then mv "$BACKUP" "$APP"; fi
  exit 1
fi
if [[ -n "$BACKUP" && -e "$BACKUP" ]]; then rm -rf "$BACKUP"; fi
echo "Built $APP"
