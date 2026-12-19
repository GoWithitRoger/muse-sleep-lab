#!/usr/bin/env python3
"""Run a no-hardware matrix of synthetic Muse scenario generations."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from muse_sleep_lab.synthetic import available_profiles  # noqa: E402
from scripts.synthetic_full_night import run_synthetic_analysis_report_summary, run_synthetic_full_night  # noqa: E402


SYNTHETIC_MATRIX_LIMITATION = (
    "Synthetic scenario matrices exercise pipeline, scorer, report, and UI data contracts only. "
    "They are not hardware acceptance evidence and do not establish clinical ground truth."
)


def run_synthetic_scenario_matrix(
    *,
    output_dir: Path,
    scenarios: list[str] | None = None,
    duration_s: float = 900.0,
    seed: int = 1729,
    seed_step: int = 101,
    drain_interval_s: float = 30.0,
    epoch_s: float = 30.0,
    export_edf: bool = False,
    analyze_report: bool = False,
    eeg: str = "AF8",
    session_prefix: str = "synthetic-matrix",
    summary_file: Path | None = None,
) -> dict[str, Any]:
    scenario_names = scenarios or available_profiles()
    if not scenario_names:
        raise ValueError("At least one synthetic scenario is required.")
    if duration_s <= 0:
        raise ValueError("Matrix duration must be positive.")
    if drain_interval_s <= 0:
        raise ValueError("Matrix drain interval must be positive.")
    if epoch_s <= 0:
        raise ValueError("Matrix epoch length must be positive.")

    output_dir.mkdir(parents=True, exist_ok=True)
    runs: list[dict[str, Any]] = []
    for index, scenario in enumerate(scenario_names):
        run_seed = seed + (index * seed_step)
        session_id = f"{session_prefix}-{index + 1:02d}-{scenario}-{run_seed}"
        try:
            result = run_synthetic_full_night(
                output_dir=output_dir,
                session_id=session_id,
                scenario=scenario,
                duration_s=duration_s,
                seed=run_seed,
                drain_interval_s=drain_interval_s,
                epoch_s=epoch_s,
                export_edf=export_edf or analyze_report,
            )
        except Exception as exc:
            runs.append(
                {
                    "scenario": scenario,
                    "seed": run_seed,
                    "session_id": session_id,
                    "session_dir": str(output_dir / session_id),
                    "status": "failed",
                    "error": str(exc),
                    "overall_status": "failed",
                    "analysis_status": None,
                    "analysis_error": None,
                    "analysis": None,
                    "files": {},
                    "capture_summary": {},
                    "validation": {},
                }
            )
            continue

        analysis = None
        analysis_status = None
        analysis_error = None
        overall_status = result.status
        if analyze_report and result.status == "finished":
            try:
                analysis = run_synthetic_analysis_report_summary(
                    result.session_dir,
                    eeg_name=eeg,
                )
                analysis_status = str(analysis.get("status") or "unknown")
                if analysis["status"] != "done":
                    overall_status = "failed"
                    analysis_error = "Synthetic scorer/report sanity checks failed."
            except Exception as exc:
                overall_status = "failed"
                analysis_status = "failed"
                analysis_error = str(exc)
        runs.append(
            {
                "scenario": scenario,
                "seed": run_seed,
                "session_id": session_id,
                "session_dir": str(result.session_dir),
                "status": result.status,
                "error": result.error,
                "overall_status": overall_status,
                "analysis_status": analysis_status,
                "analysis_error": analysis_error,
                "analysis": analysis,
                "files": result.files,
                "capture_summary": result.capture_summary,
                "validation": result.validation,
            }
        )

    finished_count = sum(1 for run in runs if run["overall_status"] == "finished")
    failed_count = len(runs) - finished_count
    recording_finished_count = sum(1 for run in runs if run["status"] == "finished")
    recording_failed_count = len(runs) - recording_finished_count
    analysis_done_count = sum(1 for run in runs if run.get("analysis_status") == "done")
    analysis_failed_count = sum(1 for run in runs if run.get("analysis_status") not in {None, "done"})
    summary = {
        "status": "finished" if failed_count == 0 else "failed",
        "limitations": SYNTHETIC_MATRIX_LIMITATION,
        "output_dir": str(output_dir),
        "duration_s": duration_s,
        "drain_interval_s": drain_interval_s,
        "epoch_s": epoch_s,
        "export_edf": export_edf,
        "analyze_report": analyze_report,
        "eeg": eeg if analyze_report else None,
        "scenario_count": len(runs),
        "finished_count": finished_count,
        "failed_count": failed_count,
        "recording_finished_count": recording_finished_count,
        "recording_failed_count": recording_failed_count,
        "analysis_done_count": analysis_done_count,
        "analysis_failed_count": analysis_failed_count,
        "scenarios": runs,
    }
    target = summary_file or output_dir / "synthetic_matrix_summary.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    summary["summary_file"] = str(target)
    target.write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
    return summary


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run a no-hardware synthetic Muse scenario matrix.")
    parser.add_argument(
        "--scenario",
        action="append",
        choices=available_profiles(),
        help="Synthetic scenario profile. Repeat to run a subset. Defaults to all profiles.",
    )
    parser.add_argument("--list-scenarios", action="store_true", help="Print available scenarios and exit.")
    parser.add_argument("--output-dir", default="/private/tmp/muse-sleep-lab-synthetic-matrix", help="Output directory.")
    parser.add_argument("--summary-file", default=None, help="Optional summary JSON path.")
    parser.add_argument("--session-prefix", default="synthetic-matrix", help="Prefix for generated session ids.")
    parser.add_argument("--duration-s", type=float, default=900.0, help="Per-scenario duration override.")
    parser.add_argument("--seed", type=int, default=1729, help="Base deterministic signal seed.")
    parser.add_argument("--seed-step", type=int, default=101, help="Seed increment between scenarios.")
    parser.add_argument("--drain-interval-s", type=float, default=30.0, help="Durable segment interval.")
    parser.add_argument("--epoch-s", type=float, default=30.0, help="Truth hypnogram epoch length.")
    parser.add_argument("--export-edf", action="store_true", help="Export EDF and signal-quality artifacts.")
    parser.add_argument("--analyze-report", action="store_true", help="Run night analysis sanity checks for each generated scenario.")
    parser.add_argument("--eeg", default="AF8", help="Primary EEG channel for --analyze-report.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.list_scenarios:
        print(json.dumps({"scenarios": available_profiles()}, indent=2, sort_keys=True))
        return 0
    summary = run_synthetic_scenario_matrix(
        output_dir=Path(args.output_dir),
        scenarios=args.scenario,
        duration_s=args.duration_s,
        seed=args.seed,
        seed_step=args.seed_step,
        drain_interval_s=args.drain_interval_s,
        epoch_s=args.epoch_s,
        export_edf=args.export_edf,
        analyze_report=args.analyze_report,
        eeg=args.eeg,
        session_prefix=args.session_prefix,
        summary_file=None if args.summary_file is None else Path(args.summary_file),
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if summary["status"] == "finished" else 1


if __name__ == "__main__":
    raise SystemExit(main())
