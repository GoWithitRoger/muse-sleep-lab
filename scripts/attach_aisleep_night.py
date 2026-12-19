"""Preserve an isolated AISleep result and map its epochs into a night report."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import shutil
from pathlib import Path

from muse_sleep_lab.night_report import render_night_report
from muse_sleep_lab.paths import catalog_json, find_recordings_root, resolve_path_fields
from muse_sleep_lab.stages import SCORED_STAGES
from muse_sleep_lab.storage import Artifact, LabStore


def attach(night_dir: Path, experiment_file: Path) -> dict:
    root = find_recordings_root(night_dir)
    night = json.loads((night_dir / "night_analysis.json").read_text())
    experiment = json.loads(experiment_file.read_text())
    if root is not None:
        night = resolve_path_fields(night, root.resolve())
        experiment = resolve_path_fields(experiment, root.resolve())
    source = Path(experiment["provenance"]["input_snapshot_dir"])
    mapping = json.loads((source / "epoch_map.json").read_text())
    if mapping["night_id"] != night["night_id"]:
        raise ValueError("AISleep input belongs to another night")
    digest = hashlib.sha256((source / "eeg.edf").read_bytes()).hexdigest()
    if digest != experiment["provenance"]["source_edf_sha256"]:
        raise ValueError("AISleep input changed since scoring")
    channel = mapping["channel"]
    result = next(row for row in experiment["channel_results"] if row["channel"] == channel)
    with Path(result["output_csv"]).open() as handle:
        predictions = list(csv.DictReader(handle))
    if len(predictions) != len(mapping["epochs"]):
        raise ValueError("AISleep labels do not align with the prepared input")
    boundaries = {i for i, row in enumerate(mapping["epochs"]) if row["discontinuity_before"]}
    hypnogram, stages = [], {}
    for index, (prediction, epoch) in enumerate(zip(predictions, mapping["epochs"])):
        if int(prediction["epoch"]) != index or int(epoch["epoch"]) != index or float(prediction["onset"]) != index * 30:
            raise ValueError("AISleep epoch order is invalid")
        stage = prediction["stage"].upper()
        if stage not in SCORED_STAGES:
            raise ValueError("AISleep returned an unsupported stage")
        stages[stage] = stages.get(stage, 0) + .5
        hypnogram.append({"stage": stage, "confidence": None, "onset_s": epoch["wall_onset_s"],
                          "duration_s": 30, "covered_duration_s": 30,
                          "part_session_id": epoch["part_session_id"], "source_epoch": epoch["source_epoch"],
                          "uncertain": any(abs(index - boundary) <= 2 for boundary in boundaries),
                          "wall_spans": [{"onset_s": epoch["wall_onset_s"], "duration_s": 30}]})
    destination = night_dir / "aisleep_experiment_af8"
    destination.mkdir(exist_ok=True)
    csv_copy = destination / Path(result["output_csv"]).name
    shutil.copy2(result["output_csv"], csv_copy)
    shutil.copy2(experiment_file, destination / "analysis_aisleep_experiment.json")
    notes = [*experiment.get("limitations", []),
             "Numerical audit: " + result.get("numerical_status", "unavailable") + "; flags: " + ", ".join(result.get("numerical_diagnostics", {}).get("flags", [])),
             f"Prepared input excluded {len(mapping['omitted_epochs'])} epochs using timestamp and waveform-quality checks.",
             f"Input contains {len(boundaries)} discontinuities. Predictions near these boundaries require review; missing intervals have no assigned stage.",
             "No PSG ground truth is available, and a more plausible distribution does not establish accuracy."]
    attached = {"status": experiment["status"], "numerical_status": result.get("numerical_status", "unavailable"), "channel": channel, "stage_minutes": stages,
                "scored_duration_s": len(predictions) * 30, "hypnogram": hypnogram,
                "part_session_ids": night["part_session_ids"], "notes": notes,
                "diagnostics": result.get("numerical_diagnostics", {}), "warnings": result.get("numerical_diagnostics", {}).get("warnings", []),
                "provenance": experiment["provenance"], "output_csv": str(csv_copy)}
    (night_dir / "night_aisleep.json").write_text(json.dumps(catalog_json(attached, night_dir / "night_aisleep.json"), indent=2))
    night["aisleep_experiment"] = attached
    (night_dir / "night_analysis.json").write_text(json.dumps(catalog_json(night, night_dir / "night_analysis.json"), indent=2))
    (night_dir / "night_report.html").write_text(render_night_report(night))
    store = LabStore(night_dir.parent)
    store.add_artifact(night["night_id"], Artifact("night_aisleep_json", str(night_dir / "night_aisleep.json")))
    store.upsert_job(job_id=night["night_id"] + ":aisleep-experiment", session_id=night["night_id"], kind="analysis", lane="analysis",
                     title="AISleep experiment", status="done", progress=1,
                     message="AISleep experiment complete; numerical validity suspect" if attached["numerical_status"] == "numerically_suspect" else "AISleep experimental results available; accuracy unverified", result={"night_id": night["night_id"], "experiment": attached})
    return {"status": attached["status"], "stage_minutes": stages, "epochs": len(predictions)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("night_dir", type=Path)
    parser.add_argument("experiment_file", type=Path)
    args = parser.parse_args()
    print(json.dumps(attach(args.night_dir, args.experiment_file)))
