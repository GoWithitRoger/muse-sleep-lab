# Synthetic Fixtures

Synthetic fixtures are deterministic no-hardware sessions for screenshots,
report review, UI smoke tests, and analysis/report regression checks. They are
pipeline fixtures only: they are not Muse hardware acceptance evidence and they
do not establish clinical ground truth.

## Artifact Policy

- Generate fixtures under `/private/tmp` or another ignored scratch directory.
- Do not commit generated session folders, EDF files, CSV files, SQLite files,
  reports, manifests, metadata, or raw signal outputs.
- Commit only redacted images under a
  dedicated docs asset path after verifying that no real session identifiers,
  device names, host paths, or personal sleep timelines are visible.
- Keep `synthetic_truth.json` and `synthetic_truth_hypnogram.csv` framed as
  scenario fixtures, not scorer labels.

## Canonical Commands

Fast single-session fixture without EDF/report export:

```bash
uv run python scripts/synthetic_full_night.py \
  --scenario rem-onset-night \
  --duration-s 900 \
  --seed 20260609 \
  --drain-interval-s 30 \
  --skip-edf \
  --output-dir /private/tmp/muse-sleep-lab-synthetic-fixtures
```

Report fixture that exercises local analysis and report generation:

```bash
uv run python scripts/synthetic_full_night.py \
  --scenario clean-adult-night \
  --duration-s 900 \
  --seed 20260610 \
  --drain-interval-s 30 \
  --analyze-report \
  --output-dir /private/tmp/muse-sleep-lab-synthetic-report-fixtures
```

Representative no-hardware matrix with night analysis and report checks:

```bash
uv run python scripts/synthetic_scenario_matrix.py \
  --scenario clean-adult-night \
  --scenario rem-onset-night \
  --scenario bad-contact-night \
  --scenario channel-disagreement \
  --scenario soremp-nap-series \
  --scenario transport-chaos \
  --duration-s 900 \
  --drain-interval-s 30 \
  --analyze-report \
  --output-dir /private/tmp/muse-sleep-lab-synthetic-matrix
```

Use longer durations when the goal is to hit late transport/contact/anomaly
windows. The 900 second matrix is a bounded regression sweep, not a full
overnight substitute.

## Manifest

| Scenario | Seed | Duration | Flags | Intended surface | Expected outputs |
| --- | ---: | ---: | --- | --- | --- |
| `clean-adult-night` | `20260610` | `900s` | `--analyze-report` | Report baseline and non-clinical language | EDF, signal quality, `night_analysis.json`, `night_yasa_hypnogram.csv`, `night_report.html` |
| `rem-onset-night` | `20260609` | `900s` | `--skip-edf` or `--analyze-report` | Live/session UI and REM/anomaly report review | Durable segments, final CSVs, truth sidecars |
| `bad-contact-night` | `20260611` | `3000s` when testing late windows | `--analyze-report` | Contact-quality and quality-flag review | Reduced-quality validation summary, report |
| `channel-disagreement` | `20260612` | `900s` | `--analyze-report` | Contact/artifact handling across channels | Night analysis and report; channel artifact fractions in `whole_night_scoring` |
| `soremp-nap-series` | `20260613` | `900s` | `--analyze-report` | Nap/SOREMP workflow review | Truth sidecars plus analysis/report sanity |
| `transport-chaos` | `20260614` | `3000s` when testing late gaps | `--analyze-report` | Transport-gap and reduced-coverage review | Matrix summary with capture/analysis status split |

## Verification

For a fixture generation change, run:

```bash
uv run python -m unittest tests.test_lab_core.RecordingTests
uv run python scripts/synthetic_scenario_matrix.py --scenario clean-adult-night --scenario short-restorative-nap --duration-s 300 --drain-interval-s 30 --analyze-report --output-dir /private/tmp/muse-sleep-lab-fixture-smoke
```

Then inspect `synthetic_matrix_summary.json` and confirm that `limitations`
still says the output is neither hardware acceptance evidence nor clinical
ground truth.
