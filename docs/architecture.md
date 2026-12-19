# Architecture

Muse Sleep Lab is a local-first macOS application for recording Muse S data and
reviewing research-oriented sleep outputs. It is intentionally a small local
pipeline rather than a hosted service.

## Data flow

```text
macOS launcher or CLI
        │
        ▼
local Lab Center HTTP/WebSocket server
        │
        ├── SQLite catalog: sessions, jobs, artifacts, night memberships,
        │   analysis runs
        │
        └── recordings/<session>/ filesystem artifacts
                ├── durable EEG/IMU/ancillary segments + segment index
                ├── assembled BrainFlow CSV and optional EDF
                ├── signal_quality.json
                └── night_analysis.json, night_report.html, and the whole-night
                    hypnogram (written beside the night's first part)
```

The launcher supplies the macOS Bluetooth permission context and starts the
backend, passing its bound loopback URL over a newline-delimited startup line.
The backend remains loopback-only and uses a per-launch token for API,
report, and recording-file routes. The web UI is a local client; it does not
upload recordings or require a hosted account.

Each backend holds a non-blocking, process-lifetime lock on its recordings
root before opening or reconciling the SQLite catalog. A second backend cannot
fall back to another port while sharing that catalog, so it cannot mark the
first backend's live recording stale. Recorder subprocesses inherit that lock:
if an emergency backend exit cannot reap a recorder, the orphan keeps the
catalog unavailable until it actually exits instead of racing a replacement
backend's startup reconciliation.

Session detail responses expose a browser-safe artifact projection rather than
catalog filesystem paths. Each projected artifact carries a stable catalog ID,
display metadata, availability, and an authenticated download URL. Downloads
are resolved from that session-owned catalog record, constrained to the
session directory and recordings root, reject symlinks throughout the path,
and stream from an already validated file descriptor. Session, night, and job
catalog responses use the same browser-safe projection boundary. The browser
never supplies an arbitrary filesystem path, the legacy broad recordings route
is disabled, and absolute paths are redacted from projected metadata.

Each session row also carries a monotonic `artifact_revision`. Artifact
membership additions and reconciliation removals increment it in the same
SQLite transaction as the catalog mutation; logical nights sum their parts'
revisions. The Archive includes this revision in its selected-detail cache key,
so late analysis and recovery outputs become visible without unconditional
detail polling or exposing filesystem timestamps.

Private session snapshots live behind a separate deep filesystem module. The
caller supplies only a catalog session ID, inclusion policy, and new
destination; the module owns terminal/quiescent admission, the export
allowlist, descriptor-anchored reads, source-change detection, path
sanitization, checksums, limits, private permissions, durability, cleanup, and
atomic publication. V1 snapshots cover one session part and intentionally omit
the catalog-wide database and recorder log. They are neither redacted support
bundles nor restorable backups; logical-night composition and import remain
future layers on the same format boundary.

File delivery uses one descriptor-anchored boundary. Static assets, night
reports, and catalog downloads are opened with a no-follow path
walk before their headers are committed, then streamed in fixed-size chunks.
Night reports remain inline; catalog artifacts are attachments. Heavy report and
artifact transfers share a small non-blocking concurrency budget, return a
short `Retry-After` response when saturated, and use a bounded socket timeout
so a stalled local client cannot indefinitely retain a worker and file
descriptor. Streaming never sends bytes beyond the size captured by the
validated descriptor.

Night analysis atomically replaces `night_analysis.json` and
`night_report.html`, so a refresh cannot publish partial output.

Analysis is night-keyed. Each recording part is only materialized into an
immutable verified snapshot; the whole night is then staged once as a single
recording and its epochs are mapped back onto each part's wall-clock time. A
part is `done` when its snapshot materialized and the whole-night span covers
it. The epoch review route (`GET /api/nights/{id}/epoch-review`) reads the
cached night result and the part snapshot that covers the chosen epoch. There
are no per-part YASA, Muse heuristic, or per-session report pipelines.
`scripts/move_legacy_part_analysis.py` moves the outputs of those removed
pipelines out of older session folders.

The launch token is bootstrapped only with the local application shell. API,
report, download, WebSocket, and authentication-error responses do not reissue
it, so a rejected request cannot acquire the credential it failed to present.

## Capture boundary

BrainFlow is the V1 acquisition path. EEG and other streams are drained into
atomic segment files while a recording is active. The segment index records
stream identity, channel/preset evidence, sample and timestamp spans, and
completeness. Final artifacts are assembled from complete indexed segments.
Before a clean finalization, reconciliation parses every indexed complete
segment and rejects empty, malformed, duplicate, symlinked, escaped, or missing
paths. Active snapshots, terminal finalization, and recovery share canonical
stream/session/board identity and path validation, including every intermediate
directory. Defensive assembly deduplicates normalized paths even if
reconciliation has already failed. Segment-file publication fsyncs both file
contents and the containing directory before its index row is appended;
symlinked index files or write-time segment directories are rejected.

