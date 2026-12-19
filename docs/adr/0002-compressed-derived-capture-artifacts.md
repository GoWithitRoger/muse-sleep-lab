# 0002. Compressed Derived Capture Artifacts and Snapshot Pruning

- Status: accepted
- Date: 2026-10-30
- Status note, 2026-10-30: the one-time migration and the plain-CSV bridge
  removal described below are complete. `scripts/compact_recordings.py` and
  `storage_compaction.py` no longer exist, and per-session analysis (which
  created the session-level partial-analysis snapshots mentioned below) was
  removed with the per-part pipelines. Analysis snapshots now hold only the
  EEG stream, because nothing reads the IMU copy; the IMU name stays in
  `PRUNABLE_SNAPSHOT_FILES` so older snapshots can still be pruned. The
  decision text is kept as written.
- Decider(s): David Mease, Claude
- Context tags: storage, durability, analysis-snapshots

## Context

One real 8-hour night recorded in 50 parts used 4.1 GB. A synthetic 8-hour
night (`scripts/synthetic_full_night.py`) reproduces it: 2.06 GB after
capture, 3.13 GB after one night analysis, 4.20 GB after a second. Three
causes, largest first:

1. Every night-analysis run writes a new snapshot under `partial_analysis/`
   with fully re-assembled BrainFlow CSVs plus an EDF (about 1.07 GB per run
   for 8 hours), and old snapshots were never pruned.
2. The raw signal is stored twice per part: durable segment CSVs (the source
   of truth, ADR 0001) and the assembled root `brainflow_*.csv`.
3. BrainFlow CSV is fixed-width decimal text, about 11x larger than the 16-bit
   EDF of the same EEG. It compresses well: gzip level 6 shrinks a real
   111 MB part EEG CSV to 20 MB.

The snapshot CSVs cannot be hard links to segment files, because a snapshot
holds one timestamp-deduplicated concatenation of many segments.

## Decision

- **Segments are unchanged.** They stay uncompressed, append-once, atomically
  published CSVs, so acquisition, reconciliation, orphan salvage, and repair
  read them exactly as before. Compressing the durable source of truth was
  rejected: one damaged byte in a gzip stream loses the rest of that member.
- **Assembled BrainFlow CSVs are stored gzip-compressed** as
  `brainflow_eeg.csv.gz`, `brainflow_imu.csv.gz`, and
  `brainflow_ancillary.csv.gz` in part directories. Analysis snapshots hold
  only the EEG and IMU streams, compressed the same way, because analysis
  never reads ancillary data. When a snapshot's compressed stream is
  byte-identical to the part's root copy (the usual case for a finished
  part, since compression is deterministic), the snapshot holds a hard link
  instead of a second copy. Both files are only ever replaced by rename,
  never rewritten in place. The assembler still streams segments into a plain temporary
  file, then compresses it, fsyncs it, and atomically renames it into place.
  Artifact kinds (`brainflow_eeg_csv`, ...) are unchanged; only `metadata.json`
  `files` values and catalog paths name the `.gz` file.
- **Readers accepted both encodings until the one-time migration** (see the
  bridge-removal section). `read_brainflow_file` parses gzip with
  pandas (`float_precision="round_trip"`) and returns exactly what
  `DataFilter.read_file` returns for the plain text. The bounded structural
  check streams the gzip member once to inspect its first and last rows.
- **Reassembly replaces a legacy plain CSV.** After the `.gz` is durably
  published, the plain sibling it replaces is removed. Before this change the
  assembler overwrote that same file in place, so this is the same
  replacement, not new data loss. Stale catalog rows are reconciled.
- **Superseded night snapshots are pruned, not deleted.** After
  `night_analysis.json` and the report are written, the night's earlier
  snapshots of each fully scored part (`status == "done"`) lose only their
  re-derivable raw inputs: `brainflow_*.csv[.gz]` and `eeg.edf`. Hypnograms,
  stage probabilities, JSON results, and figures stay, plus a `pruned.json`
  record. Only snapshots named with this night's run prefix for that part
  (`night-<night>-<part>-<8 hex>`) and created before the current one are
  considered, so a concurrent newer run is never touched. Night analysis and
  the cached rebuild hold a per-night `fcntl` lock (`.night_analysis.lock`
  in the night directory); a second concurrent run fails loudly instead of
  pruning or overwriting the first. The pruning outcome, including errors,
  is written into `night_analysis.json`, and a partial unlink failure still
  leaves a `pruned.json` for what was removed before it propagates. A part whose rerun failed
  keeps its last scored snapshot whole. Session-level partial-analysis
  snapshots, which the catalog references, are never pruned.
