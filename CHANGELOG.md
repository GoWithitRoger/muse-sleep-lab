# Changelog

Note for readers of this public copy: the version labels below were milestones
in a private working repository. This repository was cut from it in 2026 and
has no published releases, installers or downloadable apps. Earlier entries
that mention signing, notarization or a macOS bundle describe work that was
later removed or not published.

## [Unreleased]

- Web UI modernized after a Modern Web Guidance audit (`legacy-scan` now
  reports 0 findings in `web/`):
  - Results viewer: the Simple/AASM switch is a labelled group of
    `aria-pressed` buttons instead of a `tablist` with no tabs; the selected
    night and section are exposed with `aria-current`. "Remove all nights from
    this device" asks for confirmation in a native modal `<dialog>` (Cancel
    focused first) instead of `confirm()`, and reports removal failures.
  - Lab Center: job progress uses a native `<progress>`. The full-night report
    frame sizes itself to the report with a `ResizeObserver`, so it grows and
    shrinks as report sections open and close; the timer-based resizing and its
    silent fixed-height fallbacks are gone. Report load errors and **Retry** now
    appear next to the visible report; they previously lived only in a hidden
    duplicate report panel, which also loaded every report a second time and
    has been removed.
  - Lab Center polling (session catalog every 10 s, jobs every 2.5 s) pauses
    while the tab is hidden and refreshes as soon as it is shown again.
    Recording is unaffected; it runs in the backend.

- Removed the ticket catalog: the `/api/tickets` route, the seeded roadmap
  tickets, and the matching web code are gone. Existing `tickets` tables in old
  databases are left untouched.
- Removed implicit defaults. `analyze_night.py`, `assemble_session.py`, and
  `export_results_snapshot.py` now default `--recordings-dir` to the app
  recordings directory (as the other scripts already did) instead of
  `./recordings`; `prepare_aisleep_night.py` requires an explicit `--channel`;
  `LabStore` and `run_server` require an explicit recordings root. The launcher
  passes `--allow-port-fallback`, and the `--launcher-fallback` alias is gone.
  Stage labels now come from one module, `muse_sleep_lab/stages.py`; emitted
  JSON is unchanged.
- Added `scripts/check_all.sh` as the local pre-merge gate (tests, type check,
  `ruff`, audits, public-release check, release artifacts, synthetic smoke, web
  checks, launcher build). The CI jobs now skip private repositories, where
  GitHub Actions does not run.
- Moved dated handoffs, hardware reports, the retired ticket queue, and the
  2026-09-07 assessment into an internal history folder; these are internal
  notes not included here and remain excluded from the shareable export.
- Removed the legacy plain-CSV bridge now that the one-time compaction has
  run on the real recordings. Assembled BrainFlow CSVs must be
  `brainflow_*.csv.gz`; reading or assembling an uncompressed final CSV
  raises, and a part without a valid compressed EEG CSV is offered for
  repair from its segments. `scripts/compact_recordings.py` and
  `muse_sleep_lab/storage_compaction.py` are deleted.
- A recorded night now takes much less disk space: a synthetic 8-hour night
  analyzed twice dropped from 4.20 GB to 1.37 GB. Assembled
  BrainFlow CSVs are stored as `brainflow_*.csv.gz` in part directories and
  analysis snapshots. Durable segments are unchanged. Re-running night
  analysis no longer adds a full raw copy per run: older snapshots of the
  same night keep their results but lose their re-derivable CSVs and
  `eeg.edf`, recorded in `pruned.json`. Snapshots no longer carry the unused
  ancillary or IMU stream. Raw CSV downloads are now `.csv.gz`. Existing
  recordings were converted once by a verified, backed-up compaction that has
  since been removed (see the bullet above and
  `docs/adr/0002-compressed-derived-capture-artifacts.md`).
