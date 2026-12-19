# 0001. Bounded Durable Recording Pipeline

- Status: accepted
- Date: 2026-05-28
- Decider(s): David Mease, Codex
- Context tags: acquisition, durability, session-lifecycle

## Context

Muse Sleep Lab must support naps and overnight captures without making recording duration determine in-memory buffering. The current recorder starts BrainFlow streaming, periodically writes checkpoint CSV segments, and at stop time calls `get_board_data` to export complete CSV/EDF artifacts. This worked for 30 minute sessions, but the UI change from a fixed 30 minute duration to an optional 12 hour safety cap exposed a bad architectural coupling: `stream_buffer_samples` sized BrainFlow's buffer from requested recording duration.

That coupling makes a product-level safety cap influence native streaming setup and memory pressure. It also makes finalization too dependent on one large in-memory retrieval at the end of the session. A gap-resilient sleep recorder should be able to run until the user stops it, while using bounded live/recovery buffers and continuously durable append-like persistence.

## Decision

The recording pipeline will become segment-first and bounded-buffered:

- BrainFlow's stream buffer is a short rolling acquisition buffer only. Its size is fixed by operational recovery needs, not by requested session duration.
- Durable EEG, auxiliary, and ancillary data are written throughout the recording as ordered segment artifacts. A session-level segment index in metadata, manifest, and SQLite is the source of truth.
- Live EEG uses only recent samples from the rolling buffer and must not depend on the final whole-session artifact.
- The final CSV/EDF/reportable artifacts are assembled from segment indexes during finalization or an explicit post-capture assemble job.
- Session duration is a policy field only: `run_until_stopped` plus an optional `safety_cap_s`. It must not control buffer allocation.
- There is one acquisition path. The current monolithic final `get_board_data` export path is replaced rather than preserved as a compatibility fallback.
- Failed, interrupted, or app-restarted sessions remain recoverable from the last complete segment and are marked with explicit completeness metadata.
- Segment writes are atomic. A segment is written to a temporary path, flushed, atomically renamed into place, then registered in SQLite/manifest with a `complete` marker. Startup reconciliation repairs the catalog from complete segment files and ignores incomplete temp files.
- Recording state is part of the acquisition contract, not a follow-up enhancement. Valid states are `starting`, `recording`, `stopping`, `assembling`, `finished`, `partial`, and `failed`; analysis is allowed only for finalized complete sessions unless an explicit recovery/assembly step has marked the session usable.

## Alternatives Considered

- Keep the current final-dump recorder with a smaller max buffer - rejected because it hides the bug while leaving overnight durability dependent on one terminal read.
- Add a second long-recording mode beside the current path - rejected because it creates two acquisition contracts and invites drift.
- Stream directly to final EDF only - rejected because CSV/checkpoint segments are easier to inspect, recover, test, and feed into multiple downstream assembly products.
- Store every live sample in SQLite - rejected because filesystem artifacts are already the project contract for raw data and are better suited for high-rate signals.

## Consequences

- positive: Overnight recordings can run with stable memory and bounded BrainFlow buffers.
- positive: Partial captures become useful after crash, app restart, or user stop.
- positive: Live display, raw durability, and final analysis artifacts become separate concerns.
- positive: Analysis can trust a manifest/index contract instead of discovering ad hoc files.
- negative: Finalization must deduplicate overlapping segments and validate continuity before writing EDF.
- negative: Existing tests around complete CSV/EDF creation need to move from "single final dump" assumptions to segment assembly checks.
- neutral: The UI can still present a simple Start/Stop plus optional safety cap; the architecture change is mostly below the user surface.

## Implementation Plan

Current implementation note, 2026-05-28: the real Muse recorder now uses bounded BrainFlow buffering, continuous destructive `get_board_data` drains for default EEG, auxiliary, and ancillary presets, atomic segment CSVs under `segments/`, and `segments/segment_index.jsonl`. Final BrainFlow CSVs are assembled from segment files after stop before optional EDF and signal-quality work.

1. Define the segment index schema and recorder state table first. Segment records include schema version, session id, stream kind, segment index, BrainFlow preset, board id, channel map version, row count, sample count, sample rate, timestamp row/index, first/last BrainFlow timestamp when present, elapsed start/end, relative path, completeness marker, and creation time.
2. Introduce a `RecordingSegmentWriter` owned by acquisition. It writes EEG, auxiliary, and ancillary segments with temp-file plus atomic-rename semantics, then registers only complete segments in SQLite and manifest.
3. Replace in-memory `checkpoint_segments` accumulation with manifest/SQLite segment discovery. Segment paths are written once, never retained as whole-session arrays.
4. Add startup/session reconciliation that scans the segment directory for complete segment files, repairs missing catalog rows, removes stale temp files, and records recovery evidence without touching raw samples.
5. Split finalization into `assemble_session_artifacts(session_id)`, which reads the segment index, sorts segments, removes overlap by timestamp/sample position, writes `brainflow_eeg.csv`, `brainflow_imu.csv`, `brainflow_ancillary.csv`, `eeg.edf`, and `signal_quality.json`, then updates metadata.
6. Make stop handling idempotent. Repeated stop/finalize calls should converge through `stopping` and `assembling` to `finished`, `partial`, or `failed`.
7. Change recorder duration semantics to `safety_cap_s: float | None`. The default product behavior is run until stopped. A safety cap stops the recorder loop only; it does not alter stream buffer sizing.
8. Update the CLI, backend payload, README, and UI copy so they say "Safety cap" rather than implying ordinary sleep duration. Remove or explicitly reject ambiguous internal `minutes` semantics instead of preserving a compatibility path.
9. Add synthetic and temp-directory tests for long requested durations, segment assembly, crash-like partial recovery, stop idempotency, and no duration-dependent buffer sizing or full-session array retention.
10. Update hardware acceptance docs after the first real Muse capture validates the segment-first path.

## Reviewer Notes

- Verify that no code path continues to concatenate all checkpoint segments in memory for long sessions.
- Verify that overlap removal is deterministic and timestamp-aware enough for BrainFlow CSV inputs.
- Verify that reports and analysis refuse active sessions and can consume finalized artifacts created by the assembler.
- Verify that legacy compatibility fields are removed or replaced only when the current UI/report consumers are updated.
- Verify that file-written/DB-missing, DB-written/file-missing, and manifest-partial cases are covered by reconciliation tests.

## References

- `muse_sleep_lab/recording.py`
- `muse_sleep_lab/server.py`
- `muse_sleep_lab/storage.py`
