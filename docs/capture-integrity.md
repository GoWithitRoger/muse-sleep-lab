# Capture Integrity

Muse Sleep Lab treats a recording as a set of durable stream segments plus a
segment index, final artifacts, and catalog metadata. A session is not
considered trustworthy merely because a recorder process stopped normally.

## Integrity evidence

When durable segments are present, `metadata.json` contains a
`segment_integrity` object with:

- indexed and filesystem segment counts;
- orphan and missing segment paths;
- invalid index-row and unreadable/empty segment counts;
- duplicate complete-segment paths;
- timestamp gap and overlap counts;
- total timestamp gap duration; and
- non-monotonic segment count.

The recorder also records drain, segment-write, index-write, recovery, and
coverage errors in the metadata error list. The job result exposes the same
integrity summary when finalizing a real recording or an explicit segment
assembly.

Recorder and backend-watchdog metadata writes share a per-session lock. They
atomically replace `metadata.json` and merge error entries so a late recorder
snapshot cannot erase failure evidence appended by the supervising process.
Manifest files are atomically replaced as well; catalog/manifest drift is still
repaired by reconciliation because SQLite and filesystem updates are separate.

## Status semantics

- `finished` means required EEG artifacts were assembled and no known stream,
  coverage, or durable-segment integrity error remained.
- `failed` means the part has evidence of an unrecoverable or unverified
  capture/integrity problem. Available partial artifacts remain reviewable.
- `partial_failed` is the assembly heartbeat status used while preserving
  artifacts from a failed part; it is not a successful recording state.
- A logical night may be `fragmented` when a restart chain includes failed
  parts. Its `recorded_duration_s` is based on verified EEG capture duration,
  not failed-part wall-clock time or requested duration.

Timestamp gaps and overlaps are evidence of discontinuity, not proof of sleep
stage behavior. Synthetic recovery tests exercise these states, but only a
fresh app-launched Muse run can establish hardware reconnect behavior.

## Repair boundary

`scripts/assemble_session.py` and the Lab Center assembly endpoint can rebuild
derived artifacts from indexed durable segments. A strictly named, regular
segment orphaned because its index append failed is salvaged into the partial
artifacts in segment-number order, while the orphan evidence keeps integrity
failed. Missing segments, incomplete index rows, zero-byte or malformed
segments, duplicate paths, symlinked or escaped paths, and timestamp
inconsistencies are never silently treated as a complete recording. Recovery
also refuses to report success unless assembly produced a multi-sample EEG CSV.

Recovery eligibility also performs a bounded structural check of the first two
and last two numeric rows in the final BrainFlow EEG CSV. This rejects
single-sample impostors and detects missing, zero-byte, truncated-envelope, and
plainly malformed final outputs without loading an overnight file into memory.
It is not a persisted cryptographic checksum: same-shape corruption confined
to the interior of a file remains a future artifact-verification concern.
For a compressed `brainflow_eeg.csv.gz` the same envelope check streams the
gzip member once (memory stays bounded to two 64 KiB windows), so a truncated
or corrupt compressed file also fails the check and makes repair available.
