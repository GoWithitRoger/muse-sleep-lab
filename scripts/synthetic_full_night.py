#!/usr/bin/env python3
"""Generate high-fidelity synthetic Muse sleep sessions through durable segments."""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from muse_sleep_lab.capture_materialization import (  # noqa: E402
    assemble_brainflow_csv,
    indexed_complete_segment_paths,
    read_brainflow_csv,
)
from muse_sleep_lab.recording import (  # noqa: E402
    RecorderConfig,
    _drain_and_write_segments,
    _write_metadata,
    _write_recording_artifacts,
    board_id_for,
    eeg_capture_summary_from_counts,
    eeg_coverage_error,
)
from muse_sleep_lab.night_analysis import run_night_analysis  # noqa: E402
from muse_sleep_lab.storage import Artifact, LabStore  # noqa: E402
from muse_sleep_lab.synthetic import (  # noqa: E402
    ScenarioMuseBoard,
    available_profiles,
    build_truth,
    get_profile,
    synthetic_muse_channel_map,
)
from muse_sleep_lab.synthetic.validation import summarize_generated_eeg  # noqa: E402
from muse_sleep_lab.timeutils import utc_now_iso  # noqa: E402


@dataclass(frozen=True)
class SyntheticFullNightResult:
    session_dir: Path
    status: str
    error: str | None
    files: dict[str, str]
    capture_summary: dict[str, Any]
    validation: dict[str, Any]


