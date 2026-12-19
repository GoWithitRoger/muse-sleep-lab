"""Compact, versioned summary of one analyzed night for read-only result viewers.

The summary is built only from a night's ``night_analysis.json`` (plus the root
part's metadata and synthetic-truth sidecar for provenance). It never re-runs a
scorer and never includes filesystem paths, so it can leave the Mac as an
exported snapshot without exposing the local layout.

The hypnogram is a fixed 30-second grid on wall-clock time from the start of
the night. Each slot holds a stage, ``?`` for recorded time that was not staged
(artifact or unscored), or ``-`` for time with no capture, so viewers draw gaps
as gaps instead of compressing them away.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from .night_report import N3_CAVEAT
from .scorer_schema import RESEARCH_ONLY_DISCLAIMER
from .stages import SLEEP_STAGES, SUMMARY_STAGE_KEYS, normalize_stage
from .timeutils import utc_now_iso

SCHEMA_VERSION = 2
SUMMARY_TYPE = "sleep_results_summary"
SNAPSHOT_TYPE = "sleep_results_snapshot"
EPOCH_S = 30
LOW_CONFIDENCE_THRESHOLD = 0.5
# 24 hours of 30-second slots bounds snapshot size.
MAX_SLOTS = 2880
UNSCORED = "?"
NOT_RECORDED = "-"


class NightNeedsReanalysis(ValueError):
    """The saved night analysis has no whole-night staging to summarize."""


def canonical_stage(label: object) -> str:
    """Map scorer labels to W/N1/N2/N3/REM; anything else is unscored recorded time."""

    stage = normalize_stage(label)
    if stage is None:
        return UNSCORED
    return "W" if stage == "WAKE" else stage


def build_night_results_summary(night_dir: Path | str) -> dict[str, Any]:
    """Summarize the night analysis stored in ``night_dir``.

    Raises ``FileNotFoundError`` when the night has not been analyzed and
    ``NightNeedsReanalysis`` when its whole-night staging is missing or failed.
    """

    root = Path(night_dir)
    analysis = _read_json(root / "night_analysis.json")
    if not isinstance(analysis.get("hypnogram"), list):
        raise FileNotFoundError(f"No night analysis in {root.name}")
    summary = _dict(analysis.get("summary"))
    whole_night = _dict(analysis.get("whole_night_scoring"))
    if whole_night.get("status") != "done":
        raise NightNeedsReanalysis(
            f"Whole-night staging is not available for {root.name} (status: {whole_night.get('status') or 'missing'}); re-run night analysis."
        )
    scoring_input = _dict(whole_night.get("input"))
    rows = [row for row in analysis["hypnogram"] if isinstance(row, dict)]

    wall_s = _number(summary.get("wall_duration_s")) or max(
        (_float(row.get("onset_s")) + _float(row.get("duration_s")) for row in rows),
        default=0.0,
    )
    slot_count = min(MAX_SLOTS, math.ceil(wall_s / EPOCH_S)) if wall_s > 0 else 0
    stages = [NOT_RECORDED] * slot_count
    confidence: list[float | None] = [None] * slot_count
    exact_confidence: list[float | None] = [None] * slot_count
    unplaced = 0
    last_index = -1
    last_onset = -math.inf
    for row in sorted(rows, key=lambda item: _float(item.get("onset_s"))):
        onset = _float(row.get("onset_s"))
        # Nearest slot, so a sub-second offset after a short dropout does not
        # open a false 30-second gap. A row that lands on a taken slot moves
        # to the next one only when it is genuinely a later epoch.
        index = round(onset / EPOCH_S)
        if index <= last_index:
            index = last_index + 1 if onset - last_onset >= EPOCH_S / 2 else -1
        if not 0 <= index < slot_count:
            unplaced += 1
            continue
        last_index, last_onset = index, onset
        stage = canonical_stage(row.get("stage"))
        stages[index] = stage
        value = _number(row.get("confidence"))
        if stage != UNSCORED and value is not None:
            exact_confidence[index] = value
            confidence[index] = round(value, 2)

    metadata = _read_json(root / "metadata.json")
    synthetic = bool(metadata.get("synthetic")) or str(metadata.get("board") or "").startswith("synthetic")
    metrics = _metrics(stages)
    staged = [value for stage, value in zip(stages, exact_confidence) if stage in SUMMARY_STAGE_KEYS]
    low_confidence = sum(1 for value in staged if value is not None and value < LOW_CONFIDENCE_THRESHOLD)
    # Sub-epoch startup fragments carry no scorable EEG; only real exclusions matter here.
    parts_left_out = sum(1 for error in _list(whole_night.get("errors")) if isinstance(error, dict) and error.get("reason") != "shorter_than_epoch")
    channel_fractions = _dict(scoring_input.get("channel_artifact_epoch_fraction"))
    recorded_slots = sum(1 for stage in stages if stage != NOT_RECORDED)
    unscored_fraction = stages.count(UNSCORED) / recorded_slots if recorded_slots else 0.0

    validation = _validation(analysis.get("stage_validation"))
    caveats = [RESEARCH_ONLY_DISCLAIMER]
    if validation and validation["status"] == "user_disputed":
        reason = validation["reason"] or "no reason given"
        caveats.append(f"You marked this night's staging as unreliable: {reason}")
    if parts_left_out:
        caveats.append(f"{parts_left_out} recording parts were left out of staging.")
    if unplaced:
        caveats.append(f"{unplaced} epochs could not be placed on the night timeline and are not shown.")
    if metrics["not_recorded_min"] and wall_s and metrics["not_recorded_min"] * 60 / wall_s > 0.1:
        caveats.append("More than 10% of the night was not recorded; totals cover recorded time only.")
    if unscored_fraction > 0.2:
        caveats.append("More than 20% of recorded time was artifact or unscored; check headband contact.")
    if staged and low_confidence / len(staged) > 0.2:
        caveats.append("More than 20% of staged epochs are low-confidence; treat stage totals as rough.")
    caveats.append("Muse electrodes only approximate a clinical montage; REM is likely underestimated.")
    caveats.append(N3_CAVEAT)
    if synthetic:
        caveats.append("Synthetic night: generated test data, not a real recording.")

    return {
        "schema_version": SCHEMA_VERSION,
        "summary_type": SUMMARY_TYPE,
        "generated_at": utc_now_iso(),
        "night": {
            "id": str(analysis.get("night_id") or root.name),
            "started_at": analysis.get("night_started_at"),
            "stopped_at": analysis.get("night_stopped_at"),
            "part_count": int(_number(summary.get("part_count"), 0.0) or 0),
            "synthetic": synthetic,
        },
        "scorer": {
            "id": str(whole_night["scorer"]),
            "version": whole_night.get("scorer_version"),
            "status": whole_night["status"],
            "eeg_derivation": scoring_input.get("eeg_derivation"),
            "eog_derivation": scoring_input.get("eog_derivation"),
            "reference": scoring_input.get("reference"),
        },
        "metrics": metrics,
        "hypnogram": {"epoch_s": EPOCH_S, "stages": stages, "confidence": confidence},
        "confidence": {
            "mean": round(sum(known) / len(known), 3) if (known := [value for value in staged if value is not None]) else None,
            "low_confidence_epochs": low_confidence,
            "low_confidence_threshold": LOW_CONFIDENCE_THRESHOLD,
            "uncertain_gap_epochs": int(_number(summary.get("uncertain_epoch_count"), 0.0) or 0),
        },
        "signal_quality": {
            "unscored_fraction": round(unscored_fraction, 3),
            "channels": [
                {"channel": str(channel), "artifact_fraction": _number(value)}
                for channel, value in channel_fractions.items()
            ],
        },
        "synthetic_reference": _synthetic_reference(root / "synthetic_truth.json") if synthetic else None,
        "validation": validation,
        "caveats": caveats,
    }


def build_snapshot(night_dirs: list[Path]) -> dict[str, Any]:
    """Bundle analyzed nights, newest first, skipping nights with no staged epochs.

    Nights whose analysis predates whole-night staging are listed under
    ``skipped`` so the exporter can tell the user to re-run them.
    """

    summaries = []
    skipped = []
    for night_dir in night_dirs:
        try:
            item = build_night_results_summary(night_dir)
        except FileNotFoundError:
            continue
        except NightNeedsReanalysis:
            skipped.append(Path(night_dir).name)
            continue
        if any(stage in SUMMARY_STAGE_KEYS for stage in item["hypnogram"]["stages"]):
            summaries.append(item)
    summaries.sort(key=lambda item: str(item["night"]["started_at"] or ""), reverse=True)
    return {
        "snapshot_type": SNAPSHOT_TYPE,
        "schema_version": SCHEMA_VERSION,
        "exported_at": utc_now_iso(),
        "summaries": summaries,
        "skipped": skipped,
    }


def _validation(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    reason = value.get("reason") or value.get("note")
    return {"status": str(value.get("status") or ""), "reason": str(reason) if reason else None}


def _metrics(stages: list[str]) -> dict[str, Any]:
    """Night metrics counted from the wall-clock grid so they always match the chart."""

    minutes = {stage: stages.count(stage) * EPOCH_S / 60 for stage in SUMMARY_STAGE_KEYS}
    sleep_slots = [index for index, stage in enumerate(stages) if stage in SLEEP_STAGES]
    onset = sleep_slots[0] if sleep_slots else None
    # Latency is only meaningful when every slot before sleep onset was recorded and staged.
    latency = onset * EPOCH_S / 60 if onset is not None and all(stage == "W" for stage in stages[:onset]) else None
    waso = None
    unknown_after_onset = None
    if sleep_slots:
        between = stages[sleep_slots[0]: sleep_slots[-1] + 1]
        waso = between.count("W") * EPOCH_S / 60
        unknown_after_onset = (between.count(UNSCORED) + between.count(NOT_RECORDED)) * EPOCH_S / 60

    def stage_latency(stage: str) -> float | None:
        if onset is None:
            return None
        first = next((index for index, value in enumerate(stages) if value == stage), None)
        return (first - onset) * EPOCH_S / 60 if first is not None else None

    total_sleep = sum(minutes[stage] for stage in SLEEP_STAGES)
    staged_total = total_sleep + minutes["W"]
    return {
        "time_in_bed_min": round(len(stages) * EPOCH_S / 60, 1),
        "recorded_min": round((len(stages) - stages.count(NOT_RECORDED)) * EPOCH_S / 60, 1),
        "not_recorded_min": round(stages.count(NOT_RECORDED) * EPOCH_S / 60, 1),
        "unscored_min": round(stages.count(UNSCORED) * EPOCH_S / 60, 1),
        "total_sleep_min": round(total_sleep, 1),
        # Share of staged time spent asleep. Classic sleep efficiency would treat
        # unrecorded time as wake or sleep, so it is not reported.
        "sleep_share_of_staged_pct": round(100 * total_sleep / staged_total, 1) if staged_total else None,
        "sleep_onset_latency_min": latency,
        "waso_min": waso,
        "unknown_after_onset_min": unknown_after_onset,
        "stage_minutes": {stage: round(value, 1) for stage, value in minutes.items()},
        "stage_latency_min": {stage: stage_latency(stage) for stage in ("N3", "REM")},
    }


def _synthetic_reference(path: Path) -> dict[str, Any] | None:
    totals = _dict(_read_json(path).get("stage_totals_s"))
    if not totals:
        return None
    reference: dict[str, float] = {}
    for key, value in totals.items():
        stage = canonical_stage(key)
        if stage in SUMMARY_STAGE_KEYS and _number(value) is not None:
            reference[stage] = round(reference.get(stage, 0.0) + (_number(value) or 0.0) / 60, 1)
    return {"scenario": _read_json(path).get("scenario"), "stage_minutes": reference}


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _float(value: Any) -> float:
    number = _number(value)
    return number if number is not None else 0.0


def _number(value: Any, default: float | None = None) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)) or value == "":
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default
