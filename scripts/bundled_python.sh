#!/bin/sh
set -eu

RESOURCE_ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
RESOURCE_ROOT_REAL="$(CDPATH= cd -- "$RESOURCE_ROOT" && pwd -P)"
DEFAULT_CACHE_PARENT="${HOME:-${TMPDIR:-/tmp}}"
CACHE_ROOT="${MUSE_SLEEP_LAB_CACHE_DIR:-$DEFAULT_CACHE_PARENT/Library/Caches/Muse Sleep Lab}"
case "$CACHE_ROOT/" in
  "$RESOURCE_ROOT"/*) CACHE_ROOT="$DEFAULT_CACHE_PARENT/Library/Caches/Muse Sleep Lab" ;;
esac
CACHE_ANCESTOR="$CACHE_ROOT"
while [ ! -e "$CACHE_ANCESTOR" ] && [ "$CACHE_ANCESTOR" != "/" ]; do
  CACHE_ANCESTOR="$(dirname -- "$CACHE_ANCESTOR")"
done
if [ -d "$CACHE_ANCESTOR" ]; then
  CACHE_ANCESTOR_REAL="$(CDPATH= cd -- "$CACHE_ANCESTOR" && pwd -P)"
  case "$CACHE_ANCESTOR_REAL/" in
    "$RESOURCE_ROOT_REAL"/*) CACHE_ROOT="$DEFAULT_CACHE_PARENT/Library/Caches/Muse Sleep Lab" ;;
  esac
fi
mkdir -p "$CACHE_ROOT/matplotlib" "$CACHE_ROOT/numba" "$CACHE_ROOT/python" "$CACHE_ROOT/xdg"
chmod 0700 "$CACHE_ROOT" 2>/dev/null || true

export PYTHONHOME="$RESOURCE_ROOT/.runtime"
SITE_PACKAGES="$RESOURCE_ROOT/.venv/lib/python3.12/site-packages"
export PYTHONPATH="$SITE_PACKAGES"
export PYTHONNOUSERSITE=1
export PYTHONDONTWRITEBYTECODE=1
export MPLCONFIGDIR="$CACHE_ROOT/matplotlib"
export NUMBA_CACHE_DIR="$CACHE_ROOT/numba"
export PYTHONPYCACHEPREFIX="$CACHE_ROOT/python"
export XDG_CACHE_HOME="$CACHE_ROOT/xdg"
unset PYTHONUSERBASE PYTHONSTARTUP VIRTUAL_ENV
unset DYLD_FRAMEWORK_PATH DYLD_INSERT_LIBRARIES DYLD_LIBRARY_PATH
exec "$RESOURCE_ROOT/.runtime/bin/python3.12" "$@"
