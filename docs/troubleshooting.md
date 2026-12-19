# Troubleshooting

Start with a synthetic run so a problem can be separated into installation,
pipeline, UI, and hardware causes.

## Clean-clone checks

```bash
uv sync --locked
uv run python scripts/public_smoke.py \
  --output-dir /private/tmp/muse-sleep-lab-public-smoke
```

The full pre-merge gate (tests, type check, lint, audits, public-release check,
release artifacts, smoke run, web checks, launcher build) is
`scripts/check_all.sh`; GitHub Actions does not run on the private repository.

For web-source work:

```bash
cd web
npm ci
npm run check
npm run build
```

The backend serves the last installed build from
`muse_sleep_lab/static/`. After a successful source build, run
`uv run python scripts/install_web_build.py` while no recording is active.

## Launcher and Bluetooth

Use the built macOS launcher for real Muse hardware so Bluetooth permission is
attached to the app identity. Quit other Muse-connected apps, keep the headset
near the Mac, and confirm the selected board and preset match the compatibility
matrix. The native macOS path is experimental and currently validated only for
short/nap captures.

If the launcher cannot find Python or the repository, set
`MUSE_SLEEP_LAB_HOME` and, when needed, `MUSE_SLEEP_LAB_PYTHON` to user-selected
runtime locations. Do not publish those local values in an issue or support
bundle. If another local service uses port 8765, the launcher starts the backend
with `--allow-port-fallback` and opens the loopback port it actually bound;
never open 8765 manually while the launcher is starting. Without that flag,
`scripts/run_lab_center.py` exits with an error when the port is taken.

If the launcher reports that another backend is using the recordings
directory, close the existing Muse Sleep Lab Center window or stop that backend
before launching again. The lock is released automatically after the backend
and any inherited recorder process exit; the small `.lab-center.lock` file may
remain and is harmless.

## Relocatable app candidate

Build the candidate only on an arm64 Mac running macOS 14 or newer:

```bash
scripts/build_macos_distribution.sh
```

The command must run from a prepared checkout with `uv sync --locked` already
complete. It creates the app, versioned zip, JSON metadata, and `.zip.sha256`
checksum under `dist/`. A default ad-hoc signature is expected for local
validation; it does not make the app a public installer or establish hardware
acceptance. The build also performs the installed backend/data-permission check
and headless authenticated Swift-launcher preflight without opening a browser
or requesting Bluetooth access.

If the command reports that macOS is required or that the host architecture is
wrong, rerun it on the target arm64 Mac. If its structural/path/native checks
fail, keep the existing app untouched, inspect the reported staging failure,
and fix the source or locked environment before retrying. For a distributable
build, provide `--codesign-identity` and `--notary-profile`; notarization also
requires a quarantined clean-machine external-Mac test and a physical Muse
acceptance pass.

The candidate uses `~/Library/Application Support/Muse Sleep Lab/recordings` by
default. Set `MUSE_SLEEP_LAB_RECORDINGS_DIR` before launching to use a different
root, and back up the entire directory before changing versions or paths.

## No samples or a failed recording

Inspect the session status, `recording_progress`, artifact list, and the final
error in the local UI/API. A connected device with no durable EEG samples is a
failure, not a successful recording. Failed or partial sessions preserve their
durable segments and can be repaired with:

```bash
uv run python scripts/assemble_session.py SESSION_ID --recordings-dir recordings
```

Do not attach raw EEG, EDF/CSV exports, databases, full reports, or unredacted
logs to a public issue. Use the redacted support-bundle command in `SUPPORT.md`
and inspect the archive before sharing it.

## Analysis and reports

Short recordings may produce a schema-valid `not_applicable` YASA result; this
does not invalidate the capture.

If night stages look implausible (mostly Wake, no N3), check `whole_night_scoring`
in `night_analysis.json`:
- `input.eeg_derivation` shows which electrodes were scored.
- `input.channel_artifact_epoch_fraction` shows which electrodes lost contact or
  saturated.
- A fallback to a single frontal channel means the ear electrodes (TP9/TP10)
  were unusable for most of the night. Reseat the band so they touch skin.

Results saved before whole-night scoring staged each recorder part separately
and must be re-run from Results; Epoch review and the results viewer ask for
that. `scripts/move_legacy_part_analysis.py` moves the outputs of the removed
per-part pipelines out of older session folders (dry run by default). Reports are
research aids, not diagnoses. Review signal quality, scorer confidence, flagged
epochs, and coverage before interpreting any label.

AISleep is an optional experiment attached with
`scripts/attach_aisleep_night.py`; Results shows its numerical warnings. Its
file shape is described in `scorer-result-schema.md`.
