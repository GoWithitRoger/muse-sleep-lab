# Scorer Result Schema

Muse Sleep Lab scorer results are compact JSON summaries so reports, UI panels, and future agent work can compare baseline and advanced results without learning each scorer's private format. The only writer today is the whole-night YASA pass in `muse_sleep_lab/night_analysis.py`, which builds its result with `build_scorer_result()` in `muse_sleep_lab/scorer_schema.py`.

This schema is for automatic sleep-stage research aids. It does not make any scorer a clinical PSG substitute.
Every generated result should carry the non-clinical boundary in `notes`; a model probability is not a signal-validity or contact measurement.

## File Naming

- Whole-night YASA: the `whole_night_scoring` object inside `night_analysis.json` (hypnogram in `night_yasa_hypnogram.csv`). Per-part `analysis_yasa_baseline.json` files belong to a removed pipeline; `scripts/move_legacy_part_analysis.py` moves them aside.
- The Muse heuristic and per-session AISleep import were removed and no longer write scorer results.
- The night-level AISleep experiment is attached as `night_aisleep.json` (and under `aisleep_experiment` in `night_analysis.json`) by `scripts/attach_aisleep_night.py`. It uses its own shape (`status`, `numerical_status`, `channel`, `stage_minutes`, `hypnogram`, `provenance`, `diagnostics`, `notes`), not the scorer result schema below.

## Required Keys

Every scorer-shaped JSON result should include:

| Key | Meaning |
| --- | --- |
| `schema_version` | Integer schema version. Current value: `1`. |
| `analysis_type` | `sleep_stage_scorer`. |
| `scorer` | Stable scorer id, such as `yasa_baseline`. |
| `scorer_version` | Package version, model version, commit hash, or `unknown` for an incomplete/failed run. A completed external import requires a concrete identifier. |
| `scorer_kind` | Broad lane. The whole-night YASA result uses `baseline`; `advanced_external` is reserved for a future external scorer. The value is not validated. |
| `status` | `running`, `done`, `failed`, or `not_applicable`. |
| `started_at` / `finished_at` | UTC ISO timestamps. `finished_at` may be null while running. |
| `error` | Null on success; concise failure reason otherwise. |
| `input` | Object describing the source directory, EDF path, channels, and primary channel. |
| `epoch_s` | Epoch length in seconds, usually `30`. |
| `epoch_count` | Number of scored epochs. |
| `stage_counts` | Count by emitted stage or label. |
| `confidence` | Mean/median confidence plus low-confidence epoch count when available. |
| `quality_flags` | Artifact, review-needed, low-confidence, and signal-quality limitations. Waveform quality is not verified contact/impedance telemetry (`contact_or_impedance_verified` is `false`). |
| `stats` | Sleep statistics when the scorer produces stage-compatible output. |
| `outputs` | Artifact paths, such as hypnogram CSVs, probabilities, plots, and reports. |
| `notes` | Conservative interpretation notes and scorer-specific caveats. |

`input` should include:

| Key | Meaning |
| --- | --- |
| `session_dir` | Directory the result was produced from (the night directory for whole-night YASA). |
| `edf_file` | EDF input used by the scorer, if any (null for whole-night YASA, which reads part snapshots). |
| `channels` | Channels available or used. |
| `primary_channel` | Main channel for single-channel scoring, if any. |

## Night staging input

`night_analysis.json` records the whole-night YASA pass in `whole_night_scoring`.
It is a full scorer-shaped result: all required keys above, with
`input.primary_channel` set to the scored derivation. It adds these keys:

| Key | Meaning |
| --- | --- |
| `input.eeg_derivation` | Scored EEG, such as `AF8-TP9` (frontal referenced to the opposite ear) or a single channel against the Muse reference. |
| `input.eog_derivation` | Bipolar `AF8-AF7` style eye-movement proxy, or null when that pair was not clean enough. |
| `input.reference` / `input.selection_basis` | Reference used and why the derivation was chosen. |
| `input.channel_artifact_epoch_fraction` | Per-channel fraction of epochs flagged as artifact. |
| `input.artifact_epoch_count` / `input.artifact_rule` | Epochs labeled `ART` and the rule that flagged them. |
| `parts` | Ordered `{session_id, compressed_start_s, duration_s}` spans concatenated for scoring; each duration is whole 30-second epochs. |
| `hypnogram_csv` | Whole-night epochs on the concatenated timeline (`night_yasa_hypnogram.csv`). |
| `errors` | Parts skipped, each with a `reason`: `unreadable`, `mismatched_input` (sampling rate or channels differ from the night's main recording), or `shorter_than_epoch`. Skipped parts report zero scored time; reports call out only the first two. |

`ART` epochs have no confidence and count as recorded-but-unscored time, not as Wake.

## Compatibility Notes

Failed or too-short analyses should still write schema-valid JSON with `status: failed` or `status: not_applicable`, a clear `error`, zero `epoch_count` when no epochs were scored, and any usable input/channel metadata.

Advanced scorers must stay isolated from the main app dependency stack until their install path, runtime, reproducibility, and noisy-Muse behavior pass the relevant research gate.