- **Existing recordings** are converted only by the opt-in
  `scripts/compact_recordings.py`. It is dry-run by default and refuses to
  run while a recording or job is active. It compresses each legacy CSV,
  checks that the decompressed bytes hash to the original, and repoints
  catalog artifact and analysis-run rows at the `.gz` before moving that
  file's original. An interrupted run therefore leaves both encodings and
  correct catalog rows, and a rerun finishes through the duplicate path.
  Any compaction or verification error stops the run with an error naming
  the file; nothing is skipped and reported later. Where a crash left
  both encodings, it backs up the plain file only if the `.gz` holds exactly
  its bytes; otherwise it reports the pair. It prunes snapshots that no
  `night_analysis.json`, artifact row, or analysis-run row references. It
  backs up the catalog database and moves every original into
  `.backups/storage-compaction-<stamp>/`. Space is reclaimed only when the
  user deletes that backup.

## Alternatives Considered

- Hard-link snapshot CSVs to segments: impossible, because a snapshot CSV is
  a deduplicated concatenation, not a copy of any one file.
- Hard-link or clone snapshot CSVs to the root CSVs: only valid when both
  were assembled from the identical segment cutoff, which would have to be
  proven per run. It also leaves the root double storage untouched.
- Stop writing root CSVs and keep only segments: the root EEG CSV is the
  success marker for `finished`, startup repair, recovery eligibility,
  export, and downloads. Removing it would rewrite every one of those
  contracts for about 200 MB more saving per night than compression gives.
- Compress segments at rest after final assembly: this saves another
  ~0.8 GB per night but weakens the durable source of truth and touches
  reconciliation, orphan salvage, and integrity scanning. Deferred; see
  Consequences.
- `.npy` or BDF final streams: smaller than gzip text, but this is a new
  format for every reader and export consumer with no gain in durability.

## Consequences

- positive: Measured on a synthetic 8-hour night (2026-10-30, counting
  hard-linked files once): 2.06 GB to 1.31 GB after capture, 3.13 GB to
  1.37 GB after one night analysis, and 4.20 GB to 1.37 GB after two. A
  second analysis now adds 2.4 MB instead of 1.07 GB. Night analysis also ran faster (about 92 s instead of 120 s),
  because snapshots no longer assemble the ancillary stream.
- positive: Capture durability, the segment-index contract, and repair paths
  are unchanged; segments are byte-identical.
- negative: Reading a compressed final CSV costs a decompression. The
  structural check of a `.gz` is one sequential pass instead of two seeks;
  the server caches its result per file identity (device, inode, size,
  mtime), so session listings do not repeat it.
- negative: Readers keep a fallback to legacy plain CSVs. Removing it before
  every recording is compacted would make the structural check fail and
  start automatic repair of every legacy part. Remove the fallback once the
  compaction has been applied to the real recordings.
- negative: Downloads of raw CSV artifacts are now `.csv.gz`
  (`application/gzip`).
- neutral: Segments (about 1 GB per 8 hours) are now the largest item in a
  night. Compressing completed segments of terminal parts would need its own
  ADR.

## Legacy plain-CSV bridge removal

Reading plain assembled CSVs was a temporary bridge (the project's no-fallbacks
rule). `scripts/compact_recordings.py --apply` ran once on the real
recordings. It compressed 315 legacy CSVs, pruned 304 raw
files from unreferenced snapshots, and left no plain derived CSVs and no
dangling catalog rows. The follow-up change then removed the bridge:

- `stream_csv_path` is gone; callers name `brainflow_*.csv.gz` directly.
- `read_brainflow_file` and `assemble_brainflow_csv` raise `ValueError` for a
  non-`.gz` final CSV.
- The legacy-sibling removal, the plain names in `PRUNABLE_SNAPSHOT_FILES`,
  `KNOWN_SESSION_ARTIFACTS`, `session_export._ROOT_FILES`, and the plain
  temp names in `_cleanup_partial_finalization_temps` are gone.
- `muse_sleep_lab/storage_compaction.py` and `scripts/compact_recordings.py`
  are deleted. Its backup stays under `recordings/.backups/` until the user
  removes it.

The structural check keeps its plain branch only for segment files, which
are plain by design. A stray plain final CSV is ignored: the part has no
valid `brainflow_eeg.csv.gz`, so it is offered for repair from its segments.

## References

- `muse_sleep_lab/capture_materialization.py`
- `muse_sleep_lab/night_analysis.py`
- `docs/adr/0001-bounded-durable-recording-pipeline.md`
- `tests/test_storage_footprint.py`
