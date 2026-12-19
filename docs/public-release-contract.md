# Sharing Boundary

This repository is a cut of a larger private working repository. This
document records what stays out of it and what must remain true if it is
refreshed.

## What may be shared

- Source code, tests, lockfiles, and ordinary setup instructions.
- Synthetic fixtures and examples.
- Carefully anonymized hardware compatibility summaries.

## What must stay private

- Recordings, EDF or CSV files, SQLite databases, reports, logs, and support
  bundles from real sessions.
- Device identifiers, exact recording times, personal paths, and user names.
- Maintainer handoffs, internal agent notes, private hardware evidence
  (including any internal history folder), and local configuration.

## Product limits that must stay clear

- This is not medical software or a clinical PSG replacement.
- Sleep-stage output is experimental and not diagnostic.
- Real hardware support is limited to the documented short or nap Muse S path.
- Overnight and reconnect behavior are not accepted as reliable.
- Python package artifacts are technical release candidates, not a standalone
  app.
- A relocatable arm64 macOS 14+ app candidate may be built with an embedded
  locked CPython 3.12 runtime and application environment. It is not a public installer.
- Publishing that app as a consumer download requires Developer ID signing,
  notarization and stapling, a quarantined clean-machine external-Mac test,
  and a physical Muse acceptance pass.

## Export and scrub

Create a separate allowlisted export outside the private checkout:

    uv run python scripts/public_release.py export \
      --source . \
      --output /private/tmp/muse-sleep-lab-shareable-tree

Check the exported tree before copying it into a separate shareable repository:

    uv run python scripts/public_release.py check \
      --root /private/tmp/muse-sleep-lab-shareable-tree

In that separate repository, scan the selected history and verify the
synthetic smoke path from a clean checkout:

    uv run python scripts/public_release.py check \
      --root /path/to/shareable-repo \
      --history-ref HEAD \
      --require-main-only

Never mirror the private archive or publish all refs.
