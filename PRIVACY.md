# Privacy

Muse Sleep Lab is a local-first personal research tool. It is not a clinical
polysomnography system and should not be used for diagnosis or treatment.

## Data stored locally

Recording and analysis runs create sensitive artifacts in the active recordings directory,
including raw EEG and sensor data, EDF files, CSV exports, SQLite catalog rows,
signal-quality summaries, sleep-stage estimates, reports, device identifiers,
timestamps, and logs.

Source checkouts default to `<checkout>/recordings`. Installed commands on
macOS default to `~/Library/Application Support/Muse Sleep Lab/recordings`.
The recordings root and session directories are owner-only (`0700`) and the
catalog is owner-only (`0600`). Opening an existing data root tightens those
root/catalog permissions; it does not rewrite every historical artifact.

Do not upload `recordings/`, raw EDF or CSV files, databases, full reports, or
unredacted logs to issues or pull requests.

## Retention and backups

The project does not delete recordings automatically, including during package
upgrade or uninstall. You decide how long to
keep them and are responsible for deleting unneeded session folders and catalog
data. Deleting a session is not secure erasure from backups, snapshots, or
exports.

One-time migration scripts (`migrate_relative_paths.py`, `move_legacy_part_analysis.py`)
keep what they replace in `recordings/.backups/` and
`_legacy_part_analysis_backup_<date>/` inside the recordings root. These backups
are as sensitive as the recordings and are never deleted automatically.

Do not place recordings in shared or automatically synchronized locations
unless you accept that provider's storage and retention terms. Protect disks
and backups with normal operating-system encryption and access controls.

The `muse-sleep-lab-export` command creates a deliberately unredacted private
snapshot of one terminal session part. Snapshot directories and files are
owner-only and include a checksum manifest, but they may still contain raw EEG,
precise timestamps, device evidence, sleep-stage estimates, and reports. They
must be protected like the recordings root. They are not support attachments
and the current format does not claim to be restorable.

`scripts/export_results_snapshot.py` writes an owner-only results file for the
phone results viewer. It holds night ids, start and stop times, sleep-stage
estimates, and confidence values, but no raw EEG, recordings, or file paths.
Once imported, the viewer keeps it in the phone browser's storage. Share or
delete it like a report.

## Network and telemetry

The core application is a local service and does not intentionally upload
recordings or telemetry to a project-hosted service. Package managers, the
browser during development, and explicitly configured external tools may make
network requests. Optional research scorers may process data in an external
checkout selected by the user; treat that environment and its outputs as a
separate disclosure boundary.

## Local threat model

The default server binds to loopback and uses a per-launch token for local
request protection. The token is not authentication. A local process with the
user's permissions, a process that can read the recording directory, or a
person with access to an unencrypted backup may access sensitive data. Do not
expose the server on a shared network and inspect support bundles before
sharing; redaction is best effort, not a security guarantee.

## Sharing

Prefer synthetic sessions for reports and bug reproduction. If real hardware
evidence is necessary, redact device names, serial numbers, MAC addresses,
absolute paths, exact sleep times, raw samples, and generated sleep reports.

This public repository contains source code, tests and synthetic examples
only. It contains no real recordings or personal sleep results. Examples
added here must stay synthetic or carefully redacted. See `docs/public-release-contract.md` and
`docs/public-release-manifest.md`.
