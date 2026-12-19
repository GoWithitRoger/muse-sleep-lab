"""Gap-aware aggregate analysis for a logical overnight capture.

A logical night needs a boundary that tolerates failed and partial recording
parts: a failed part can still contain durable, indexed EEG samples.  This
module materializes each part through
:func:`materialize_capture_for_analysis`, stages every recovered snapshot as
one continuous recording, and maps the epochs back onto each part's wall-clock
time.  Parts themselves are never staged on their own.

This is a research and personal-wellness view.  It is not a clinical PSG
report and the YASA stages remain estimates that require review.
"""

from __future__ import annotations

import csv
import fcntl
import json
import math
import os
from collections.abc import Generator
from contextlib import contextmanager
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import mne
import numpy as np

from .capture_materialization import (
    materialize_capture_for_analysis,
    night_snapshot_run_prefix,
    prune_superseded_snapshots,
)
from .night_report import render_night_report
from .paths import catalog_json, find_recordings_root, resolve_path_fields
from .recording import CHANNEL_NAMES_4
from .scorer_schema import RESEARCH_ONLY_DISCLAIMER, build_scorer_result
from .stages import ARTIFACT_STAGE, UNSCORED_LABELS, UNSCORED_STAGE
from .scoring import SCORER_NAME, stage_continuous_muse_eeg
from .timeutils import utc_now_iso

ProgressCallback = Callable[[int, int, str], None]

_ABSENT_PSG_SENSORS = ("EOG", "EMG", "ECG", "respiration", "SpO2")
# BrainFlow segment timestamps jitter by milliseconds at ordinary drain
# boundaries (more than a couple of samples at 256 Hz). Only gaps longer than
# one second are retained as missing wall time.
_TIMELINE_GAP_TOLERANCE_S = 1.0
# Whole-night rows sit on the 30 s grid of their span; a row whose onset is
# within two samples (7.8125 ms at 256 Hz) of a span edge belongs to that span.
# This must stay far below the epoch length so every row maps to one span.
_ROW_ONSET_TOLERANCE_S = 2.0 / 256.0
_EPOCH_S = 30
# A materialized part waits in this state until the whole-night mapping decides
# whether its epochs were staged ("done") or not ("partial").
_PENDING_SCORING = "pending_scoring"
# Statuses whose final value is decided by the whole-night mapping. Cached
# nights carry "done"/"partial"; a fresh run carries the pending state.
_MAPPABLE_STATUSES = {_PENDING_SCORING, "done", "partial"}


