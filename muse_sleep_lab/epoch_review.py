"""Bounded, read-only evidence for reviewing one epoch of an analyzed night.

The reviewed epoch comes from the night's cached whole-night hypnogram in
``night_analysis.json``. Its EEG trace is read from the part snapshot that
covers the epoch, found through the wall-clock mapping stored in the night
result. Nothing here re-runs a scorer.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from .paths import resolve_path_fields
from .results_summary import NightNeedsReanalysis
from .scorer_schema import RESEARCH_ONLY_DISCLAIMER
from .stages import UNSCORED_LABELS, UNSCORED_STAGE

EPOCH_SECONDS = 30.0
MAX_ANALYSIS_BYTES = 64 * 1024 * 1024
LOW_CONFIDENCE_THRESHOLD = 0.5
WAVEFORM_CHANNELS = ("TP9", "AF7", "AF8", "TP10")
MAX_WAVEFORM_POINTS = 1000


def load_night_epoch_review(night_dir: Path | str, recordings_root: Path | str, epoch_index: int, channel: str) -> dict[str, Any]:
    """Return the stage, confidence, and EEG trace for one epoch of an analyzed night.

    ``epoch_index`` counts the night hypnogram's epochs in wall-clock order.
    Raises ``FileNotFoundError`` when the night has no saved analysis and
    ``NightNeedsReanalysis`` when its whole-night staging is missing or failed.
    """

    root = Path(night_dir)
    if channel not in WAVEFORM_CHANNELS:
        raise ValueError(f"channel must be one of {', '.join(WAVEFORM_CHANNELS)}")
    if epoch_index < 0:
        raise ValueError("epoch must be zero or greater")
    analysis_file = root / "night_analysis.json"
    if analysis_file.is_symlink() or not analysis_file.is_file():
        raise FileNotFoundError(f"No night analysis in {root.name}")
    if analysis_file.stat().st_size > MAX_ANALYSIS_BYTES:
        raise ValueError("The saved night analysis exceeds the local size limit; re-run night analysis.")
    try:
        analysis = json.loads(analysis_file.read_text(encoding="utf-8"))
    except ValueError:
        raise NightNeedsReanalysis(f"The saved night analysis for {root.name} is unreadable; re-run night analysis.") from None
    if not isinstance(analysis, dict) or not isinstance(analysis.get("hypnogram"), list):
        raise FileNotFoundError(f"No night analysis in {root.name}")
    whole_night = analysis.get("whole_night_scoring")
    if not isinstance(whole_night, dict) or whole_night.get("status") != "done":
        status = whole_night.get("status") if isinstance(whole_night, dict) else None
        raise NightNeedsReanalysis(
            f"Whole-night staging is not available for {root.name} (status: {status or 'missing'}); re-run night analysis."
        )
    analysis = resolve_path_fields(analysis, Path(recordings_root).resolve())
    rows = sorted(
        (row for row in analysis["hypnogram"] if isinstance(row, dict)),
        key=lambda row: (_number(row.get("onset_s")), str(row.get("part_session_id") or "")),
    )
    if not rows:
        raise NightNeedsReanalysis(f"The saved night analysis for {root.name} has no staged epochs; re-run night analysis.")
    if epoch_index >= len(rows):
        raise ValueError(f"epoch must be between 0 and {len(rows) - 1}")

    epochs = [_epoch(index, row) for index, row in enumerate(rows)]
    selected = epochs[epoch_index]
    parts = {str(part.get("session_id")): part for part in analysis.get("parts") or [] if isinstance(part, dict)}
    scoring_input = whole_night.get("input") if isinstance(whole_night.get("input"), dict) else {}
    return {
        "schema_version": 2,
        "status": "ok",
        "night_id": str(analysis.get("night_id") or root.name),
        "epoch_index": epoch_index,
        "epoch_count": len(epochs),
        "channel": channel,
        "epoch": selected,
        "flagged_indices": [item["index"] for item in epochs if item["review_needed"]],
        "scorer": {
            "id": whole_night.get("scorer"),
            "version": whole_night.get("scorer_version"),
            "eeg_derivation": scoring_input.get("eeg_derivation"),
            "eog_derivation": scoring_input.get("eog_derivation"),
            "reference": scoring_input.get("reference"),
        },
        "waveform": _read_waveform(parts.get(selected["part_session_id"]), rows[epoch_index], channel, Path(recordings_root)),
        "notes": [RESEARCH_ONLY_DISCLAIMER],
    }


def _epoch(index: int, row: dict[str, Any]) -> dict[str, Any]:
    stage = str(row.get("stage") or UNSCORED_STAGE).upper()
    confidence = row.get("confidence")
    confidence = float(confidence) if isinstance(confidence, (int, float)) and math.isfinite(confidence) else None
    uncertain = bool(row.get("uncertain"))
    low_confidence = confidence is not None and confidence < LOW_CONFIDENCE_THRESHOLD
    return {
        "index": index,
        "onset_s": _number(row.get("onset_s")),
        "duration_s": _number(row.get("duration_s"), EPOCH_SECONDS),
        "part_session_id": str(row.get("part_session_id") or ""),
        "stage": stage,
        "confidence": confidence,
        "uncertain": uncertain,
        "gap_seconds": _number(row.get("gap_seconds")),
        "wall_spans": row.get("wall_spans") if isinstance(row.get("wall_spans"), list) else [],
        "review_needed": stage in UNSCORED_LABELS or uncertain or low_confidence,
    }


def _read_waveform(part: dict[str, Any] | None, row: dict[str, Any], channel: str, recordings_root: Path) -> dict[str, Any]:
    if part is None:
        return {"status": "unavailable", "reason": f"Recording part {row.get('part_session_id')!r} is not in the saved night analysis; re-run night analysis."}
    snapshot_value = part.get("analysis_session_dir")
    if not snapshot_value:
        return {"status": "unavailable", "reason": "This part has no analysis snapshot; re-run night analysis."}
    edf = Path(str(snapshot_value)) / "eeg.edf"
    resolved_root = recordings_root.resolve()
    if edf.is_symlink() or not edf.is_file():
        return {"status": "unavailable", "reason": f"Analysis snapshot EEG file is missing: {edf.name}. Re-run night analysis."}
    if not edf.resolve().is_relative_to(resolved_root):
        return {"status": "unavailable", "reason": "Analysis snapshot is outside the recordings folder and was not read."}
    source_value = part.get("source_session_dir")
    source_dir = Path(str(source_value)) if source_value else None
    if source_dir is None or source_dir.is_symlink() or not source_dir.resolve().is_relative_to(resolved_root):
        return {"status": "unavailable", "reason": "The part's recording folder is missing or outside the recordings folder; re-run night analysis."}
    spans = row.get("wall_spans")
    first = spans[0] if isinstance(spans, list) and spans and isinstance(spans[0], dict) else None
    if first is None:
        return {"status": "unavailable", "reason": "The epoch has no wall-clock span to locate its EEG."}
    from .night_analysis import part_capture_intervals

    start = _snapshot_offset_s(part_capture_intervals(part), _number(first.get("onset_s")))
    if start is None:
        return {"status": "unavailable", "reason": "The epoch's wall-clock time is not inside the part's captured intervals; re-run night analysis."}
    import mne

    raw = mne.io.read_raw_edf(edf, preload=False, verbose=False)
    try:
        if channel not in raw.ch_names:
            return {"status": "unavailable", "reason": f"Channel {channel!r} not found; available: {', '.join(raw.ch_names)}"}
        sfreq = float(raw.info["sfreq"])
        stop = start + EPOCH_SECONDS
        if stop > raw.n_times / sfreq + 1e-6:
            return {"status": "unavailable", "reason": "The epoch extends past the end of the part's EEG file."}
        data, times = raw.get_data(picks=[channel], start=int(round(start * sfreq)), stop=int(round(stop * sfreq)), return_times=True)
        stride = max(1, math.ceil(data.shape[1] / MAX_WAVEFORM_POINTS))
        values = data[0, ::stride] * 1e6
        if not all(math.isfinite(float(value)) for value in values):
            return {"status": "unavailable", "reason": "EEG waveform contains non-finite values."}
        return {
            "status": "ok",
            "channel": channel,
            "part_session_id": str(part.get("session_id")),
            "sfreq": sfreq,
            "units": "µV",
            "onset": start,
            "duration": EPOCH_SECONDS,
            "samples": values.tolist(),
            "times": (times[::stride] - times[0]).tolist(),
            "decimation": stride,
            # Scoring saw the EEG on both sides of a capture gap joined end to
            # end; the trace shows exactly that input, not continuous wall time.
            "spans_capture_gap": isinstance(spans, list) and len(spans) > 1,
        }
    finally:
        raw.close()


def _snapshot_offset_s(intervals: list[dict[str, Any]], wall_onset_s: float) -> float | None:
    """Seconds into the part's EDF (capture gaps removed) for a wall-clock time."""

    compressed = 0.0
    for interval in intervals:
        wall_start = _number(interval.get("wall_start_s"))
        duration = _number(interval.get("duration_s"))
        if wall_start - 1e-3 <= wall_onset_s < wall_start + duration:
            return compressed + max(0.0, wall_onset_s - wall_start)
        compressed += duration
    return None


def _number(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default