def run_synthetic_full_night(
    *,
    output_dir: Path,
    session_id: str,
    scenario: str,
    duration_s: float | None = None,
    seed: int = 1729,
    drain_interval_s: float = 30.0,
    epoch_s: float = 30.0,
    export_edf: bool = True,
) -> SyntheticFullNightResult:
    profile = get_profile(scenario, duration_s=duration_s)
    truth = build_truth(profile, seed=seed, epoch_s=epoch_s)
    store = LabStore(output_dir)
    session_dir = output_dir / session_id
    board_id = board_id_for("synthetic")
    started_at = utc_now_iso()
    config = RecorderConfig(
        session_id=session_id,
        label=f"synthetic-{scenario}",
        board="synthetic",
        minutes=truth.duration_s / 60.0,
        output_dir=output_dir,
        preset="p61",
        checkpoint_interval_s=drain_interval_s,
    )
    store.create_session(
        session_id=session_id,
        label=config.label,
        board="synthetic-muse-scenario",
        board_id=board_id,
        preset="p61",
        output_dir=session_dir,
        requested_duration_s=truth.duration_s,
        started_at=started_at,
        status="recording",
    )
    store.write_latest_session(session_dir)
    store.upsert_job(
        job_id=f"{session_id}:record",
        session_id=session_id,
        kind="recording",
        lane="acquisition",
        title="Synthetic full-night scenario",
        status="running",
        progress=0.0,
        message=f"Generating {scenario}",
    )
    sidecar_files = truth.write_sidecars(session_dir)
    for kind, filename in sidecar_files.items():
        store.add_artifact(session_id, Artifact(kind, str(session_dir / filename)))

    metadata: dict[str, Any] = {
        "schema_version": 1,
        "session_id": session_id,
        "started_at_iso": started_at,
        "requested_duration_s": truth.duration_s,
        "board": "synthetic-muse-scenario",
        "board_id": board_id,
        "preset": "p61",
        "channel_map": synthetic_muse_channel_map(),
        "files": dict(sidecar_files),
        "errors": [],
        "synthetic": {
            "scenario": scenario,
            "seed": seed,
            "epoch_s": epoch_s,
            "truth_json": sidecar_files["synthetic_truth_json"],
            "truth_hypnogram_csv": sidecar_files["synthetic_truth_hypnogram_csv"],
        },
    }
    _write_metadata(session_dir, metadata)
    store.add_artifact(session_id, Artifact("metadata", str(session_dir / "metadata.json")))

    board = ScenarioMuseBoard(truth, chunk_s=drain_interval_s)
    default_index = 0
    auxiliary_index = 0
    ancillary_index = 0
    durable_default_samples = 0
    iterations = int(math.ceil(truth.duration_s / drain_interval_s))
    elapsed = 0.0
    for index in range(iterations):
        chunk_s = min(drain_interval_s, truth.duration_s - (index * drain_interval_s))
        if chunk_s <= 0:
            break
        board.chunk_s = chunk_s
        elapsed = min(truth.duration_s, (index * drain_interval_s) + chunk_s)
        drained = _drain_and_write_segments(
            board=board,
            board_id=board_id,
            session_dir=session_dir,
            session_id=session_id,
            duration_s=int(math.ceil(truth.duration_s)),
            elapsed=elapsed,
            store=store,
            metadata=metadata,
            default_index=default_index,
            auxiliary_index=auxiliary_index,
            ancillary_index=ancillary_index,
        )
        default_index = int(drained["default_index"])
        auxiliary_index = int(drained["auxiliary_index"])
        ancillary_index = int(drained["ancillary_index"])
        durable_default_samples += int(drained["default_sample_count"])
        store.upsert_job(
            job_id=f"{session_id}:record",
            session_id=session_id,
            kind="recording",
            lane="acquisition",
            title="Synthetic full-night scenario",
            status="running",
            progress=min(0.95, elapsed / truth.duration_s),
            message=f"Generated {int(elapsed)}s of {scenario}",
            result={
                "scenario": scenario,
                "default_segments": default_index,
                "auxiliary_segments": auxiliary_index,
                "ancillary_segments": ancillary_index,
            },
        )

    indexed_paths = indexed_complete_segment_paths(
        session_dir,
        expected_session_id=session_id,
        expected_board_id=board_id,
    )
    default_paths = indexed_paths["default"]
    auxiliary_paths = indexed_paths["auxiliary"]
    ancillary_paths = indexed_paths["ancillary"]
    files = dict(sidecar_files)
    segment_summaries: dict[str, dict[str, int]] = {}
    eeg_data = np.empty((0, 0))
    imu_data = np.empty((0, 0))
    ancillary_data = np.empty((0, 0))
    final_csv_error: str | None = None
    if default_paths:
        eeg_csv = session_dir / "brainflow_eeg.csv.gz"
        summary = assemble_brainflow_csv(
            default_paths,
            eeg_csv,
            metadata,
            "synthetic_default_segments",
        )
        segment_summaries["default"] = summary
        if summary["sample_count"] > 0 and eeg_csv.exists():
            files["brainflow_eeg_csv"] = "brainflow_eeg.csv.gz"
            eeg_data = read_brainflow_csv(eeg_csv, metadata, "synthetic_default_final")
        else:
            final_csv_error = "Synthetic final EEG CSV assembly produced no root brainflow_eeg.csv.gz."
            metadata["errors"].append({"at": utc_now_iso(), "stage": "synthetic_final_csv", "error": final_csv_error})
    if auxiliary_paths:
        imu_csv = session_dir / "brainflow_imu.csv.gz"
        summary = assemble_brainflow_csv(
            auxiliary_paths,
            imu_csv,
            metadata,
            "synthetic_auxiliary_segments",
        )
        segment_summaries["auxiliary"] = summary
        if summary["sample_count"] > 0 and imu_csv.exists():
            files["brainflow_imu_csv"] = "brainflow_imu.csv.gz"
            imu_data = read_brainflow_csv(imu_csv, metadata, "synthetic_auxiliary_final")
    if ancillary_paths:
        ancillary_csv = session_dir / "brainflow_ancillary.csv.gz"
        summary = assemble_brainflow_csv(
            ancillary_paths,
            ancillary_csv,
            metadata,
            "synthetic_ancillary_segments",
        )
        segment_summaries["ancillary"] = summary
        if summary["sample_count"] > 0 and ancillary_csv.exists():
            files["brainflow_ancillary_csv"] = "brainflow_ancillary.csv.gz"
            ancillary_data = read_brainflow_csv(ancillary_csv, metadata, "synthetic_ancillary_final")

    metadata["actual_duration_s"] = round(elapsed, 3)
    metadata["data_summary"] = {
        "default": segment_summaries.get("default", {"row_count": 0, "sample_count": 0}),
        "auxiliary": segment_summaries.get("auxiliary", {"row_count": 0, "sample_count": 0}),
        "ancillary": segment_summaries.get("ancillary", {"row_count": 0, "sample_count": 0}),
        "checkpoint_segments": len(default_paths),
        "auxiliary_segments": len(auxiliary_paths),
        "ancillary_segments": len(ancillary_paths),
    }
    metadata["capture_summary"] = eeg_capture_summary_from_counts(durable_default_samples, board_id, metadata)
    validation = summarize_generated_eeg(eeg_data, truth)
    synthetic_metadata = cast(dict[str, Any], metadata["synthetic"])
    synthetic_metadata["validation"] = validation
    error = final_csv_error or eeg_coverage_error(metadata["capture_summary"])
    if error:
        metadata["errors"].append({"at": utc_now_iso(), "stage": "finalize", "error": error})

    if export_edf and error is None:
        files = _write_recording_artifacts(
            config,
            store,
            session_dir,
            metadata,
            board_id,
            eeg_data,
            imu_data,
            ancillary_data,
            files=files,
            write_csv=False,
        )
    metadata["files"] = files
    generation_completed_at = utc_now_iso()
    # Synthetic data is generated faster than real time. Keep the session's
    # wall-clock interval on the modeled timeline so catalog coverage compares
    # like with like; retain the machine completion time for provenance.
    started_dt = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    modeled_stopped_at = (started_dt + timedelta(seconds=float(elapsed))).isoformat().replace("+00:00", "Z")
    synthetic_metadata["generation_completed_at_iso"] = generation_completed_at
    metadata["stopped_at_iso"] = modeled_stopped_at
    status = "failed" if error else "finished"
    _write_metadata(session_dir, metadata)
    store.update_session(
        session_id,
        status=status,
        actual_duration_s=metadata["actual_duration_s"],
        stopped_at=metadata["stopped_at_iso"],
        stopped_early=0,
        error=error,
    )
    store.upsert_job(
        job_id=f"{session_id}:record",
        session_id=session_id,
        kind="recording",
        lane="acquisition",
        title="Synthetic full-night scenario",
        status="failed" if error else "done",
        progress=1.0,
        message="Synthetic scenario failed" if error else "Synthetic scenario generated",
        result={"files": files, "capture_summary": metadata["capture_summary"], "validation": validation},
        error=error,
    )
    return SyntheticFullNightResult(
        session_dir=session_dir,
        status=status,
        error=error,
        files=files,
        capture_summary=metadata["capture_summary"],
        validation=validation,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate synthetic Muse sleep sessions with truth sidecars.")
    parser.add_argument("--scenario", default="clean-adult-night", choices=available_profiles(), help="Synthetic scenario profile.")
    parser.add_argument("--list-scenarios", action="store_true", help="Print available scenarios and exit.")
    parser.add_argument("--output-dir", default="/private/tmp/muse-sleep-lab-synthetic", help="Output directory.")
    parser.add_argument("--session-id", default=None, help="Optional fixed session id.")
    parser.add_argument("--duration-s", type=float, default=None, help="Override scenario duration for quick tests.")
    parser.add_argument("--seed", type=int, default=1729, help="Deterministic signal seed.")
    parser.add_argument("--drain-interval-s", type=float, default=30.0, help="Durable segment interval.")
    parser.add_argument("--epoch-s", type=float, default=30.0, help="Truth hypnogram epoch length.")
    parser.add_argument("--skip-edf", action="store_true", help="Skip EDF and signal-quality export for fast generation.")
    parser.add_argument("--analyze-report", action="store_true", help="Run night analysis sanity checks after generation.")
    parser.add_argument("--eeg", default="AF8", help="Primary EEG channel for --analyze-report.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.list_scenarios:
        print(json.dumps({"scenarios": available_profiles()}, indent=2, sort_keys=True))
        return 0
    session_id = args.session_id or f"synthetic-{args.scenario}-{args.seed}"
    result = run_synthetic_full_night(
        output_dir=Path(args.output_dir),
        session_id=session_id,
        scenario=args.scenario,
        duration_s=args.duration_s,
        seed=args.seed,
        drain_interval_s=args.drain_interval_s,
        epoch_s=args.epoch_s,
        export_edf=args.analyze_report or not args.skip_edf,
    )
    analysis = None
    if args.analyze_report and result.status == "finished":
        analysis = run_synthetic_analysis_report_summary(
            result.session_dir,
            eeg_name=args.eeg,
        )
    print(
        json.dumps(
            {
                "status": result.status,
                "error": result.error,
                "session_dir": str(result.session_dir),
                "files": result.files,
                "capture_summary": result.capture_summary,
                "validation": result.validation,
                "analysis": analysis,
            },
            indent=2,
            sort_keys=True,
        )
    )
    if result.status != "finished":
        return 1
    if analysis is not None and analysis["status"] != "done":
        return 1
    return 0


def run_synthetic_analysis_report_summary(session_dir: Path, *, eeg_name: str) -> dict[str, Any]:
    """Run whole-night analysis on one generated session and check its research-only contract."""

    analysis = run_night_analysis(LabStore(session_dir.parent), session_dir.name, eeg=eeg_name)
    checks = _synthetic_research_only_checks(session_dir, analysis)
    return {
        "status": "done" if analysis.get("status") == "done" and all(checks.values()) else "failed",
        "analysis_status": analysis.get("status"),
        "whole_night_status": _as_dict(analysis.get("whole_night_scoring")).get("status"),
        "errors": analysis.get("errors") or ([analysis["error"]] if analysis.get("error") else []),
        "outputs": analysis.get("outputs", {}),
        "research_only_checks": checks,
    }


def _synthetic_research_only_checks(session_dir: Path, analysis: dict[str, Any]) -> dict[str, bool]:
    outputs = _as_dict(analysis.get("outputs"))
    truth_files = {"synthetic_truth.json", "synthetic_truth_hypnogram.csv"}
    whole_night = _as_dict(analysis.get("whole_night_scoring"))
    scorer_outputs = {Path(str(value)).name for value in _as_dict(whole_night.get("outputs")).values()}
    report_html = _read_text(Path(str(outputs.get("night_report_html") or session_dir / "night_report.html"))).lower()
    return {
        "synthetic_truth_present": all((session_dir / name).exists() for name in truth_files),
        "truth_not_used_as_scorer": scorer_outputs.isdisjoint(truth_files),
        "report_has_nonclinical_disclaimer": "not a clinical diagnosis" in report_html,
    }


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _as_dict(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


if __name__ == "__main__":
    raise SystemExit(main())
