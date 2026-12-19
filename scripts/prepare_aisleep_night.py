"""Prepare complete, timestamp-checked EEG epochs for an isolated AISleep run."""
from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

import mne
import numpy as np
from scipy.signal import resample_poly

from muse_sleep_lab.capture_materialization import read_brainflow_file
from muse_sleep_lab.paths import find_recordings_root, resolve_path_fields
from muse_sleep_lab.scoring import artifact_epochs


def prepare(analysis_file: Path, output: Path, channel: str) -> dict:
    result = json.loads(analysis_file.read_text())
    root = find_recordings_root(analysis_file)
    if root is not None:
        result = resolve_path_fields(result, root.resolve())
    output.mkdir(parents=True, exist_ok=False)
    epochs, mapping, omitted = [], [], []
    night_start = datetime.fromisoformat(result["night_started_at"]).timestamp()
    for part in result["parts"]:
        if part.get("analysis_exclusion_reason") or not part.get("analysis_session_dir"):
            continue
        snapshot = Path(part["analysis_session_dir"])
        metadata = json.loads((snapshot / "metadata.json").read_text())
        stream = metadata["channel_map"]["default"]
        rate = int(stream["sampling_rate_hz"])
        data = read_brainflow_file(snapshot / "brainflow_eeg.csv.gz")
        samples = data[stream["eeg_channels"][["TP9", "AF7", "AF8", "TP10"].index(channel)]]
        timestamps = data[stream["timestamp_channel"][0]]
        for epoch in range(len(samples) // (rate * 30)):
            left, right = epoch * rate * 30, (epoch + 1) * rate * 30
            values, times = samples[left:right], timestamps[left:right]
            delta = np.diff(times)
            reason = None
            if not np.isfinite(values).all() or not np.isfinite(times).all():
                reason = "nonfinite signal or timestamps"
            elif np.any(delta <= 0) or np.any(delta > 1 / rate + .05):
                reason = "timestamp discontinuity"
            elif abs(float(times[-1] - times[0] + 1 / rate) - 30) > .05:
                reason = "epoch wall duration differs from sample duration"
            elif artifact_epochs(np.asarray(values, dtype=float), rate)[0]:
                reason = "waveform quality gate: saturated, flat, or grossly disturbed epoch"
            if reason:
                omitted.append({"part_session_id": part["session_id"], "source_epoch": epoch, "reason": reason})
                continue
            converted = resample_poly(values * 1e-6, 100, rate)
            if converted.size != 3000:
                raise ValueError("Expected 3000 samples per 30-second epoch")
            record = {"epoch": len(epochs), "onset": len(epochs) * 30, "duration": 30,
                      "part_session_id": part["session_id"], "source_epoch": epoch,
                      "wall_onset_s": float(times[0] - night_start), "channel": channel}
            record["discontinuity_before"] = bool(mapping and abs(record["wall_onset_s"] - mapping[-1]["wall_onset_s"] - 30) > .05)
            epochs.append(converted)
            mapping.append(record)
    if len(epochs) < 60:
        raise ValueError("Fewer than 30 minutes of eligible EEG remain")
    raw = mne.io.RawArray(np.concatenate(epochs)[None, :], mne.create_info([channel], 100, "eeg"), verbose=False)
    raw.export(str(output / "eeg.edf"), fmt="edf", overwrite=False, verbose=False)
    manifest = {"night_id": result["night_id"], "night_started_at": result["night_started_at"],
                "channel": channel, "sample_rate_hz": 100, "epoch_s": 30, "epoch_count": len(epochs),
                "duration_s": len(epochs) * 30, "source_analysis": str(analysis_file.resolve()),
                "epochs": mapping, "omitted_epochs": omitted,
                "notes": ["Only complete source EEG epochs are included; no missing samples are invented.",
                          "Epochs are compacted for the experimental cluster model. Map predictions back using this manifest.",
                          "AISleep temporal smoothing across discontinuities remains an experimental limitation."]}
    (output / "epoch_map.json").write_text(json.dumps(manifest, indent=2))
    (output / "metadata.json").write_text(json.dumps({"actual_duration_s": len(epochs) * 30, "capture_summary": {"sample_count": len(epochs) * 3000, "sampling_rate_hz": 100}, "analysis_scope": "isolated_aisleep_experiment"}, indent=2))
    return {"epochs": len(epochs), "minutes": len(epochs) / 2, "omitted_epochs": len(omitted), "output": str(output)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("analysis_file", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--channel", choices=["AF7", "AF8", "TP9", "TP10"], required=True)
    args = parser.parse_args()
    print(json.dumps(prepare(args.analysis_file, args.output, args.channel)))