`capture_materialization.py` is the deep boundary between those durable
segments and downstream consumers. It owns bounded, timestamp-aware BrainFlow
CSV assembly and creates stable active-analysis snapshots beneath
`partial_analysis/`. Snapshot creation reads complete indexed segments only,
never discovers unindexed orphan files, never mutates source metadata, manifest,
catalog rows, or root artifacts, and publishes a completed directory atomically.
Snapshot metadata records the source status and cutoff as provenance instead of
inventing a source stop time. A usable raw EEG CSV is the success boundary;
signal-quality and EDF failures remain derived errors.
Snapshot/root EDF and root signal-quality outputs are staged under hidden
names, fsynced, and atomically replaced; root publication refuses an existing
symlink.

Assembled BrainFlow CSVs, in a part directory and in a snapshot, are stored
gzip-compressed (`brainflow_*.csv.gz`); segments stay uncompressed. Snapshots
hold only the EEG stream (older snapshots may also hold a copied IMU file). `read_brainflow_file` reads them and
refuses an uncompressed final CSV; a part without a valid
`brainflow_eeg.csv.gz` is offered for repair from its segments. After a night
analysis is written, older snapshots that the same night made for a fully
scored part lose their raw inputs (CSVs and `eeg.edf`) but keep their
analysis outputs and gain a `pruned.json` record. See
`docs/adr/0002-compressed-derived-capture-artifacts.md`.

Manual post-capture recovery uses the same assembly boundary. The backend
admits recovery only for terminal sessions with at least one complete default
EEG segment whose final path is a regular, non-symlink file contained within
the session directory. A bounded numeric-envelope check prevents an empty or
plainly malformed final EEG CSV from suppressing recovery. Active and
nonterminal sessions, missing or invalid
segment evidence, and duplicate in-flight assembly jobs are rejected before a
job or session is mutated. Watchdog partial finalization and manual recovery
also share a per-session runtime claim, preventing the Archive from exposing or
starting a second finalizer during the brief failed-state handoff. Session detail exposes only a derived
`repairAvailable` capability so the client does not infer recovery safety from
status labels or browser-visible paths.

The catalog and filesystem are separate on purpose: SQLite makes sessions and
jobs discoverable, while high-rate raw and derived data stays in files. See
`capture-integrity.md` for orphan, missing-segment, timestamp, and coverage
semantics.

Session-state validation and updates run in one serialized SQLite transaction.
Per-session metadata writers cooperate through a file lock, merge durable error
evidence, and atomically replace `metadata.json`; manifests are also atomically
replaced after catalog mutations. SQLite and filesystem state still cannot form
one transaction, so startup reconciliation remains part of the durability model.

## Analysis boundary

YASA is the V1 baseline adapter, and AISleep is an isolated external research
experiment attached to a night afterwards (`scripts/attach_aisleep_night.py`).
YASA output records its version, input derivation, epoch duration, confidence,
quality flags, and provenance in the shape described by
`scorer-result-schema.md`. Neither is treated as clinical ground truth. Reports
always carry the non-clinical limitation and expose signal-quality caveats.

Night analysis materializes each recorder part into a verified snapshot and
then stages the night once. Recovered parts are
concatenated in wall-clock order. Each part is trimmed to whole 30-second
epochs of its indexed capture, so EDF padding cannot shift later parts and no
epoch mixes two recordings. Parts whose sampling rate or channels differ from
the night's main recording are reported and left unscored. YASA scores the
result, and each part's epochs are mapped back onto that part's wall time, so
inter-part and intra-part gaps stay gaps. YASA's time-of-night and
recording-normalized features require this: scoring parts separately made
every restart look like sleep onset and hid deep sleep. Gaps are still removed
for scoring, so those time features are compressed. `whole_night_scoring` is a
scorer-schema result with the derivation, confidence, artifact counts, and
per-part spans. Cached rebuilds reuse its hypnogram per part, so a part
removed from the night drops only its own stages.

Analysis orchestration consumes a materialized capture path. It does not parse
the acquisition segment index, choose BrainFlow filenames, or decide recovery
policy. This keeps active-snapshot consistency and failed-session orphan salvage
as distinct acquisition policies while sharing the same bounded CSV semantics.

## Synthetic path

The synthetic scenario generator uses the same durable capture, assembly,
analysis, and report boundaries without hardware. `scripts/public_smoke.py` is
the smallest supported end-to-end check; `docs/synthetic-showcase.md` shows the
expected public example. Synthetic truth sidecars are scenario fixtures, not
scorer labels or clinical validation.
