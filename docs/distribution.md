# Distribution and upgrades

Muse Sleep Lab has three local distribution surfaces and one public-release
gate:

1. The source checkout remains the hardware-development and acceptance path.
2. Versioned Python wheel and source-archive candidates provide a reproducible
   technical installation path.
3. A relocatable macOS arm64 app candidate provides a self-contained runtime
   for technical verification.
4. A public standalone macOS download remains a separate release gate.

## Source checkout

Use `uv sync --locked` to create the locked development environment. Build the
web source and source-local launcher with the commands in `README.md`. The
launcher records this checkout's path, is ad-hoc signed, and uses the checkout's
`recordings/` directory. It must not be presented as a portable installer.

The launcher build is interruption-safe: it compiles and signs a clean staging
bundle, rejects unexpected files and links, and replaces the previous bundle
only after verification. If port 8765 is occupied, it opens the authenticated
loopback URL reported by its own backend child.

This source-local launcher remains the hardware-development and real Muse
acceptance path. Do not substitute the distribution candidate for the
source-local hardware workflow.

## Python release candidates

Build the package archives and integrity metadata with:

```bash
uv run python scripts/build_release_artifacts.py --output-dir dist/release
```

For a release checkout, add `--require-clean`. The output contains a wheel,
source archive, `release-manifest.json`, and `SHA256SUMS`. The manifest records
the exact package version, source commit/dirty state, archive sizes and hashes,
archive-contract results, and conservative product claims. Both archives must:

- carry the same version in package and metadata;
- include the backend-served web build and its referenced assets;
- expose the server, private-session export, recorder, and synthetic-smoke
  commands;
- contain no links, traversal paths, private directories, common credentials,
  personal home paths, or real Muse identifiers;
- install into clean Python 3.12 environments and pass
  `python -m scripts.verify_installed_release`.

The installed verifier boots the package outside the checkout, establishes the
local token cookie, checks the application shell and preflight API, and verifies
private data permissions. The CI workflow additionally runs the synthetic capture, analysis,
and report smoke from the wheel; locally, `scripts/check_all.sh` runs the same
smoke from the source tree.

## Data location and upgrades

Source-checkout commands default to `<checkout>/recordings` (resolved by `default_recordings_dir()` in `muse_sleep_lab/paths.py`). Installed commands
use `~/Library/Application Support/Muse Sleep Lab/recordings` on macOS. Override
either with `--recordings-dir` (or `--output-dir` for the recorder) or the
`MUSE_SLEEP_LAB_RECORDINGS_DIR` environment variable.

Muse Sleep Lab creates or tightens the recordings root and each session
directory to owner-only `0700`; the SQLite catalog is `0600`, and app/recorder
processes use a private file-creation mask. The application never migrates,
replaces, or deletes an older data directory automatically.

Before changing paths, stop the app and copy the entire recordings directory,
including the SQLite catalog, hidden lock files, session folders, and durable
segments. Start the upgraded version against the copied directory and confirm
the Archive before removing the old copy.

Installing a newer wheel replaces code, not recordings. Uninstalling the Python
package also leaves recordings intact. Delete the data directory only after an
explicit backup decision; deletion is not secure erasure from snapshots or
backups.

## Targeted private session snapshots

For an inspectable copy of one terminal session part, use the export command
with a new destination outside the recordings root:

```bash
muse-sleep-lab-export SESSION_ID \
  --recordings-dir "/path/to/recordings" \
  --destination "/path/to/new-private-snapshot"
```

The exporter resolves the source from the catalog, admits only terminal parts
without active jobs, and copies a deliberate allowlist through descriptor-
anchored no-follow reads. It streams with file/member/aggregate limits,
rechecks catalog and filesystem generations, hashes each source and output,
uses owner-only permissions, fsyncs the complete staging tree, and publishes by
one sibling rename. Existing destinations are never intentionally replaced.
If the final parent-directory fsync fails after that rename, the command reports
the durability error and leaves the complete snapshot in place rather than
risk deleting content that another process may have added.

The snapshot excludes the catalog-wide SQLite database, recorder logs, support
bundles, unknown files, and absolute catalog paths. JSON evidence is sanitized
for local filesystem paths, so source and output digests may differ and the
manifest records the transformation. This is a focused private evidence copy,
not the whole-root backup procedure above and not a restorable-backup claim.
Logical-night export, import verification, app-managed retention, and an
Archive save-panel flow remain later product decisions.

## Relocatable macOS app candidate

On an arm64 Mac running macOS 14 or newer, run this from a prepared source
checkout:

```bash
scripts/build_macos_distribution.sh
```

The command creates a staging app with the locked CPython 3.12 runtime and its
application environment, then materializes links, sanitizes build-machine paths and native
dependencies, copies third-party license files, and writes a bundle
`distribution-manifest.json` plus `ThirdPartyLicenses/inventory.json`. The app
is relocated before structural validation so the checks do not only validate
the build location.

The default ad-hoc build runs the installed backend/authenticated data-
permission verifier, a headless Swift launcher self-test, and the 90-second
synthetic capture-analysis-report smoke. The self-test checks authenticated
readiness and graceful backend reaping without opening a browser or requesting
Bluetooth access. Runtime caches are forced outside the signed app; the builder
then re-verifies the signature, scans the final archive for unsafe members and
private build paths, extracts it, and verifies the extracted app again. Prior
release outputs remain in place until every gate passes. The arm64 macOS CI job
repeats this clean-worktree build. Successful output is:

```text
dist/Muse Sleep Lab.app
dist/Muse-Sleep-Lab-<version>-macos-arm64.zip
dist/Muse-Sleep-Lab-<version>-macos-arm64.json
dist/Muse-Sleep-Lab-<version>-macos-arm64.zip.sha256
```

The script prints those paths after the checks pass. The JSON contains the
archive digest, signing mode, notarization state, architecture, minimum macOS,
source state, and conservative claims. The app's default data root is
`~/Library/Application Support/Muse Sleep Lab/recordings`; set
`MUSE_SLEEP_LAB_RECORDINGS_DIR` to override it. Writable Python, Numba,
matplotlib, and XDG caches default to `~/Library/Caches/Muse Sleep Lab` and are
never written into the signed application bundle.

For a Developer ID build with notarization, provide both explicit release
inputs:

```bash
scripts/build_macos_distribution.sh \
  --codesign-identity "Developer ID Application: Example (TEAMID)" \
  --notary-profile "muse-sleep-lab"
```

The profile is passed to `xcrun notarytool`; it cannot be used with the default
ad-hoc identity. `--require-clean` is available for release builds, and
`--output-app PATH` selects a different `.app` destination.

## Public standalone macOS gate

The app candidate is not a public installer. Before publishing it as a consumer
download, all of these gates must pass:

- Developer ID application signing;
- notarization and stapling;
- a quarantined clean-machine launch test on an external Mac; and
- a physical Muse acceptance pass.

Until then, describe the app as a relocatable developer candidate, keep the
source-local launcher as the hardware path, and describe Python archives as
technical release candidates. The candidate does not add hardware, overnight,
reconnect, or clinical claims.