- Removed the per-part analysis pipelines. Night analysis now only
  materializes each recording part and stages the whole night once; part status
  is `done` when its snapshot materialized and the whole-night span covers it.
  Deleted the Muse signal heuristic and its night-report tab, per-channel YASA
  comparison, scorer agreement, the per-session report, per-session
  `analyze`/`analyze-advanced`/`analyze-ai` routes and workers,
  `scripts/analyze_session.py`, `analyze_muse_nap.py`, `score_sleep.py`,
  `compare_scorers.py`, and `import_aisleep_spike.py`, the `--score-after`
  recorder option, and the AF7 "auto fallback" channel choice. Epoch review is
  now `GET /api/nights/{id}/epoch-review` (notes at `POST
  /api/nights/{id}/review-notes`), reading the cached whole-night hypnogram and
  the EEG of the part that covers each epoch; it returns 404 or 409 asking for
  a night analysis run when none is current. Re-run night analysis for nights
  analyzed before this change. `scripts/move_legacy_part_analysis.py` moves
  old per-part outputs into `_legacy_part_analysis_backup_<date>/` (dry run by
  default, `--apply` to move, never deletes). Review notes saved against
  individual parts stay in those part folders and are not shown in the
  night-keyed review.
- Added a read-only results viewer (PWA, phone-sized layout) served by the Lab
  Center at `/viewer.html`; phone install awaits separate hosting. It ships
  with a night-based `sleep_results_summary` v2 contract,
  `GET /api/nights/{id}/summary`, and `scripts/export_results_snapshot.py`.
  The hypnogram keeps unrecorded and unscored time on the wall-clock timeline,
  classic sleep efficiency is not shown, and the viewer's service worker only
  controls viewer pages.
- Recording and artifact paths are now stored relative to the recordings root
  in SQLite rows, manifests, and analysis JSON (including night analysis parts
  and `whole_night_scoring.hypnogram_csv`), so the recordings folder or the
  project folder can be moved or renamed without breaking existing sessions.
  Readers still accept older absolute paths and project-relative
  `recordings/...` paths; an absolute path from a moved tree resolves to the
  same suffix under the current root. Cached night rebuilds always write the
  report beside its analysis. Existing data is normalized only by the opt-in
  `scripts/migrate_relative_paths.py --apply`. It refuses to run during an
  active recording or open background job, backs up the catalog database and
  every JSON file it will rewrite under `recordings/.backups/`, skips and
  reports any row or file written after it planned, and is safe to re-run.
- Night staging now scores every recovered part as one continuous YASA
  recording instead of scoring each recorder part separately. YASA's
  time-of-night and recording-normalized features made every restarted part
  look like sleep onset and hid deep sleep. Each part is trimmed to whole
  30-second epochs so no epoch mixes two recordings. Gaps are removed for
  scoring, so YASA's time features see compressed rather than true clock time.
  Automatic montage selection uses the least-artifacted frontal-to-contralateral-
  temporal derivation (AF8-TP9 or AF7-TP10), with the bipolar AF8-AF7 pair as a
  rough eye-movement proxy when clean, and falls back to the cleanest frontal
  channel. Saturated, flat, or grossly disturbed epochs are labeled ART and
  left unscored instead of being staged as Wake. `whole_night_scoring` is a
  full scorer-schema result with the derivation, confidence, artifact counts,
  and per-part spans. Cached rebuilds map each part's epochs independently, so a
  part that leaves the night drops only its own stages. Results remain
  unvalidated research estimates; REM is still likely underestimated on Muse data.
- Fixed the session report counting artifact and transition labels as sleep
  or wake, non-strict final CSV assembly publishing a torn segment append,
  night-long growth of the duplicate-timestamp set during finalization, and
  cached night rebuilds dropping the gap before the first capture.
- Moved active-capture analysis snapshots behind one capture-materialization
  boundary. Analysis no longer parses segment indexes or calls private recorder
  helpers; snapshots now use complete indexed segments only, publish atomically,
  preserve explicit source provenance without pretending capture stopped, and
  keep valid raw EEG usable when signal-quality or EDF derivation fails.
- Routed the built-in synthetic recorder through the same bounded durable
  segment/index/final-assembly contract as native capture, so long demo runs no
  longer accumulate the whole session in memory and support live partial analysis.
  The full-night and soak harnesses now reread that durable index for final
  assembly instead of retaining a parallel in-memory path ledger.
