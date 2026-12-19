"""Shared result schema for sleep-stage scorer adapters."""

from __future__ import annotations

from pathlib import Path
from typing import Any

SCORER_RESULT_SCHEMA_VERSION = 1
SCORER_RESULT_TYPE = "sleep_stage_scorer"
RESEARCH_ONLY_DISCLAIMER = (
    "Research-only output for personal Muse EEG review; not a clinical diagnosis, medical device, or PSG replacement."
)
SCORER_STATUSES = {"running", "done", "failed", "not_applicable"}
REQUIRED_SCORER_RESULT_KEYS = {
    "schema_version",
    "analysis_type",
    "scorer",
    "scorer_version",
    "scorer_kind",
    "status",
    "started_at",
    "finished_at",
    "error",
    "input",
    "epoch_s",
    "epoch_count",
    "stage_counts",
    "confidence",
    "quality_flags",
    "stats",
    "outputs",
    "notes",
}


def build_scorer_result(
    *,
    scorer: str,
    scorer_version: str,
    scorer_kind: str,
    started_at: str,
    status: str = "running",
    finished_at: str | None = None,
    error: str | None = None,
    session_dir: Path | str | None = None,
    edf_file: Path | str | None = None,
    channels: list[str] | None = None,
    primary_channel: str | None = None,
    epoch_s: int = 30,
    epoch_count: int = 0,
    stage_counts: dict[str, Any] | None = None,
    confidence: dict[str, Any] | None = None,
    quality_flags: dict[str, Any] | None = None,
    stats: dict[str, Any] | None = None,
    outputs: dict[str, str] | None = None,
    notes: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": SCORER_RESULT_SCHEMA_VERSION,
        "analysis_type": SCORER_RESULT_TYPE,
        "scorer": scorer,
        "scorer_version": scorer_version,
        "scorer_kind": scorer_kind,
        "status": status,
        "started_at": started_at,
        "finished_at": finished_at,
        "error": error,
        "input": {
            "session_dir": str(session_dir) if session_dir is not None else None,
            "edf_file": str(edf_file) if edf_file is not None else None,
            "channels": list(channels or []),
            "primary_channel": primary_channel,
        },
        "epoch_s": int(epoch_s),
        "epoch_count": int(epoch_count),
        "stage_counts": stage_counts or {},
        "confidence": confidence or _empty_confidence(),
        "quality_flags": quality_flags or _empty_quality_flags(),
        "stats": stats or {},
        "outputs": outputs or {},
        "notes": notes or [],
    }


def validate_scorer_result(result: dict[str, Any]) -> None:
    missing = sorted(REQUIRED_SCORER_RESULT_KEYS - set(result))
    if missing:
        raise ValueError(f"Missing scorer result keys: {', '.join(missing)}")
    if result["schema_version"] != SCORER_RESULT_SCHEMA_VERSION:
        raise ValueError(f"Unsupported scorer result schema version: {result['schema_version']}")
    if result["analysis_type"] != SCORER_RESULT_TYPE:
        raise ValueError(f"Unsupported analysis type: {result['analysis_type']}")
    if result["status"] not in SCORER_STATUSES:
        raise ValueError(f"Unsupported scorer result status: {result['status']}")
    if not isinstance(result["notes"], list) or not all(isinstance(note, str) for note in result["notes"]):
        raise ValueError("Scorer result notes must be a list of strings")
    if not isinstance(result["input"], dict):
        raise ValueError("Scorer result input must be an object")
    for key in ("channels", "primary_channel"):
        if key not in result["input"]:
            raise ValueError(f"Missing scorer input key: {key}")


def _empty_confidence() -> dict[str, Any]:
    return {
        "mean": None,
        "median": None,
        "low_confidence_epochs": 0,
        "epoch_count": 0,
    }


def _empty_quality_flags() -> dict[str, Any]:
    return {
        "low_confidence_epoch_count": 0,
        "review_needed_epoch_count": 0,
        "artifact_epoch_count": 0,
    }
