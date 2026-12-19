# Synthetic Showcase

This page is a reproducible, no-hardware example of the project. Every
artifact described here is generated from the deterministic `clean-adult-night`
scenario; it is not a real sleep recording, hardware acceptance result, or
clinical ground-truth dataset.

## Run it

From a clean checkout:

```bash
uv sync --locked
uv run python scripts/public_smoke.py \
  --duration-s 90 \
  --seed 20260711 \
  --output-dir /private/tmp/muse-sleep-lab-public-showcase
```

The command exercises synthetic capture, durable segment assembly, EDF export,
signal-quality analysis, whole-night YASA analysis and report generation, and
the research-only truth boundary. It writes only to the ignored scratch directory.

## Example result shape

The exact temporary path is machine-specific and intentionally omitted. A
successful run has this shape:

```json
{
  "status": "done",
  "capture": {
    "status": "finished",
    "validation": {
      "duration_s": 90.0,
      "sample_count": 23040
    }
  },
  "analysis": {
    "status": "done",
    "analysis_status": "done",
    "whole_night_status": "done",
    "research_only_checks": {
      "synthetic_truth_present": true,
      "truth_not_used_as_scorer": true,
      "report_has_nonclinical_disclaimer": true
    }
  }
}
```

The generated night report lists the recording parts, the estimated YASA stage
distribution, the analysis-method timeline, and explicit research/non-clinical
notices.
The synthetic truth sidecar remains a fixture input for regression checks; it
is never presented as a scorer or clinical label.

## Other synthetic demo paths

- `scripts/synthetic_full_night.py --list-scenarios` lists the deterministic
  baseline, nap, quality, channel-disagreement, REM, and transport profiles.
- `scripts/synthetic_scenario_matrix.py --analyze-report` exercises multiple
  profiles and keeps capture status separate from night analysis/report status.
- The Lab Center's **Start Synthetic** action exercises the local UI path.

The screenshots under `docs/assets/` were captured from a run of the synthetic
smoke test above. They contain synthetic data only, no device names, no local
paths and no personal timelines. Add new screenshots only after the same check.