- Made durable-segment finalization fail closed for zero-byte, malformed,
  duplicate, symlinked, and escaped complete segments, with structured
  integrity evidence instead of silently omitting unreadable data. Recovery
  now requires canonical stream/session/board identity, rejects intermediate
  symlinks, requires usable EEG output before reporting success, and salvages
  only strictly named segments orphaned by an index-write failure while
  preserving the failed-integrity status. Segment publication now fsyncs its
  parent directory, symlinked index/write directories are rejected, and root
  EDF plus signal-quality export use no-follow, atomic publication.
- Added a monotonic artifact-catalog revision so late analysis/recovery outputs
  appear automatically in the selected Archive part, and made recovery
  eligibility reject zero-byte or malformed final EEG envelopes.
- Hardened redacted support-bundle creation against symlink disclosure and
  output clobbering with private temporary files, no-follow reads, size-bounded
  cleanup, fsync, and atomic no-clobber publication.
- Added a private terminal-session snapshot command with a strict artifact
  allowlist, path sanitization, descriptor-anchored copying, checksums,
  consistency checks, capacity and size limits, private permissions, and
  failure-atomic publication outside the recordings root.
- Added a guarded Archive recovery action for rebuilding final artifacts from
  durable capture segments. Recovery now rejects active, nonterminal,
  segmentless, escaped-path, and duplicate-running requests before mutating
  session or job state, shares a per-session claim with watchdog finalization,
  and refreshes the UI automatically when work finishes.
- Unified Archive around one selected-night control, human-readable job status
  labels, and explicit selected-row accessibility state.
- Added validated wheel/source-archive release candidates with versioned
  manifests, SHA-256 checksums, clean-install backend verification, packaged
  web-asset checks, and CI parity across both archive types.
- Moved installed-command data defaults to stable platform application-data
  storage while preserving source-checkout behavior, and tightened recordings,
  session, catalog, and new-file permissions for sensitive local data.
- Closed nested-symlink disclosure in the public exporter and made launcher
  bundle replacement clean, allowlisted, signed, verified, and interruption-safe.
- Added a relocatable arm64 macOS 14+ developer app candidate with an embedded
  locked CPython 3.12 runtime and 40 packages, bundle-relative runtime
  discovery, path/native-dependency sanitization, and copied license inventory.
- The app build now relocates before structural validation, emits a versioned
  app archive with JSON metadata and SHA-256 checksum, verifies the installed
  backend and data permissions, and runs a headless authenticated Swift-launcher
  preflight without browser or Bluetooth access.
- Hardened the standalone app against post-sign cache mutation and build-path
  disclosure, bound release metadata to the archived manifest, validated the
  extracted archive, made output replacement rollback-safe, and added a
  graceful authenticated launcher shutdown that reaps the backend before exit.
- Deferred the YASA/Matplotlib analysis stack until analysis starts, reducing a
  clean-cache backend import from roughly 15 seconds to under one second.
- Kept ad-hoc signing as the local default and Developer ID signing,
  notarization/stapling, quarantined clean-machine testing, and physical Muse
  acceptance as explicit public-download gates.
- Simplified the project documentation around a private, local-first source workflow.
- Polished the operational Lab Center with truthful startup and partial-failure states,
  keyboard-complete tab navigation, responsive Archive containment, and content-sized
  embedded reports.
- Made session metadata and manifests atomic, preserved watchdog error evidence across
  recorder writes, serialized session-state transitions, and rejected unknown catalog fields.
- Made web-build installation interruption-safe, hardened static-file containment,
  and added CI checks for backend-served assets plus a real macOS launcher build.
- Made embedded reports refresh automatically after successful analysis, with explicit
  loading, ready, failure, and retry states; added cache-safe delivery for UI assets,
  APIs, reports, and recording artifacts plus an end-to-end backend runtime smoke test.
- Updated the locked web and Python dependency trees to patched PostCSS, Nano ID,
  Pillow, and setuptools releases, removing the known security advisories.
