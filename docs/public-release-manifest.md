# Sharing Manifest

The main Muse Sleep Lab working repository contains private evidence and
stays private. This repository is a separate allowlisted copy of it.

Create a clean tree outside the working checkout:

    uv run python scripts/public_release.py export \
      --source . \
      --output /private/tmp/muse-sleep-lab-shareable-tree

The exporter excludes recordings, generated bundles, private documentation,
agent configuration, hardware evidence, and local paths. Validate the result
and any history selected for sharing before changing repository visibility:

    uv run python scripts/public_release.py check \
      --root /private/tmp/muse-sleep-lab-shareable-tree

After copying only reviewed content into the separate shareable repository,
check its selected history and refs:

    uv run python scripts/public_release.py check \
      --root /path/to/shareable-repo \
      --history-ref HEAD \
      --require-main-only

Do not use `git push --mirror`, `git push --all`, or another all-refs operation
from the private working repository. Only intentionally created, scrubbed
history belongs in a shared repository.

From the reviewed public tree, create integrity-checked package candidates with:

    uv run python scripts/build_release_artifacts.py \
      --output-dir dist/release \
      --require-clean

Retain the wheel, source archive, `release-manifest.json`, and `SHA256SUMS`
together. A package candidate does not add hardware or clinical claims.

On an arm64 Mac running macOS 14 or newer, build the relocatable app candidate
from the reviewed tree with:

    scripts/build_macos_distribution.sh --require-clean

Retain the resulting `dist/Muse Sleep Lab.app`,
`dist/Muse-Sleep-Lab-<version>-macos-arm64.zip`, matching JSON metadata, and
`.zip.sha256` checksum together. The app bundle includes its locked CPython
runtime, native-dependency/path validation results, and generated
`ThirdPartyLicenses/inventory.json`. Its distribution manifest and release JSON
must continue to declare `public_installer: false` until Developer ID signing,
notarization/stapling, a quarantined clean-machine external-Mac test, and a
physical Muse acceptance pass are all complete.