def run_night_analysis(
    store: Any,
    night_id: str,
    *,
    eeg: str = "auto",
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Analyze every recoverable part in a logical night as one recording.

    ``store`` is intentionally duck typed so callers can use the existing
    :class:`~muse_sleep_lab.storage.LabStore` or a small test double.  The
    function never changes source session files, recording state, or SQLite;
    it writes only the aggregate files below ``store.base_dir / night_id`` and
    the immutable analysis snapshots created by materialization.
    """

    started_at = utc_now_iso()
    night = store.get_logical_night(night_id)
    if not isinstance(night, dict):
        return _failed_result(night_id, started_at, f"Unknown logical night: {night_id}")

    part_ids = [str(item) for item in (night.get("part_session_ids") or night.get("partSessionIds") or [])]
    raw_parts = night.get("part_summaries") or night.get("partSummaries") or []
    if not part_ids and isinstance(raw_parts, list):
        part_ids = [
            str(item.get("id") or item.get("session_id") or item.get("sessionId"))
            for item in raw_parts
            if isinstance(item, dict) and (item.get("id") or item.get("session_id") or item.get("sessionId"))
        ]
    parts = _resolve_parts(store, part_ids, raw_parts)
    if not parts:
        return _failed_result(night_id, started_at, "Logical night has no recording parts.", part_session_ids=part_ids)
    active_states = {"starting", "recording", "stopping", "assembling"}
    active_parts = [
        str(part.get("id") or part.get("session_id"))
        for part in parts
        if str(part.get("status") or "").lower() in active_states
    ]
    if active_parts:
        return _failed_result(
            night_id,
            started_at,
            f"Logical night contains active recording parts: {', '.join(active_parts)}. Wait for capture to finish.",
            part_session_ids=part_ids,
        )

    night_dir = _night_directory(store, night_id)
    night_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(night_dir, 0o700)
    # Concurrent runs of one night would prune each other's snapshots and
    # overwrite each other's results; the second run fails loudly instead.
    with night_analysis_lock(night_dir, night_id):
        night_started = _parse_time(night.get("started_at") or night.get("startedAt"))
        if night_started is None:
            night_started = min((started for started in map(_part_started, parts) if started is not None), default=None)

        aggregate_gaps: list[dict[str, Any]] = []
        analyzed_parts: list[dict[str, Any]] = []
        total = len(parts)
        for index, part in enumerate(parts):
            session_id = str(part.get("id") or part.get("session_id") or part.get("sessionId") or part_ids[index])
            _progress(on_progress, index, total, f"Analyzing part {index + 1} of {total}: {session_id}")
            analyzed = _analyze_part(
                part,
                session_id=session_id,
                night_started=night_started,
                night_id=night_id,
            )
            analyzed_parts.append(analyzed)
            aggregate_gaps.extend(analyzed.get("gaps") or [])

        _progress(on_progress, total, total, "Scoring the whole night as one recording")
        whole_night = _score_whole_night(analyzed_parts, eeg=eeg, night_dir=night_dir)
        whole_night_error: str | None = None
        if whole_night.get("status") == "done":
            aggregate_rows = whole_night.pop("hypnogram_rows")
        else:
            # Per-part YASA stages are superseded and must never stand in for the
            # night's hypnogram.
            aggregate_rows = []
            reason = (
                whole_night.get("error")
                or "; ".join(str(item.get("error")) for item in whole_night.get("errors") or [] if isinstance(item, dict) and item.get("error"))
                or f"scorer status {whole_night.get('status')}"
            )
            whole_night_error = f"Whole-night staging failed: {reason}. Re-run night analysis after fixing the cause."
            _mark_unscored(analyzed_parts, whole_night_error)

        # A restarted recorder creates an inter-part gap even when both parts are
        # individually contiguous. Preserve it in the aggregate timeline.
        ordered_parts = sorted(
            (part for part in analyzed_parts if part.get("wall_start_s") is not None and part.get("status") not in {"excluded", "missing_capture", "unscored"}),
            key=lambda part: float(part.get("wall_start_s") or 0),
        )
        _append_union_gaps(ordered_parts, aggregate_gaps)
        # Include the unrecorded edges of the requested night window when the
        # catalog has reliable stop timing. These are distinct from recorded EEG
        # that could not be scored.
        night_stopped = _parse_time(night.get("stopped_at") or night.get("stoppedAt"))
        window_end = _seconds_between(night_started, night_stopped) if night_started and night_stopped else None
        if night_started:
            _append_window_edge_gaps(ordered_parts, aggregate_gaps, window_end)

        aggregate_rows.sort(key=lambda row: (float(row.get("onset_s") or 0), str(row.get("part_session_id") or "")))
        aggregate_gaps.sort(key=lambda row: float(row.get("onset_s") or 0))
        summary = _aggregate_summary(analyzed_parts, aggregate_rows, aggregate_gaps)
        if window_end is not None:
            summary["wall_start_s"] = 0.0
            summary["wall_end_s"] = round(window_end, 3)
            summary["wall_duration_s"] = round(window_end, 3)
        available = _available_channels(analyzed_parts, eeg=eeg)
        result: dict[str, Any] = {
            "schema_version": 1,
            "analysis": "night_analysis",
            "status": "failed" if whole_night_error else _night_status(analyzed_parts),
            "night_id": str(night_id),
            "night_started_at": night.get("started_at") or night.get("startedAt"),
            "night_stopped_at": night.get("stopped_at") or night.get("stoppedAt"),
            "part_session_ids": [str(item.get("session_id")) for item in analyzed_parts],
            "started_at": started_at,
            "finished_at": utc_now_iso(),
            "primary_channel": eeg,
            "epoch_s": 30,
            "parts": analyzed_parts,
            "hypnogram": aggregate_rows,
            "gaps": aggregate_gaps,
            "summary": summary,
            "quality": _aggregate_quality(analyzed_parts, aggregate_rows),
            "available_channels": available,
            "whole_night_scoring": whole_night,
            "notes": [
                "This is a local research and personal-wellness analysis, not a clinical diagnosis or polysomnography replacement.",
                "YASA stages are estimates based on available Muse EEG and should be reviewed with signal quality and confidence.",
                "Missing intervals are preserved in wall-clock time; stages are never assigned to dropout time.",
                "Clinical PSG sensors such as EOG, EMG, ECG, respiration, and SpO2 are absent unless separately recorded.",
            ],
        }
        if whole_night_error:
            result["error"] = whole_night_error
        review = _read_json(night_dir / "night_review.json")
        if isinstance(review.get("stage_validation"), dict):
            result["stage_validation"] = review["stage_validation"]
        _attach_current_aisleep(result, night_dir / "night_aisleep.json")
        analysis_file = night_dir / "night_analysis.json"
        report_file = night_dir / "night_report.html"
        result["outputs"] = {
            "night_analysis_json": str(analysis_file),
            "night_report_html": str(report_file),
        }
        _write_json_atomic(analysis_file, result)
        _write_report(report_file, result)
        # Only after the new analysis is durably written does any older snapshot
        # stop being referenced; the pruning outcome is then recorded with it.
        result["snapshot_pruning"] = _prune_superseded_part_snapshots(analyzed_parts, night_id)
        _write_json_atomic(analysis_file, result)
        _progress(on_progress, total, total, "Night analysis complete")
        return result


@contextmanager
def night_analysis_lock(night_dir: Path, night_id: str) -> Generator[None, None, None]:
    """Hold the night's analysis lock, or raise if another run holds it."""

    with (night_dir / ".night_analysis.lock").open("a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"Another analysis of night {night_id} is already running; wait for it to finish.") from exc
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def part_snapshot_supersedes_older(part: dict[str, Any]) -> bool:
    """Whether this part's current snapshot makes its older ones disposable.

    True only when the part's snapshot is current and was fully included in
    the night ("done"). Snapshot pruning depends on this meaning; keep it if
    part status is redefined.
    """

    return part.get("status") == "done"


def _prune_superseded_part_snapshots(parts: list[dict[str, Any]], night_id: str) -> dict[str, Any]:
    """Drop raw copies from this night's older snapshots of fully scored parts."""

    pruned: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for part in parts:
        current = part.get("analysis_session_dir")
        if not part_snapshot_supersedes_older(part) or not current:
            continue
        session_id = str(part.get("session_id") or "")
        try:
            removed = prune_superseded_snapshots(
                Path(str(part.get("source_session_dir") or "")),
                current=Path(str(current)),
                run_prefix=night_snapshot_run_prefix(night_id, session_id),
            )
        except OSError as exc:
            errors.append({"session_id": session_id, "error": str(exc)})
            continue
        pruned.extend({"session_id": session_id, **item} for item in removed)
    return {
        "pruned": pruned,
        "freed_bytes": sum(entry["bytes"] for item in pruned for entry in item["removed"]),
        "errors": errors,
    }


def reaggregate_cached_night_analysis(result_path: Path | str, store: Any | None = None) -> dict[str, Any]:
    """Rebuild timeline fields from cached scorer outputs without rescoring.

    This is useful after a timeline-mapping fix: the cached whole-night YASA
    hypnogram is authoritative while indexed segment spans and gap-aware epoch
    geometry are recalculated. A night analyzed before whole-night staging has
    no such hypnogram and must be re-analyzed.
    """

    analysis_file = Path(result_path).expanduser().resolve()
    if not analysis_file.is_file():
        raise ValueError(f"Cached night analysis is not readable: {analysis_file}")
    with night_analysis_lock(analysis_file.parent, analysis_file.parent.name):
        return _reaggregate_cached_night_analysis(analysis_file, store)


def _reaggregate_cached_night_analysis(analysis_file: Path, store: Any | None) -> dict[str, Any]:
    result = _read_json(analysis_file)
    if not result or not isinstance(result.get("parts"), list):
        raise ValueError(f"Cached night analysis is not readable: {analysis_file}")
    root = Path(store.base_dir).resolve() if store is not None else find_recordings_root(analysis_file)
    if root is not None:
        result = resolve_path_fields(result, root)
    cached_whole_night = result.get("whole_night_scoring")
    if not isinstance(cached_whole_night, dict) or cached_whole_night.get("status") != "done":
        raise ValueError("This night was analyzed before whole-night staging; re-run night analysis.")
    night_started = _parse_time(result.get("night_started_at"))
    night_stopped = _parse_time(result.get("night_stopped_at"))
    cached_by_id = {
        str(part.get("session_id")): dict(part)
        for part in result["parts"]
        if isinstance(part, dict) and part.get("session_id")
    }
    membership_parts: list[dict[str, Any]] | None = None
    membership_ids: list[str] | None = None
    if store is not None:
        night = store.get_logical_night(str(result.get("night_id") or ""))
        if isinstance(night, dict):
            membership_ids = [str(item) for item in (night.get("part_session_ids") or night.get("partSessionIds") or [])]
            raw_parts = night.get("part_summaries") or night.get("partSummaries") or []
            membership_parts = _resolve_parts(store, membership_ids, raw_parts)
            night_started = _parse_time(night.get("started_at") or night.get("startedAt")) or night_started
            night_stopped = _parse_time(night.get("stopped_at") or night.get("stoppedAt")) or night_stopped
            result["night_started_at"] = night.get("started_at") or night.get("startedAt")
            result["night_stopped_at"] = night.get("stopped_at") or night.get("stoppedAt")
    source_parts = membership_parts if membership_parts is not None else list(cached_by_id.values())
    rebuilt_parts: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    for source_part in source_parts:
        session_id = str(source_part.get("id") or source_part.get("session_id") or source_part.get("sessionId") or "")
        cached = cached_by_id.get(session_id)
        exclusion_reason = _exclusion_reason(source_part)
        if exclusion_reason:
            started = _part_started(source_part)
            offset = _seconds_between(night_started, started) if night_started and started else 0.0
            rebuilt_parts.append(_excluded_part(source_part, session_id, exclusion_reason, part_offset_s=offset))
            continue
        if cached is None:
            # Membership can grow after a run completes. Preserve the new raw
            # descriptor, but never claim it was scored during cache-only
            # regeneration.
            part = _unscored_cached_part(source_part, session_id, night_started=night_started)
            rebuilt_parts.append(part)
            continue
        part = dict(cached)
        part["source_status"] = source_part.get("source_status") or source_part.get("status") or part.get("source_status")
        part["source_session_dir"] = str(_part_path(source_part))
        started = _part_started(source_part)
        part["part_offset_s"] = round(_seconds_between(night_started, started), 6) if night_started and started else _number(part.get("part_offset_s"), 0.0)
        source_dir = Path(str(part.get("source_session_dir") or ""))
        intervals, _ = _segment_intervals(source_dir)
        offset = _number(part.get("part_offset_s"), 0.0)
        wall_intervals = [
            {**interval, "wall_start_s": offset + interval["offset_s"], "wall_end_s": offset + interval["offset_s"] + interval["duration_s"]}
            for interval in intervals
        ]
        if not wall_intervals:
            part["status"] = "missing_capture"
            part["analysis_status"] = "skipped"
            part["captured_duration_s"] = 0.0
            part["raw_capture_duration_s"] = _raw_capture_duration(source_part, intervals)
            part["scored_duration_s"] = 0.0
            part["unscored_duration_s"] = 0.0
            part["wall_start_s"] = None
            part["wall_end_s"] = None
            part["gaps"] = []
            rebuilt_parts.append(part)
            continue
        part["gaps"] = _gaps_for_intervals(wall_intervals, str(part.get("session_id")))
        part["captured_duration_s"] = round(sum(interval["duration_s"] for interval in wall_intervals), 6)
        part["wall_start_s"] = wall_intervals[0]["wall_start_s"] if wall_intervals else offset
        part["wall_end_s"] = wall_intervals[-1]["wall_end_s"] if wall_intervals else offset
        gaps.extend(part["gaps"])
        rebuilt_parts.append(part)
    ordered = sorted(
        (item for item in rebuilt_parts if item.get("wall_start_s") is not None and item.get("status") not in {"excluded", "missing_capture", "unscored"}),
        key=lambda item: float(item.get("wall_start_s") or 0),
    )
    _append_union_gaps(ordered, gaps)
    window_end = _seconds_between(night_started, night_stopped) if night_started and night_stopped else None
    if night_started:
        _append_window_edge_gaps(ordered, gaps, window_end)
    cached_rows = _read_hypnogram_csv(Path(str(cached_whole_night.get("hypnogram_csv") or "")))
    spans = [item for item in cached_whole_night.get("parts") or [] if isinstance(item, dict)]
    if not cached_rows or not spans:
        raise ValueError(f"The cached whole-night hypnogram is missing or empty: {cached_whole_night.get('hypnogram_csv')}. Re-run night analysis.")
    rows = _map_whole_night(cached_rows, rebuilt_parts, spans)
    rows.sort(key=lambda item: (float(item.get("onset_s") or 0), str(item.get("part_session_id") or "")))
    gaps.sort(key=lambda item: float(item.get("onset_s") or 0))
    result["parts"] = rebuilt_parts
    if membership_ids is not None:
        result["part_session_ids"] = membership_ids
    result["hypnogram"] = rows
    result["gaps"] = gaps
    result["summary"] = _aggregate_summary(rebuilt_parts, rows, gaps)
    if window_end is not None:
        result["summary"]["wall_start_s"] = 0.0
        result["summary"]["wall_end_s"] = round(window_end, 3)
        result["summary"]["wall_duration_s"] = round(window_end, 3)
    result["status"] = _night_status(rebuilt_parts)
    result["quality"] = _aggregate_quality(rebuilt_parts, rows)
    result["available_channels"] = _available_channels(rebuilt_parts, eeg=str(result.get("primary_channel") or "auto"))
    result["finished_at"] = utc_now_iso()
    review = _read_json(analysis_file.parent / "night_review.json")
    if isinstance(review.get("stage_validation"), dict):
        result["stage_validation"] = review["stage_validation"]
    _attach_current_aisleep(result, analysis_file.parent / "night_aisleep.json")
    # The report always lives beside its analysis. A stored output path may
    # predate a move of the recordings root and name the old location.
    report_file = analysis_file.with_name("night_report.html")
    previous_outputs = result.get("outputs")
    result["outputs"] = {
        **(previous_outputs if isinstance(previous_outputs, dict) else {}),
        "night_analysis_json": str(analysis_file),
        "night_report_html": str(report_file),
    }
    _write_json_atomic(analysis_file, result)
    _write_report(report_file, result)
    return result


def _analyze_part(
    part: dict[str, Any],
    *,
    session_id: str,
    night_started: datetime | None,
    night_id: str,
) -> dict[str, Any]:
    """Materialize one part's verified snapshot and record its capture timeline.

    Staging happens once for the whole night in :func:`_score_whole_night`; the
    part's final status is assigned when its epochs are mapped back.
    """

    source_dir = _part_path(part)
    status = str(part.get("status") or "unknown")
    started = _part_started(part)
    part_offset = _seconds_between(night_started, started) if night_started and started else 0.0
    intervals, index_error = _segment_intervals(source_dir)
    wall_intervals = _wall_intervals(intervals, part_offset)
    gaps = _gaps_for_intervals(wall_intervals, session_id)
    part_result: dict[str, Any] = {
        "session_id": session_id,
        "source_session_dir": str(source_dir),
        "source_status": status,
        "part_offset_s": round(part_offset, 6),
        "captured_duration_s": round(sum(float(row["duration_s"]) for row in wall_intervals), 6),
        "wall_start_s": wall_intervals[0]["wall_start_s"] if wall_intervals else part_offset,
        "wall_end_s": wall_intervals[-1]["wall_end_s"] if wall_intervals else part_offset,
        "gaps": gaps,
        "errors": [],
    }
    exclusion_reason = _exclusion_reason(part)
    if exclusion_reason:
        return _excluded_part(part, session_id, exclusion_reason, source_dir=source_dir, intervals=intervals, part_offset_s=part_offset)
    if not wall_intervals:
        part_result["status"] = "missing_capture"
        part_result["analysis_status"] = "skipped"
        part_result["errors"].append({"stage": "materialize_snapshot", "error": "No verified indexed EEG capture was available for this part."})
        part_result["scored_duration_s"] = 0.0
        part_result["unscored_duration_s"] = 0.0
        return part_result
    if index_error:
        part_result["errors"].append(index_error)
    try:
        snapshot = materialize_capture_for_analysis(
            source_dir,
            run_id=f"{night_snapshot_run_prefix(night_id, session_id)}{uuid.uuid4().hex[:8]}",
        )
    except Exception as exc:
        part_result["status"] = "unrecoverable"
        part_result["analysis_status"] = "failed"
        part_result["errors"].append({"stage": "materialize_snapshot", "error": str(exc)})
        part_result["scored_duration_s"] = 0.0
        part_result["unscored_duration_s"] = part_result["captured_duration_s"]
        return part_result

    part_result["snapshot"] = snapshot.as_result()
    part_result["analysis_session_dir"] = str(snapshot.path)
    part_result["analysis_scope"] = "verified_snapshot"
    # Provisional until the whole-night span is known; see _map_whole_night.
    part_result["status"] = _PENDING_SCORING
    part_result["analysis_status"] = _PENDING_SCORING
    part_result["scored_duration_s"] = 0.0
    part_result["unscored_duration_s"] = part_result["captured_duration_s"]
    part_result["quality"] = _part_quality(snapshot.path)
    return part_result


def part_capture_intervals(part: dict[str, Any]) -> list[dict[str, Any]]:
    """Wall-clock capture intervals of a part from its indexed segments.

    ``part`` is a part entry of a saved night analysis. Interval order matches
    the part's analysis EDF, in which capture gaps are removed.
    """

    intervals, _ = _segment_intervals(Path(str(part.get("source_session_dir") or "")))
    return _wall_intervals(intervals, _number(part.get("part_offset_s"), 0.0))


def _exclusion_reason(part: dict[str, Any]) -> str | None:
    value = part.get("analysis_exclusion_reason") or part.get("analysisExclusionReason")
    normalized = str(value).strip() if value is not None else ""
    return normalized or None


def _raw_capture_duration(part: dict[str, Any], intervals: list[dict[str, float]] | None = None) -> float:
    for key in (
        "raw_capture_duration_s",
        "verified_recorded_duration_s",
        "verifiedRecordedDurationSeconds",
        "recorded_duration_s",
        "recordedDurationSeconds",
    ):
        value = _number(part.get(key), math.nan)
        if math.isfinite(value) and value > 0:
            return round(value, 6)
    interval_duration = sum(float(item.get("duration_s") or 0) for item in (intervals or []))
    return round(interval_duration, 6)


def _excluded_part(
    part: dict[str, Any],
    session_id: str,
    reason: str,
    *,
    source_dir: Path | None = None,
    intervals: list[dict[str, float]] | None = None,
    part_offset_s: float = 0.0,
) -> dict[str, Any]:
    source_dir = source_dir or _part_path(part)
    return {
        "session_id": session_id,
        "source_session_dir": str(source_dir),
        "source_status": str(part.get("source_status") or part.get("status") or "unknown"),
        "part_offset_s": round(part_offset_s, 6),
        "captured_duration_s": 0.0,
        "raw_capture_duration_s": _raw_capture_duration(part, intervals),
        "wall_start_s": None,
        "wall_end_s": None,
        "gaps": [],
        "errors": [],
        "status": "excluded",
        "analysis_status": "skipped",
        "analysis_exclusion_reason": reason,
        "scored_duration_s": 0.0,
        "unscored_duration_s": 0.0,
    }


def _unscored_cached_part(part: dict[str, Any], session_id: str, *, night_started: datetime | None = None) -> dict[str, Any]:
    source_dir = _part_path(part)
    intervals, _ = _segment_intervals(source_dir)
    status = "missing_capture" if not intervals else "unscored"
    started = _part_started(part)
    part_offset = _seconds_between(night_started, started) if night_started and started else _number(part.get("part_offset_s"), 0.0)
    return {
        "session_id": session_id,
        "source_session_dir": str(source_dir),
        "source_status": str(part.get("source_status") or part.get("status") or "unknown"),
        "part_offset_s": round(part_offset, 6),
        "captured_duration_s": 0.0,
        "raw_capture_duration_s": _raw_capture_duration(part, intervals),
        "wall_start_s": None,
        "wall_end_s": None,
        "gaps": [],
        "errors": [{"stage": "cache_reconciliation", "error": "Part was added to night membership after the cached analysis and was not scored."}],
        "status": status,
        "analysis_status": "skipped",
        "scored_duration_s": 0.0,
        "unscored_duration_s": 0.0,
    }


def _segment_intervals(source_dir: Path) -> tuple[list[dict[str, float]], dict[str, str] | None]:
    index_file = source_dir / "segments" / "segment_index.jsonl"
    try:
        lines = index_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return [], None
    rows: list[dict[str, Any]] = []
    error: dict[str, str] | None = None
    for number, line in enumerate(lines, 1):
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            error = {"stage": "segment_index", "error": f"row {number}: {exc}"}
            continue
        if isinstance(value, dict) and value.get("complete") is True and value.get("stream_kind") == "default":
            rows.append(value)
    rows.sort(
        key=lambda row: (
            _number(row.get("first_brainflow_timestamp"), _number(row.get("first_timestamp"), math.inf)),
            _number(row.get("segment_index"), 0.0),
        )
    )
    if not rows:
        return [], error
    base_timestamp = _first_number(rows[0], "first_brainflow_timestamp", "first_timestamp")
    previous_offset: float | None = None
    previous_end: float | None = None
    intervals: list[dict[str, float]] = []
    for row in rows:
        sample_rate = _number(row.get("sample_rate_hz"), 0.0)
        sample_count = _number(row.get("sample_count"), 0.0)
        duration = sample_count / sample_rate if sample_rate > 0 else _number(row.get("window_s"), 0.0)
        if duration <= 0:
            continue
        timestamp = _first_number(row, "first_brainflow_timestamp", "first_timestamp")
        # Indexed BrainFlow timestamps are stronger evidence for an internal
        # gap than elapsed_start_s, which is a recorder timing estimate.
        if timestamp is not None and base_timestamp is not None:
            offset = timestamp - base_timestamp
        else:
            offset = _number(row.get("elapsed_start_s"), math.nan)
            if not math.isfinite(offset):
                offset = previous_offset or 0.0
        offset = max(0.0, offset)
        # Materialization removes repeated timestamp columns at segment
        # boundaries. Clip the corresponding indexed overlap here so the
        # aggregate does not count those samples a second time.
        if previous_end is not None and offset < previous_end:
            raw_end = offset + duration
            if raw_end <= previous_end:
                continue
            duration = raw_end - previous_end
            offset = previous_end
        intervals.append({"offset_s": offset, "duration_s": duration})
        previous_offset = offset
        previous_end = offset + duration
    return intervals, error


def _gaps_for_intervals(intervals: list[dict[str, Any]], session_id: str) -> list[dict[str, Any]]:
    gaps: list[dict[str, Any]] = []
    for previous, current in zip(intervals, intervals[1:]):
        gap = float(current["wall_start_s"]) - float(previous["wall_end_s"])
        if gap > _TIMELINE_GAP_TOLERANCE_S:
            gaps.append({"part_session_id": session_id, "onset_s": round(float(previous["wall_end_s"]), 6), "duration_s": round(gap, 6), "reason": "capture_gap"})
    return gaps


def _read_hypnogram_csv(candidate: Path) -> list[dict[str, Any]]:
    try:
        with candidate.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            rows: list[dict[str, Any]] = []
            for row in reader:
                onset = _number(row.get("onset"), math.nan)
                duration = _number(row.get("duration"), 30.0)
                if not math.isfinite(onset) or duration <= 0:
                    continue
                confidence = _number(row.get("confidence"), math.nan)
                rows.append({"onset_s": onset, "duration_s": duration, "stage": str(row.get("stage") or UNSCORED_STAGE), "confidence": None if not math.isfinite(confidence) else confidence})
            return rows
    except (OSError, UnicodeError):
        return []


def _wall_intervals(intervals: list[dict[str, float]], part_offset: float) -> list[dict[str, Any]]:
    return [
        {
            **interval,
            "wall_start_s": round(part_offset + float(interval["offset_s"]), 6),
            "wall_end_s": round(part_offset + float(interval["offset_s"]) + float(interval["duration_s"]), 6),
        }
        for interval in intervals
        if float(interval.get("duration_s") or 0) > 0
    ]


def _trim_intervals(intervals: list[dict[str, Any]], duration_s: float) -> list[dict[str, Any]]:
    """Keep the leading ``duration_s`` seconds of a part's capture intervals."""

    trimmed: list[dict[str, Any]] = []
    remaining = duration_s
    for interval in intervals:
        if remaining <= 0:
            break
        length = min(float(interval["duration_s"]), remaining)
        trimmed.append({**interval, "duration_s": length, "wall_end_s": round(float(interval["wall_start_s"]) + length, 6)})
        remaining -= length
    return trimmed


def _span_starts(spans: list[dict[str, Any]]) -> list[float]:
    """Start of each span on the concatenated scoring timeline."""

    starts: list[float] = []
    cursor = 0.0
    for span in spans:
        start = _number(span.get("compressed_start_s"), cursor)
        starts.append(start)
        cursor = start + _number(span.get("duration_s"), 0.0)
    return starts


def _map_whole_night(rows: list[dict[str, Any]], parts: list[dict[str, Any]], spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map whole-night epochs onto each part's wall time and make part totals agree.

    Every span holds a whole number of epochs, so each epoch belongs to exactly
    one part and is mapped with that part's own capture intervals. A part that
    is missing or excluded at rebuild time drops only its own epochs instead of
    shifting later parts onto the wrong wall time. Artifact epochs are recorded
    time that was not scored, so they never count toward scored duration.
    """

    scorable = {
        str(part.get("session_id")): part
        for part in parts
        if part.get("wall_start_s") is not None and part.get("status") not in {"excluded", "missing_capture", "unscored"}
    }
    for part in scorable.values():
        # Rebuilds start from cached parts; recompute this stage's verdict
        # instead of accumulating copies of it.
        errors = part.get("errors")
        if isinstance(errors, list):
            part["errors"] = [error for error in errors if not (isinstance(error, dict) and error.get("stage") == "whole_night_scoring")]
    mapped_all: list[dict[str, Any]] = []
    spanned: set[str] = set()
    for span, start in zip(spans, _span_starts(spans)):
        session_id = str(span.get("session_id"))
        duration = _number(span.get("duration_s"), 0.0)
        part = scorable.get(session_id)
        if part is None:
            continue
        spanned.add(session_id)
        span_rows = [
            {**row, "onset_s": float(row["onset_s"]) - start}
            for row in rows
            if start - _ROW_ONSET_TOLERANCE_S <= float(row["onset_s"]) < start + duration - _ROW_ONSET_TOLERANCE_S
        ]
        intervals, _ = _segment_intervals(Path(str(part.get("source_session_dir") or "")))
        wall = _trim_intervals(_wall_intervals(intervals, _number(part.get("part_offset_s"), 0.0)), duration)
        mapped, _ = _map_hypnogram(span_rows, wall, session_id)
        staged = [row for row in mapped if str(row.get("stage")).upper() not in UNSCORED_LABELS]
        scored = sum(float(row["covered_duration_s"]) for row in staged)
        part["scored_duration_s"] = round(scored, 6)
        part["unscored_duration_s"] = round(max(0.0, _number(part.get("captured_duration_s"), 0.0) - scored), 6)
        existing = part.get("quality")
        quality: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
        confidences = [_number(row.get("confidence"), math.nan) for row in staged]
        quality.update({
            "mean_confidence": _mean(confidences),
            "low_confidence_epoch_count": sum(1 for value in confidences if math.isfinite(value) and value < 0.5),
            "artifact_epoch_count": len(mapped) - len(staged),
            "uncertain_gap_epoch_count": sum(1 for row in mapped if row.get("uncertain")),
            "review_recommended": not staged or any(row.get("uncertain") for row in mapped) or len(mapped) > len(staged),
        })
        part["quality"] = quality
        if part.get("status") in _MAPPABLE_STATUSES:
            # The snapshot materialized and the whole-night span covers it.
            part["status"] = "done"
            part["analysis_status"] = "done"
        mapped_all.extend(mapped)
    for session_id, part in scorable.items():
        if session_id in spanned or part.get("status") not in _MAPPABLE_STATUSES:
            continue
        # Stages for this part are not on the whole-night timeline, so none of
        # its capture may be reported as scored or as a healthy part.
        part["status"] = "partial"
        part["analysis_status"] = "partial"
        part["scored_duration_s"] = 0.0
        part["unscored_duration_s"] = round(_number(part.get("captured_duration_s"), 0.0), 6)
        existing = part.get("quality")
        quality: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
        quality.update({"mean_confidence": None, "low_confidence_epoch_count": 0, "artifact_epoch_count": 0, "uncertain_gap_epoch_count": 0, "review_recommended": True})
        part["quality"] = quality
        part.setdefault("errors", []).append({"stage": "whole_night_scoring", "error": "Part was not included in whole-night YASA scoring."})
    return mapped_all


def _mark_unscored(parts: list[dict[str, Any]], error: str) -> None:
    """Mark materialized parts as unscored when whole-night staging failed."""

    for part in parts:
        if part.get("status") != _PENDING_SCORING:
            continue
        part["status"] = "partial"
        part["analysis_status"] = "partial"
        part.setdefault("errors", []).append({"stage": "whole_night_scoring", "error": error})


def _score_whole_night(parts: list[dict[str, Any]], *, eeg: str, night_dir: Path) -> dict[str, Any]:
    """Score every recovered part as one continuous recording.

    YASA derives time-of-night features and robust-scaled rolling features
    from its whole input. Scoring parts separately made every restart look
    like sleep onset and normalized deep sleep against itself. Parts are
    concatenated in wall order, each trimmed to whole 30-second epochs so no
    epoch mixes two recordings; gaps are removed for scoring (so YASA's time
    features are compressed, not true clock time) and epochs are mapped back
    onto wall time so gaps stay gaps.
    """

    started_at = utc_now_iso()
    candidates = sorted(
        (
            part for part in parts
            if part.get("status") == _PENDING_SCORING and part.get("analysis_session_dir") and part.get("wall_start_s") is not None
        ),
        key=lambda part: float(part.get("wall_start_s") or 0),
    )
    errors: list[dict[str, str]] = []
    headers: list[tuple[dict[str, Any], Any, float, tuple[str, ...]]] = []
    for part in candidates:
        try:
            raw = mne.io.read_raw_edf(Path(str(part["analysis_session_dir"])) / "eeg.edf", preload=False, verbose=False)
        except Exception as exc:
            errors.append({"part_session_id": str(part.get("session_id")), "reason": "unreadable", "error": str(exc)})
            continue
        headers.append((part, raw, float(raw.info["sfreq"]), tuple(name for name in CHANNEL_NAMES_4 if name in raw.ch_names)))
    # Use the sampling rate and channel set that covers the most capture so
    # one unusual part cannot exclude the rest of the night.
    weight: dict[tuple[float, tuple[str, ...]], float] = {}
    for _, raw, part_sf, names in headers:
        weight[(part_sf, names)] = weight.get((part_sf, names), 0.0) + raw.n_times / part_sf
    reference = max(weight, key=lambda key: weight[key]) if weight else None

    chunks: dict[str, list[np.ndarray]] = {}
    spans: list[dict[str, Any]] = []
    cursor = 0.0
    for part, raw, part_sf, names in headers:
        session_id = str(part.get("session_id"))
        if reference is None or (part_sf, names) != reference:
            errors.append({"part_session_id": session_id, "reason": "mismatched_input", "error": f"Sampling rate or channels ({part_sf} Hz, {', '.join(names)}) differ from the night's main recording."})
            continue
        intervals, _ = _segment_intervals(Path(str(part.get("source_session_dir") or "")))
        captured_samples = int(round(sum(float(item["duration_s"]) for item in intervals if float(item.get("duration_s") or 0) > 0) * part_sf))
        epoch_samples = int(round(_EPOCH_S * part_sf))
        samples = min(int(raw.n_times), captured_samples)
        samples -= samples % epoch_samples
        if samples <= 0:
            errors.append({"part_session_id": session_id, "reason": "shorter_than_epoch", "error": "Part has less than one complete 30-second epoch of verified EEG."})
            continue
        data = raw.get_data(picks=list(names), units="uV", stop=samples).astype(np.float32)
        for index, name in enumerate(names):
            chunks.setdefault(name, []).append(data[index])
        spans.append({"session_id": session_id, "compressed_start_s": round(cursor, 6), "duration_s": round(samples / part_sf, 6)})
        cursor += samples / part_sf

    def scorer_result(status: str, *, error: str | None = None, staged: dict[str, Any] | None = None, rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        rows = rows or []
        staged_rows = [row for row in rows if row["stage"] != ARTIFACT_STAGE]
        confidences = [float(row["confidence"]) for row in staged_rows if row["confidence"] is not None]
        low = sum(1 for value in confidences if value < 0.5)
        artifacts = len(rows) - len(staged_rows)
        stage_counts: dict[str, int] = {}
        for row in rows:
            stage_counts[row["stage"]] = stage_counts.get(row["stage"], 0) + 1
        description = (staged or {}).get("input") or {}
        result = build_scorer_result(
            scorer=SCORER_NAME,
            scorer_version=str((staged or {}).get("scorer_version") or "unknown"),
            scorer_kind="baseline",
            started_at=started_at,
            status=status,
            finished_at=utc_now_iso(),
            error=error,
            session_dir=night_dir,
            channels=list(reference[1]) if reference else [],
            primary_channel=description.get("eeg_derivation"),
            epoch_s=_EPOCH_S,
            epoch_count=len(rows),
            stage_counts=stage_counts,
            confidence={
                "mean": _mean(confidences),
                "median": float(np.median(confidences)) if confidences else None,
                "low_confidence_epochs": low,
                "epoch_count": len(staged_rows),
            },
            quality_flags={
                "low_confidence_epoch_count": low,
                "review_needed_epoch_count": low + artifacts,
                "artifact_epoch_count": artifacts,
                "contact_or_impedance_verified": False,
            },
            notes=[
                RESEARCH_ONLY_DISCLAIMER,
                "YASA was trained on clinical PSG montages; Muse frontal and temporal electrodes only approximate them, and REM is likely underestimated.",
                "Inter-part gaps are removed for scoring, so YASA's time-of-night features see compressed time rather than true clock time.",
                "Artifact epochs are left unscored but still contribute to neighboring epochs' rolling features.",
            ],
        )
        result["input"].update(description)
        result["parts"] = spans
        result["errors"] = errors
        return result

    if not spans or reference is None:
        return scorer_result("not_applicable", error="No recovered EEG was available for whole-night scoring.")
    channels_uv = {name: np.concatenate(values) for name, values in chunks.items()}
    chunks.clear()
    try:
        staged = stage_continuous_muse_eeg(channels_uv, reference[0], eeg=eeg)
    except Exception as exc:
        return scorer_result("failed", error=str(exc))
    rows = staged["rows"]
    if staged["status"] != "done":
        return scorer_result(str(staged["status"]), staged=staged)
    hypnogram_file = night_dir / "night_yasa_hypnogram.csv"
    with tempfile.NamedTemporaryFile("w", dir=night_dir, delete=False, newline="", encoding="utf-8", suffix=".tmp") as handle:
        writer = csv.writer(handle)
        writer.writerow(["onset", "duration", "stage", "confidence"])
        for row in rows:
            writer.writerow([row["onset_s"], row["duration_s"], row["stage"], "" if row["confidence"] is None else row["confidence"]])
        temporary = Path(handle.name)
    temporary.replace(hypnogram_file)
    result = scorer_result("done", staged=staged, rows=rows)
    result["hypnogram_csv"] = str(hypnogram_file)
    result["outputs"] = {"night_yasa_hypnogram_csv": str(hypnogram_file)}
    result["hypnogram_rows"] = _map_whole_night(rows, parts, spans)
    return result


def _map_hypnogram(rows: list[dict[str, Any]], intervals: list[dict[str, Any]], session_id: str) -> tuple[list[dict[str, Any]], float]:
    mapped: list[dict[str, Any]] = []
    scored = 0.0
    cumulative = 0.0
    for interval in intervals:
        interval["compressed_start_s"] = cumulative
        cumulative += float(interval["duration_s"])
        interval["compressed_end_s"] = cumulative
    for row in rows:
        start = float(row["onset_s"])
        end = start + float(row["duration_s"])
        overlaps: list[tuple[dict[str, Any], float, float]] = []
        for interval in intervals:
            overlap_start = max(start, float(interval["compressed_start_s"]))
            overlap_end = min(end, float(interval["compressed_end_s"]))
            if overlap_end > overlap_start:
                wall_start = float(interval["wall_start_s"]) + overlap_start - float(interval["compressed_start_s"])
                overlaps.append((interval, wall_start, overlap_end - overlap_start))
        if not overlaps:
            continue
        covered = sum(item[2] for item in overlaps)
        # YASA/EDF can pad a final record to a whole epoch. Do not turn that
        # synthetic tail into a sleep stage. Internal gaps are different: the
        # epoch is fully represented by captured spans, so retain it and mark
        # the missing wall time as uncertain below.
        if covered + _TIMELINE_GAP_TOLERANCE_S < float(row["duration_s"]) and len(overlaps) == 1:
            continue
        scored += covered
        first = overlaps[0]
        internal_gap = sum(
            max(0.0, float(current[1]) - (float(previous[1]) + float(previous[2])))
            if float(current[1]) - (float(previous[1]) + float(previous[2])) > _TIMELINE_GAP_TOLERANCE_S
            else 0.0
            for previous, current in zip(overlaps, overlaps[1:])
        )
        gap_seconds = max(0.0, float(row["duration_s"]) - covered) + internal_gap
        mapped.append({
            "part_session_id": first[0].get("part_session_id") or session_id,
            "onset_s": round(first[1], 6),
            "duration_s": round(float(row["duration_s"]), 6),
            "covered_duration_s": round(covered, 6),
            "stage": row.get("stage") or UNSCORED_STAGE,
            "confidence": row.get("confidence"),
            "uncertain": bool(gap_seconds > _TIMELINE_GAP_TOLERANCE_S),
            "gap_seconds": round(gap_seconds, 6),
            "wall_spans": [
                {"onset_s": round(item[1], 6), "duration_s": round(item[2], 6)}
                for item in overlaps
            ],
        })
    return mapped, scored


def _aggregate_summary(parts: list[dict[str, Any]], rows: list[dict[str, Any]], gaps: list[dict[str, Any]]) -> dict[str, Any]:
    captured = sum(_number(part.get("captured_duration_s"), 0.0) for part in parts)
    scored = sum(_number(part.get("scored_duration_s"), 0.0) for part in parts)
    gap_seconds = sum(_number(gap.get("duration_s"), 0.0) for gap in gaps)
    wall_start = min((_number(part.get("wall_start_s"), 0.0) for part in parts), default=0.0)
    wall_end = max((_number(part.get("wall_end_s"), 0.0) for part in parts), default=0.0)
    stage_counts: dict[str, int] = {}
    for row in rows:
        stage = str(row.get("stage") or UNSCORED_STAGE)
        stage_counts[stage] = stage_counts.get(stage, 0) + 1
    stage_seconds: dict[str, float] = {}
    for row in rows:
        stage = str(row.get("stage") or UNSCORED_STAGE)
        stage_seconds[stage] = stage_seconds.get(stage, 0.0) + _number(
            row.get("covered_duration_s"), _number(row.get("duration_s"), 0.0)
        )
    stage_minutes = {stage: round(seconds / 60, 3) for stage, seconds in stage_seconds.items()}
    return {
        "part_count": len(parts),
        "successful_part_count": sum(1 for part in parts if part.get("status") == "done"),
        "failed_or_unrecoverable_part_count": sum(1 for part in parts if part.get("status") in {"failed", "unrecoverable", "missing_capture"}),
        "excluded_part_count": sum(1 for part in parts if part.get("status") == "excluded"),
        "unscored_part_count": sum(1 for part in parts if part.get("status") == "unscored"),
        "captured_duration_s": round(captured, 3),
        "scored_duration_s": round(scored, 3),
        "unscored_recorded_duration_s": round(max(0.0, captured - scored), 3),
        "gap_duration_s": round(gap_seconds, 3),
        "unscored_duration_s": round(max(0.0, captured - scored + gap_seconds), 3),
        "covered_wall_duration_s": round(captured + gap_seconds, 3),
        "wall_start_s": round(wall_start, 3),
        "wall_end_s": round(wall_end, 3),
        "wall_duration_s": round(max(0.0, wall_end - wall_start), 3),
        "estimated_stage_counts": stage_counts,
        "estimated_stage_minutes": stage_minutes,
        "hypnogram_epoch_count": len(rows),
        "uncertain_epoch_count": sum(1 for row in rows if row.get("uncertain")),
        "research_only": True,
    }


def _part_quality(snapshot_path: Path) -> dict[str, Any]:
    """Recorder-side waveform quality for a snapshot; stage statistics are added by the mapping."""

    quality = _read_json(snapshot_path / "signal_quality.json").get("overall")
    return {
        "signal_quality": quality.get("quality") if isinstance(quality, dict) else "unavailable",
        "signal_quality_score": quality.get("score") if isinstance(quality, dict) else None,
    }


def _aggregate_quality(parts: list[dict[str, Any]], rows: list[dict[str, Any]]) -> dict[str, Any]:
    scores = [_number((part.get("quality") or {}).get("signal_quality_score"), math.nan) for part in parts if isinstance(part.get("quality"), dict)]
    confidences = [_number(row.get("confidence"), math.nan) for row in rows]
    return {
        "signal_quality_score_mean": _mean(scores),
        "stage_confidence_mean": _mean(confidences),
        "review_recommended": not rows or any(row.get("uncertain") for row in rows) or any(part.get("status") != "done" for part in parts),
        "basis": "available waveform quality and scorer confidence; no impedance or clinical PSG verification",
    }


def _append_window_edge_gaps(ordered_parts: list[dict[str, Any]], gaps: list[dict[str, Any]], window_end: float | None) -> None:
    """Add the unrecorded edges of the requested night window around valid part coverage."""

    if not ordered_parts:
        return
    first_start = float(ordered_parts[0].get("wall_start_s") or 0)
    last_end = float(ordered_parts[-1].get("wall_end_s") or 0)
    if first_start > _TIMELINE_GAP_TOLERANCE_S:
        gaps.append({"part_session_id": None, "onset_s": 0.0, "duration_s": round(first_start, 6), "reason": "before_first_capture"})
    if window_end is not None and window_end > last_end + _TIMELINE_GAP_TOLERANCE_S:
        gaps.append({"part_session_id": None, "onset_s": round(last_end, 6), "duration_s": round(window_end - last_end, 6), "reason": "after_last_capture"})


def _append_union_gaps(parts: list[dict[str, Any]], gaps: list[dict[str, Any]]) -> None:
    """Add inter-part gaps from the union of valid part coverage.

    Excluded, empty, and cache-only descriptors have no wall span and are
    filtered by callers. Overlapping valid spans are merged before gaps are
    emitted so duplicate membership cannot manufacture extra missing time.
    """

    spans = sorted(
        (
            float(part["wall_start_s"]),
            float(part["wall_end_s"]),
            str(part.get("session_id") or ""),
        )
        for part in parts
        if part.get("wall_start_s") is not None and part.get("wall_end_s") is not None
    )
    if not spans:
        return
    coverage_start, coverage_end, _ = spans[0]
    for start, end, session_id in spans[1:]:
        if start > coverage_end + _TIMELINE_GAP_TOLERANCE_S:
            gaps.append(
                {
                    "part_session_id": session_id,
                    "onset_s": round(coverage_end, 6),
                    "duration_s": round(start - coverage_end, 6),
                    "reason": "inter_part_gap",
                }
            )
            coverage_end = end
        elif end > coverage_end:
            coverage_end = end


def _available_channels(parts: list[dict[str, Any]], *, eeg: str) -> dict[str, Any]:
    eeg_names = list(CHANNEL_NAMES_4)
    if eeg and eeg.lower() != "auto" and eeg not in eeg_names:
        eeg_names.append(eeg)
    imu = False
    ppg = False
    for part in parts:
        metadata = _read_json(_part_path(part) / "metadata.json")
        channel_map = metadata.get("channel_map") if isinstance(metadata.get("channel_map"), dict) else {}
        for stream in channel_map.values() if isinstance(channel_map, dict) else []:
            if not isinstance(stream, dict):
                continue
            imu = imu or bool(stream.get("accel_channels") or stream.get("gyro_channels"))
            ppg = ppg or bool(stream.get("ppg_channels") or stream.get("optical_channels"))
        imu = imu or (_part_path(part) / "brainflow_imu.csv.gz").is_file()
        ppg = ppg or (_part_path(part) / "brainflow_ancillary.csv.gz").is_file()
    eeg_available = any(_number(part.get("captured_duration_s"), 0.0) > 0 for part in parts)
    return {"eeg": {"requested": eeg, "channels": eeg_names, "available": eeg_available}, "imu": {"available": imu}, "ppg": {"available": ppg}, "clinical_psg_sensors": {"available": False, "absent": list(_ABSENT_PSG_SENSORS)}}


def _write_report(path: Path, result: dict[str, Any]) -> None:
    _write_text_atomic(path, render_night_report(result))


def _resolve_parts(store: Any, part_ids: list[str], raw_parts: Any) -> list[dict[str, Any]]:
    source_parts = raw_parts if isinstance(raw_parts, list) else []
    by_id = {str(item.get("id") or item.get("session_id")): dict(item) for item in source_parts if isinstance(item, dict)}
    parts: list[dict[str, Any]] = []
    for part_id in part_ids:
        item = by_id.get(part_id)
        if item is None:
            try:
                item = store.get_session(part_id)
            except Exception:
                item = None
        if item is None:
            item = {"id": part_id, "status": "unknown"}
        if isinstance(item, dict):
            item.setdefault("id", part_id)
            parts.append(item)
    return parts


def _part_path(part: dict[str, Any]) -> Path:
    value = part.get("output_dir") or part.get("outputDir") or part.get("source_session_dir")
    return Path(str(value)).expanduser() if value else Path(str(part.get("id") or part.get("session_id")))


def _part_started(part: dict[str, Any]) -> datetime | None:
    return _parse_time(part.get("started_at") or part.get("startedAt") or part.get("started_at_iso"))


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _seconds_between(start: datetime | None, end: datetime | None) -> float:
    if not start or not end:
        return 0.0
    return max(0.0, (end - start).total_seconds())


def _night_directory(store: Any, night_id: str) -> Path:
    base = Path(store.base_dir).expanduser().resolve()
    relative = Path(str(night_id))
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("night_id must identify a child directory of the recordings root")
    return base / relative


def _night_status(parts: list[dict[str, Any]]) -> str:
    if any(part.get("status") == "done" for part in parts):
        return "partial" if any(part.get("status") != "done" for part in parts) else "done"
    return "failed"


def _progress(callback: ProgressCallback | None, completed: int, total: int, message: str) -> None:
    if callback is not None:
        callback(int(completed), int(total), message)


def _failed_result(
    night_id: str,
    started_at: str,
    error: str,
    *,
    part_session_ids: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "analysis": "night_analysis",
        "status": "failed",
        "night_id": night_id,
        "part_session_ids": list(part_session_ids or []),
        "started_at": started_at,
        "finished_at": utc_now_iso(),
        "parts": [],
        "summary": {},
        "errors": [{"stage": "night", "error": error}],
        "outputs": {},
    }


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _attach_current_aisleep(result: dict[str, Any], path: Path) -> None:
    """Attach an AISleep experiment only when its membership is still exact.

    AISleep is an optional, separately prepared experiment.  A logical-night
    merge can add or exclude parts after that experiment was prepared, so an
    old attachment must not survive cache regeneration.  The adapter writes
    the ordered member list as provenance; missing provenance is treated as
    stale rather than guessed current.
    """

    result.pop("aisleep_experiment", None)
    payload = _read_json(path)
    if not payload:
        return
    expected = [str(item) for item in (result.get("part_session_ids") or [])]
    attached = payload.get("part_session_ids")
    if not isinstance(attached, list) or [str(item) for item in attached] != expected:
        return
    attached_night = payload.get("night_id")
    if attached_night is not None and str(attached_night) != str(result.get("night_id") or ""):
        return
    result["aisleep_experiment"] = payload


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    _write_text_atomic(path, json.dumps(catalog_json(payload, path), indent=2, sort_keys=True, default=str))


def _write_text_atomic(path: Path, text: str) -> None:
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _first_number(row: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = _number(row.get(key), math.nan)
        if math.isfinite(value):
            return value
    return None


def _number(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def _mean(values: Iterable[float]) -> float | None:
    usable = [float(value) for value in values if math.isfinite(float(value))]
    return round(sum(usable) / len(usable), 4) if usable else None