- Added selected-part artifact provenance to Archive, grouped raw capture,
  metadata/quality, and diagnostic outputs, with clear unavailable states and
  collapsed recovery checkpoints.
- Replaced browser-visible artifact paths with redacted catalog projections and
  authenticated, session-scoped download URLs that reject symlinks and stream
  large files without the prior in-memory response limit.
- Closed adjacent local-data boundaries by preventing authentication failures
  from reissuing the launch token, projecting session/night/job catalogs without
  private filesystem fields, disabling the broad recordings-file route, and
  opening downloads through a no-follow descriptor walk.
- Unified static, report, report-image, and artifact delivery around anchored
  descriptor streaming; allowlisted report images, atomically generated report
  HTML, bounded concurrent heavy transfers, and kept API requests responsive
  when local download capacity is saturated. Preserved browser-safe local report
  URLs through privacy projection and made embedded report tables responsive on
  narrow screens.

This project follows a lightweight Keep a Changelog-style record. Each public
release gets a dated section, links to the relevant GitHub milestone or issues,
and a clear list of known limitations. Release notes must not include personal
recording evidence or unredacted diagnostic artifacts.

## [0.1.0-alpha.5] - 2026-07-11

Public-boundary hardening release.

- Scans every reachable selected-history snapshot and rejects symlinks during
  public export.
- Restricts Python source distributions to the public documentation allowlist.
- Adds a clean-wheel smoke job to CI and checksums the final post-notarization
  app archive when notarization is configured.

## [0.1.0-alpha.4] - 2026-07-11

Publication metadata correction release.

- Aligns the tagged public manifest and documentation with the published
  alpha4 source tree.
- Carries forward the tested experimental Python wheel and source distribution
  from alpha3.

## [0.1.0-alpha.3] - 2026-07-11

Packaging and documentation follow-up release.

- Added experimental Python package metadata, console entry points, and a
  clean-environment synthetic smoke path.
- Added a relocatable macOS bundle builder with user-data redirection and
  bundle-relative runtime discovery.
- Kept Developer ID signing and notarization as explicit release gates; the
  local validation artifact is ad-hoc signed and is not presented as a public
  installer.
- Recorded fresh app-launched hardware failure evidence without widening the
  tested short/nap compatibility claim.

## [0.1.0-alpha.2] - 2026-07-11

Corrective public-alpha release.

- Stabilized durable segment ordering for synthetic multi-stream captures.
- Made the preflight explanation consistent across macOS and non-macOS checks.
- Renamed optional external scorer jobs so the UI consistently describes them
  as research work rather than AI staging.
- Made the immediate-stop synthetic test accept the legitimate race where a
  sample arrives before stop while preserving the zero-sample failure contract.

## [0.1.0-alpha.1] - 2026-07-11

Initial source-only experimental alpha.

- Added a synthetic-first capture, analysis, and report smoke path that works
  without Muse hardware.
- Added loopback-only server boundaries, bounded payloads, durable segment
  integrity checks, and redacted support bundles.
- Added research-safe YASA, Muse heuristic, scorer comparison, and isolated
  external-import contracts with provenance and non-clinical notices.
- Added Apache-2.0 licensing, public privacy/security/contribution guidance,
  locked dependency checks, CI, and a sanitized public-history export workflow.

Known limitations: Muse S native macOS BLE is experimentally validated only for
short/nap captures; overnight/reconnect reliability, a public macOS
application download, and an installable Python package are separate follow-up
gates.

- Public-readiness work is being completed before the first source alpha.

## Release policy

- Source releases use semantic versioning with an `-alpha`, `-beta`, or other
  pre-release suffix while the product remains experimental.
- Every release must pass the public scrub, license/security, clean-clone
  synthetic, and relevant test/build gates.
- Hardware and overnight claims are released only with fresh, anonymized
  evidence and explicit compatibility notes.
- Research-only scorer integrations and external environments are listed as
  research integrations, never as validated clinical features.
- A release may be withdrawn or superseded if a privacy, security, licensing,
  or data-integrity problem is discovered.
