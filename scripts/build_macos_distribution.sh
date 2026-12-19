#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_ROOT="$ROOT/.build/macos-distribution"
OUTPUT_APP="${MUSE_SLEEP_LAB_APP_PATH:-$ROOT/dist/Muse Sleep Lab.app}"
IDENTITY="${MUSE_SLEEP_LAB_CODESIGN_IDENTITY:--}"
NOTARY_PROFILE="${MUSE_SLEEP_LAB_NOTARY_PROFILE:-}"
ARCH="${MUSE_SLEEP_LAB_ARCH:-arm64}"
REQUIRE_CLEAN=0

usage() {
  cat <<'EOF'
Usage: scripts/build_macos_distribution.sh [options]

Build a relocatable macOS arm64 application candidate with an embedded locked
Python runtime. Ad-hoc signing is the local verification default; a Developer
ID identity and notarization profile are explicit release inputs.

Options:
  --output-app PATH          Destination .app (default: dist/Muse Sleep Lab.app)
  --codesign-identity NAME   Developer ID Application identity (default: ad-hoc)
  --notary-profile NAME      notarytool keychain profile
  --require-clean            Refuse a dirty Git worktree
  -h, --help                 Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --output-app)
      [[ $# -ge 2 ]] || { echo "--output-app requires a path" >&2; exit 2; }
      OUTPUT_APP="$2"
      shift 2
      ;;
    --codesign-identity)
      [[ $# -ge 2 ]] || { echo "--codesign-identity requires a value" >&2; exit 2; }
      IDENTITY="$2"
      shift 2
      ;;
    --notary-profile)
      [[ $# -ge 2 ]] || { echo "--notary-profile requires a value" >&2; exit 2; }
      NOTARY_PROFILE="$2"
      shift 2
      ;;
    --require-clean)
      REQUIRE_CLEAN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "macOS is required to build the application bundle." >&2
  exit 2
fi
if [[ "$(uname -m)" != "$ARCH" ]]; then
  echo "The embedded runtime must be built on its target architecture: requested $ARCH, host $(uname -m)." >&2
  exit 2
fi
if [[ -n "$NOTARY_PROFILE" && "$IDENTITY" == "-" ]]; then
  echo "A notarization profile requires a Developer ID Application signing identity." >&2
  exit 2
fi
if [[ "$REQUIRE_CLEAN" == "1" && -n "$(git -C "$ROOT" status --porcelain)" ]]; then
  echo "The worktree is dirty; commit or stash changes before a release build." >&2
  exit 2
fi
if [[ ! "$OUTPUT_APP" = /* ]]; then
  OUTPUT_APP="$PWD/$OUTPUT_APP"
fi
if [[ "$OUTPUT_APP" != *.app ]]; then
  echo "--output-app must end in .app" >&2
  exit 2
fi

mkdir -p "$BUILD_ROOT" "$(dirname "$OUTPUT_APP")" "$ROOT/dist"
WORK="$(mktemp -d /private/tmp/muse-sleep-lab-distribution.XXXXXX)"
PUBLIC_SOURCE="$WORK/public-source"
STAGING_APP="$WORK/Muse Sleep Lab.app"
RELOCATION_ROOT="$(mktemp -d "$(dirname "$OUTPUT_APP")/.muse-relocation.XXXXXX")"
RELOCATED_APP="$RELOCATION_ROOT/Muse Sleep Lab.app"
RELEASE_STAGE="$(mktemp -d "$ROOT/dist/.macos-release.XXXXXX")"
BACKUP_APP="$(dirname "$OUTPUT_APP")/.Muse Sleep Lab.previous.$$.app"
BACKUP_ARCHIVE=""
BACKUP_METADATA=""
BACKUP_CHECKSUM=""
PUBLISHED_APP=0
PUBLISHED_ARCHIVE=0
PUBLISHED_METADATA=0
PUBLISHED_CHECKSUM=0
PUBLISH_COMPLETE=0
ARCHIVE=""
METADATA=""
CHECKSUM=""
cleanup() {
  local status=$?
  if [[ "$PUBLISH_COMPLETE" != "1" ]]; then
    if [[ "$PUBLISHED_CHECKSUM" == "1" && -n "$CHECKSUM" ]]; then rm -f "$CHECKSUM"; fi
    if [[ "$PUBLISHED_METADATA" == "1" && -n "$METADATA" ]]; then rm -f "$METADATA"; fi
    if [[ "$PUBLISHED_ARCHIVE" == "1" && -n "$ARCHIVE" ]]; then rm -f "$ARCHIVE"; fi
    if [[ "$PUBLISHED_APP" == "1" ]]; then rm -rf "$OUTPUT_APP"; fi
    if [[ -n "$BACKUP_CHECKSUM" && -e "$BACKUP_CHECKSUM" && -n "$CHECKSUM" ]]; then mv "$BACKUP_CHECKSUM" "$CHECKSUM"; fi
    if [[ -n "$BACKUP_METADATA" && -e "$BACKUP_METADATA" && -n "$METADATA" ]]; then mv "$BACKUP_METADATA" "$METADATA"; fi
    if [[ -n "$BACKUP_ARCHIVE" && -e "$BACKUP_ARCHIVE" && -n "$ARCHIVE" ]]; then mv "$BACKUP_ARCHIVE" "$ARCHIVE"; fi
    if [[ -e "$BACKUP_APP" ]]; then mv "$BACKUP_APP" "$OUTPUT_APP"; fi
  fi
  rm -rf "$WORK" "$RELOCATION_ROOT"
  rm -rf "$RELEASE_STAGE"
  return "$status"
}
on_signal() { exit 130; }
trap cleanup EXIT
trap on_signal INT TERM HUP

"$ROOT/.venv/bin/python" "$ROOT/scripts/public_release.py" export \
  --source "$ROOT" \
  --output "$PUBLIC_SOURCE" \
  --replace

uv sync \
  --project "$PUBLIC_SOURCE" \
  --locked \
  --managed-python \
  --no-dev \
  --no-editable \
  --link-mode copy

STAGED_ENV="$PUBLIC_SOURCE/.venv"
PYTHON_HOME="$("$STAGED_ENV/bin/python3" -c 'import os, sys; print(os.path.realpath(sys.executable).rsplit("/bin/", 1)[0])')"
if [[ "$PYTHON_HOME" != *"cpython-3.12"* ]]; then
  echo "Expected a uv-managed CPython 3.12 runtime, got: $PYTHON_HOME" >&2
  exit 1
fi

MUSE_SLEEP_LAB_APP_PATH="$STAGING_APP" \
MUSE_SLEEP_LAB_ARCH="$ARCH" \
  "$ROOT/scripts/build_macos_launcher.sh"

APP_ROOT="$STAGING_APP/Contents/Resources/MuseSleepLab"
mkdir -p "$APP_ROOT/.runtime" "$APP_ROOT/.venv/bin" "$APP_ROOT/.venv/lib/python3.12/site-packages"
ditto "$PYTHON_HOME" "$APP_ROOT/.runtime"
ditto "$STAGED_ENV/lib/python3.12/site-packages" "$APP_ROOT/.venv/lib/python3.12/site-packages"
for name in python python3 python3.12; do
  cp "$ROOT/scripts/bundled_python.sh" "$APP_ROOT/.venv/bin/$name"
  chmod 0755 "$APP_ROOT/.venv/bin/$name"
done
printf '%s\n' "__BUNDLE_RESOURCE_ROOT__" > "$STAGING_APP/Contents/Resources/project_path.txt"

SIGNING_MODE="ad-hoc"
if [[ "$IDENTITY" != "-" ]]; then SIGNING_MODE="developer-id"; fi
PREPARE_ARGS=(
  "$ROOT/scripts/macos_distribution.py" prepare
  --app "$STAGING_APP"
  --source-root "$ROOT"
  --signing-mode "$SIGNING_MODE"
  --build-path "$PUBLIC_SOURCE"
  --build-path "$PYTHON_HOME"
  --build-path "$HOME"
  --build-path "$WORK"
)
if [[ -n "$NOTARY_PROFILE" ]]; then PREPARE_ARGS+=(--notarization-requested); fi
"$ROOT/.venv/bin/python" "${PREPARE_ARGS[@]}"

SIGN_FLAGS=(--force --sign "$IDENTITY" --options runtime)
if [[ "$IDENTITY" != "-" ]]; then SIGN_FLAGS+=(--timestamp); fi
PYTHON_ENTITLEMENTS="$ROOT/macos/MuseSleepLabCenterLauncher/PythonRuntime.entitlements"
if [[ "$IDENTITY" == "-" ]]; then
  PYTHON_ENTITLEMENTS="$ROOT/macos/MuseSleepLabCenterLauncher/PythonRuntimeAdHoc.entitlements"
fi
SIGNED_NATIVE_COUNT=0
sign_quietly() {
  local output
  if [[ "$1" == */.runtime/bin/python || "$1" == */.runtime/bin/python3 || "$1" == */.runtime/bin/python3.12 ]]; then
    if output="$(codesign "${SIGN_FLAGS[@]}" --entitlements "$PYTHON_ENTITLEMENTS" "$1" 2>&1)"; then
      return 0
    fi
  elif output="$(codesign "${SIGN_FLAGS[@]}" "$1" 2>&1)"; then
    return 0
  fi
  if [[ -n "$output" ]]; then
    printf '%s\n' "$output" >&2
  fi
  return 1
}
while IFS= read -r -d '' candidate; do
  if file -b "$candidate" | grep -q "Mach-O"; then
    sign_quietly "$candidate"
    SIGNED_NATIVE_COUNT=$((SIGNED_NATIVE_COUNT + 1))
  fi
done < <(find "$STAGING_APP" -type f \( -name '*.so' -o -name '*.dylib' -o -perm -111 \) -print0)
sign_quietly "$STAGING_APP"
echo "Signed $SIGNED_NATIVE_COUNT embedded native files and the application envelope."
codesign --verify --deep --strict "$STAGING_APP"

mv "$STAGING_APP" "$RELOCATED_APP"
"$ROOT/.venv/bin/python" "$ROOT/scripts/macos_distribution.py" verify \
  --app "$RELOCATED_APP" \
  --forbid-path "$ROOT" \
  --forbid-path "$PUBLIC_SOURCE" \
  --forbid-path "$PYTHON_HOME" \
  --forbid-path "$HOME" \
  --forbid-path "$WORK"

MUSE_SLEEP_LAB_CACHE_DIR="$RELOCATION_ROOT/cache" \
MPLCONFIGDIR="$RELOCATION_ROOT/cache/matplotlib" \
NUMBA_CACHE_DIR="$RELOCATION_ROOT/cache/numba" \
PYTHONPYCACHEPREFIX="$RELOCATION_ROOT/cache/python" \
XDG_CACHE_HOME="$RELOCATION_ROOT/cache/xdg" \
  "$RELOCATED_APP/Contents/Resources/MuseSleepLab/.venv/bin/python3" \
  -m scripts.verify_installed_release
"$ROOT/.venv/bin/python" "$ROOT/scripts/macos_distribution.py" launcher-self-test \
  --app "$RELOCATED_APP" \
  --timeout-s 45

MUSE_SLEEP_LAB_CACHE_DIR="$RELOCATION_ROOT/cache" \
MPLCONFIGDIR="$RELOCATION_ROOT/cache/matplotlib" \
NUMBA_CACHE_DIR="$RELOCATION_ROOT/cache/numba" \
PYTHONPYCACHEPREFIX="$RELOCATION_ROOT/cache/python" \
XDG_CACHE_HOME="$RELOCATION_ROOT/cache/xdg" \
  "$RELOCATED_APP/Contents/Resources/MuseSleepLab/.venv/bin/python3" \
  -m scripts.public_smoke \
  --output-dir "$RELOCATION_ROOT/public-smoke" \
  --duration-s 90

# Runtime verification must not mutate the sealed application. This check is
# intentionally after imports, authenticated startup, launcher shutdown, and
# the full synthetic capture/analysis/report path.
codesign --verify --deep --strict "$RELOCATED_APP"

PACKAGE_VERSION="$("$RELOCATED_APP/Contents/Resources/MuseSleepLab/.venv/bin/python3" -c 'import importlib.metadata; print(importlib.metadata.version("muse-sleep-lab"))')"
ARCHIVE="$ROOT/dist/Muse-Sleep-Lab-$PACKAGE_VERSION-macos-$ARCH.zip"
METADATA="$ROOT/dist/Muse-Sleep-Lab-$PACKAGE_VERSION-macos-$ARCH.json"
CHECKSUM="$ARCHIVE.sha256"
STAGED_ARCHIVE="$RELEASE_STAGE/$(basename "$ARCHIVE")"
STAGED_METADATA="$RELEASE_STAGE/$(basename "$METADATA")"
STAGED_CHECKSUM="$RELEASE_STAGE/$(basename "$CHECKSUM")"

if [[ -n "$NOTARY_PROFILE" ]]; then
  NOTARY_INPUT="$WORK/notarization.zip"
  ditto -c -k --keepParent "$RELOCATED_APP" "$NOTARY_INPUT"
  xcrun notarytool submit "$NOTARY_INPUT" --keychain-profile "$NOTARY_PROFILE" --wait
  xcrun stapler staple "$RELOCATED_APP"
  xcrun stapler validate "$RELOCATED_APP"
  codesign --verify --deep --strict "$RELOCATED_APP"
  spctl --assess --type execute --verbose=2 "$RELOCATED_APP"
else
  echo "Built an ad-hoc signed relocatable developer candidate; notarization was not requested."
fi

codesign --verify --deep --strict "$RELOCATED_APP"
ditto -c -k --keepParent "$RELOCATED_APP" "$STAGED_ARCHIVE"
"$ROOT/.venv/bin/python" "$ROOT/scripts/macos_distribution.py" verify-archive \
  --archive "$STAGED_ARCHIVE" \
  --forbid-path "$ROOT" \
  --forbid-path "$PUBLIC_SOURCE" \
  --forbid-path "$PYTHON_HOME" \
  --forbid-path "$HOME" \
  --forbid-path "$WORK" \
  --forbid-path "$RELOCATION_ROOT"
ARCHIVE_EXTRACT="$WORK/archive-extract"
mkdir -p "$ARCHIVE_EXTRACT"
ditto -x -k "$STAGED_ARCHIVE" "$ARCHIVE_EXTRACT"
MUSE_SLEEP_LAB_CACHE_DIR="$WORK/archive-cache" \
  "$ROOT/.venv/bin/python" "$ROOT/scripts/macos_distribution.py" verify \
  --app "$ARCHIVE_EXTRACT/Muse Sleep Lab.app" \
  --forbid-path "$ROOT" \
  --forbid-path "$PUBLIC_SOURCE" \
  --forbid-path "$PYTHON_HOME" \
  --forbid-path "$HOME" \
  --forbid-path "$WORK" \
  --forbid-path "$RELOCATION_ROOT"
codesign --verify --deep --strict "$ARCHIVE_EXTRACT/Muse Sleep Lab.app"
RELEASE_ARGS=(
  "$ROOT/scripts/macos_distribution.py" release-metadata
  --app "$RELOCATED_APP"
  --archive "$STAGED_ARCHIVE"
  --output "$STAGED_METADATA"
)
if [[ -n "$NOTARY_PROFILE" ]]; then RELEASE_ARGS+=(--notarized); fi
"$ROOT/.venv/bin/python" "${RELEASE_ARGS[@]}"
(
  cd "$RELEASE_STAGE"
  shasum -a 256 "$(basename "$STAGED_ARCHIVE")" > "$(basename "$STAGED_CHECKSUM")"
)

if [[ -e "$OUTPUT_APP" ]]; then
  mv "$OUTPUT_APP" "$BACKUP_APP"
fi
if [[ -e "$ARCHIVE" ]]; then BACKUP_ARCHIVE="$ARCHIVE.previous.$$"; mv "$ARCHIVE" "$BACKUP_ARCHIVE"; fi
if [[ -e "$METADATA" ]]; then BACKUP_METADATA="$METADATA.previous.$$"; mv "$METADATA" "$BACKUP_METADATA"; fi
if [[ -e "$CHECKSUM" ]]; then BACKUP_CHECKSUM="$CHECKSUM.previous.$$"; mv "$CHECKSUM" "$BACKUP_CHECKSUM"; fi

# Do not accept an interrupt between a successful rename and its rollback
# marker. This critical section is local-only and consists of four same-volume
# renames; normal build and verification work remains interruptible.
trap '' INT TERM HUP
mv "$RELOCATED_APP" "$OUTPUT_APP"
PUBLISHED_APP=1
mv "$STAGED_ARCHIVE" "$ARCHIVE"
PUBLISHED_ARCHIVE=1
mv "$STAGED_METADATA" "$METADATA"
PUBLISHED_METADATA=1
mv "$STAGED_CHECKSUM" "$CHECKSUM"
PUBLISHED_CHECKSUM=1
PUBLISH_COMPLETE=1

if [[ -e "$BACKUP_APP" ]]; then rm -rf "$BACKUP_APP"; fi
if [[ -n "$BACKUP_ARCHIVE" && -e "$BACKUP_ARCHIVE" ]]; then rm -f "$BACKUP_ARCHIVE"; fi
if [[ -n "$BACKUP_METADATA" && -e "$BACKUP_METADATA" ]]; then rm -f "$BACKUP_METADATA"; fi
if [[ -n "$BACKUP_CHECKSUM" && -e "$BACKUP_CHECKSUM" ]]; then rm -f "$BACKUP_CHECKSUM"; fi
trap on_signal INT TERM HUP

echo "Built $OUTPUT_APP"
echo "Archive: $ARCHIVE"
echo "Metadata: $METADATA"
echo "Checksum: $CHECKSUM"
