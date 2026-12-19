# Support

Muse Sleep Lab is a local-first personal research tool. It is not a clinical
system, diagnostic aid, or source of medical advice.

## Getting help

- Read README.md for setup and day-to-day commands.
- Read PRIVACY.md before sharing logs, reports, recordings, or hardware evidence.
- Read SECURITY.md for security and privacy boundaries.
- Use docs/synthetic-fixtures.md to create no-hardware reproductions.
- Use docs/hardware-compatibility.md to classify hardware paths.
- Use docs/project-scope.md for product limits.
- Use docs/distribution.md for source, package, data-location, upgrade, and launcher instructions.
- Use docs/public-release-contract.md for what this repository does and does not contain.

Prefer synthetic reproductions. Do not attach raw recordings, EDF files, CSV
exports, SQLite databases, reports, or unredacted logs to issues.

For a hardware report, include the Muse model, board/preset selection, macOS
version, launch path, final status, artifact names, and short redacted error
snippets.

For a redacted diagnostic bundle:

    uv run python scripts/create_support_bundle.py recordings/SESSION_ID \
      -o /private/tmp/muse-support-bundle.zip

Inspect the bundle before sharing. It is for diagnostics only and does not
include raw signal files, reports, SQLite databases, or screenshots.
Bundle creation refuses symlinked diagnostic sources, destinations inside the
session directory, and existing output paths. Choose a new ZIP filename rather
than overwriting an earlier bundle.

## Clinical boundary

This project cannot diagnose sleep disorders, validate treatment, or replace
polysomnography. Automatic staging outputs are research aids for personal
review only.
