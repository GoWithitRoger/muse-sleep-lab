#!/usr/bin/env bash
# Run the checks that .github/workflows/ci.yml runs, locally. GitHub Actions is
# not used on the private working repository, so this is the pre-merge gate.
# Usage: scripts/check_all.sh [--skip-launcher]
set -euo pipefail

cd "$(dirname "$0")/.."
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# Homebrew's Node 26 aborts vite and esbuild here; use the nvm Node 23 when present.
if [ -d "$HOME/.nvm/versions/node/v23.6.1/bin" ]; then
  export PATH="$HOME/.nvm/versions/node/v23.6.1/bin:$PATH"
fi

step() { printf '\n== %s\n' "$1"; }

step "Lockfile and environment"
uv lock --check
uv sync --locked

step "Python tests"
uv run python -m unittest discover -s tests

step "Compile and type check"
uv run python -m py_compile muse_sleep_lab/*.py scripts/*.py tests/*.py
uv run ty check
uv run ruff check .

step "Dependency audit (Python)"
uv export --locked --no-dev --no-emit-project --format requirements.txt > "$work/requirements.txt"
# The export pins every transitive dependency, so audit it as-is; pip-audit's
# own throwaway venv aborts in ensurepip on this Mac.
uv run --no-project --with pip-audit pip-audit --strict --disable-pip --no-deps -r "$work/requirements.txt"

step "Public-release boundary"
uv run python scripts/public_release.py export --source . --output "$work/public-tree"
uv run python scripts/public_release.py check --root "$work/public-tree"

step "Release artifacts"
uv run python scripts/build_release_artifacts.py --output-dir "$work/release"
(cd "$work/release" && shasum -a 256 --check SHA256SUMS)

step "Synthetic smoke run"
MPLCONFIGDIR="$work/matplotlib" uv run python -m scripts.public_smoke \
  --duration-s 90 --seed 20260712 --output-dir "$work/smoke" > "$work/smoke.json"

step "Web checks"
npm --prefix web ci
npm --prefix web audit --audit-level=moderate
npm --prefix web run check
npm --prefix web test
npm --prefix web run build

if [ "${1:-}" != "--skip-launcher" ]; then
  step "macOS launcher"
  uv run python -m unittest tests.test_macos_launcher_contract tests.test_macos_distribution
  scripts/build_macos_launcher.sh
fi

printf '\nAll checks passed.\n'
