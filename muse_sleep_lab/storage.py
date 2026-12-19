"""SQLite catalog and filesystem contracts for Muse Sleep Lab."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import RLock
from typing import Any, Generator, cast
from urllib.parse import quote

from .paths import relativize_tree, resolve_path_fields, resolve_stored_path, resolve_tree, stored_path
from .session_metadata import write_json_atomically
from .timeutils import utc_now_iso

SCHEMA_VERSION = 3


@contextmanager
def _exclusive_file_lock(path: Path) -> Generator[None, None, None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

SESSION_STATE_STARTING = "starting"
SESSION_STATE_RECORDING = "recording"
SESSION_STATE_STOPPING = "stopping"
SESSION_STATE_ASSEMBLING = "assembling"
SESSION_STATE_FINISHED = "finished"
SESSION_STATE_PARTIAL = "partial"
SESSION_STATE_FAILED = "failed"

SESSION_STATES = frozenset(
    {
        SESSION_STATE_STARTING,
        SESSION_STATE_RECORDING,
        SESSION_STATE_STOPPING,
        SESSION_STATE_ASSEMBLING,
        SESSION_STATE_FINISHED,
        SESSION_STATE_PARTIAL,
        SESSION_STATE_FAILED,
    }
)
ACTIVE_SESSION_STATES = frozenset(
    {
        SESSION_STATE_STARTING,
        SESSION_STATE_RECORDING,
        SESSION_STATE_STOPPING,
        SESSION_STATE_ASSEMBLING,
    }
)
TERMINAL_SESSION_STATES = frozenset({SESSION_STATE_FINISHED, SESSION_STATE_PARTIAL, SESSION_STATE_FAILED})
ANALYSIS_BLOCKED_SESSION_STATES = frozenset(
    {
        SESSION_STATE_STARTING,
        SESSION_STATE_RECORDING,
        SESSION_STATE_STOPPING,
        SESSION_STATE_ASSEMBLING,
        SESSION_STATE_PARTIAL,
        SESSION_STATE_FAILED,
    }
)
SESSION_MUTABLE_FIELDS = frozenset(
    {
        "label",
        "board",
        "board_id",
        "preset",
        "status",
        "requested_duration_s",
        "actual_duration_s",
        "started_at",
        "stopped_at",
        "stopped_early",
        "error",
    }
)

SESSION_STATE_TRANSITIONS: dict[str, frozenset[str]] = {
    SESSION_STATE_STARTING: frozenset({SESSION_STATE_RECORDING, SESSION_STATE_STOPPING, SESSION_STATE_FAILED}),
    SESSION_STATE_RECORDING: frozenset(
        {SESSION_STATE_STOPPING, SESSION_STATE_ASSEMBLING, SESSION_STATE_FINISHED, SESSION_STATE_PARTIAL, SESSION_STATE_FAILED}
    ),
    SESSION_STATE_STOPPING: frozenset({SESSION_STATE_ASSEMBLING, SESSION_STATE_FINISHED, SESSION_STATE_PARTIAL, SESSION_STATE_FAILED}),
    SESSION_STATE_ASSEMBLING: frozenset({SESSION_STATE_FINISHED, SESSION_STATE_PARTIAL, SESSION_STATE_FAILED}),
    SESSION_STATE_PARTIAL: frozenset({SESSION_STATE_ASSEMBLING, SESSION_STATE_FINISHED, SESSION_STATE_FAILED}),
    # Reconciliation may downgrade a nominally finished session when required artifacts are missing.
    SESSION_STATE_FINISHED: frozenset({SESSION_STATE_FAILED}),
    SESSION_STATE_FAILED: frozenset(),
}

KNOWN_SESSION_ARTIFACTS: dict[str, str] = {
    "metadata": "metadata.json",
    "brainflow_eeg_csv": "brainflow_eeg.csv.gz",
    "brainflow_imu_csv": "brainflow_imu.csv.gz",
    "brainflow_ancillary_csv": "brainflow_ancillary.csv.gz",
    "eeg_edf": "eeg.edf",
    "signal_quality_json": "signal_quality.json",
}


def _numeric_or_none(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _numeric_or_zero(value: Any) -> float:
    return _numeric_or_none(value) or 0.0


def _verified_capture_duration_s(session: dict[str, Any]) -> float:
    """Return EEG-backed duration, avoiding wall-clock inflation from failed parts."""

    output_dir = session.get("output_dir")
    if isinstance(output_dir, str):
        try:
            metadata = json.loads((Path(output_dir) / "metadata.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            metadata = {}
        if isinstance(metadata, dict):
            capture_summary = metadata.get("capture_summary")
            if isinstance(capture_summary, dict):
                verified = _numeric_or_none(capture_summary.get("eeg_capture_duration_s"))
                if verified is not None:
                    return verified
    if str(session.get("status") or "").lower() == SESSION_STATE_FINISHED:
        return _numeric_or_zero(session.get("actual_duration_s"))
    return 0.0


def _iso_duration_seconds(started_at: str | None, stopped_at: str | None) -> float | None:
    if not started_at or not stopped_at:
        return None
    try:
        started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        stopped = datetime.fromisoformat(stopped_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    return max(0.0, stopped.timestamp() - started.timestamp())


@dataclass(frozen=True)
class Artifact:
    kind: str
    path: str
    metadata: dict[str, Any] | None = None


def validate_session_state(status: str) -> str:
    normalized = str(status or "").strip().lower()
    if normalized not in SESSION_STATES:
        allowed = ", ".join(sorted(SESSION_STATES))
        raise ValueError(f"Unknown session status {status!r}; expected one of: {allowed}.")
    return normalized


def validate_session_transition(current: str, next_status: str) -> str:
    current_status = validate_session_state(current)
    normalized_next = validate_session_state(next_status)
    if normalized_next == current_status:
        return normalized_next
    allowed = SESSION_STATE_TRANSITIONS[current_status]
    if normalized_next not in allowed:
        raise ValueError(f"Invalid session status transition {current_status!r} -> {normalized_next!r}.")
    return normalized_next



def _ensure_private_directory(path: Path) -> None:
    """Create or tighten a directory that can contain sensitive sleep data."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)


class LabStore:
    def __init__(self, base_dir: Path | str) -> None:
        # Resolve once so recorder subprocesses launched from an installed
        # package keep writing to the caller's requested data directory rather
        # than to the package's site-packages directory.
        self.base_dir = Path(base_dir).expanduser().resolve()
        _ensure_private_directory(self.base_dir)
        self.db_path = self.base_dir / "muse_sleep_lab.sqlite3"
        self._manifest_lock = RLock()
        self._manifest_lock_path = self.base_dir / ".manifest.lock"
        self._init_db()
        os.chmod(self.db_path, 0o600)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_db(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.executescript(
                """
                PRAGMA foreign_keys = ON;
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    board TEXT NOT NULL,
                    board_id INTEGER,
                    preset TEXT,
                    status TEXT NOT NULL,
                    output_dir TEXT NOT NULL,
                    manifest_path TEXT NOT NULL,
                    requested_duration_s REAL,
                    actual_duration_s REAL,
                    started_at TEXT,
                    stopped_at TEXT,
                    stopped_early INTEGER DEFAULT 0,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    artifact_revision INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS artifacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    path TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS night_memberships (
                    session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
                    night_id TEXT NOT NULL REFERENCES sessions(id),
                    created_at TEXT NOT NULL,
                    analysis_exclusion_reason TEXT
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    session_id TEXT REFERENCES sessions(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    lane TEXT NOT NULL,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL,
                    progress REAL NOT NULL DEFAULT 0,
                    message TEXT,
                    result_json TEXT NOT NULL DEFAULT '{}',
                    error TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS analysis_runs (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    scorer TEXT NOT NULL,
                    status TEXT NOT NULL,
                    outputs_json TEXT NOT NULL DEFAULT '{}',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    error TEXT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT
                );
                """
            )
            session_columns = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(sessions)").fetchall()
            }
            if "artifact_revision" not in session_columns:
                conn.execute(
                    "ALTER TABLE sessions ADD COLUMN artifact_revision INTEGER NOT NULL DEFAULT 0"
                )
            membership_columns = {
                str(row[1]) for row in conn.execute("PRAGMA table_info(night_memberships)").fetchall()
            }
            if "analysis_exclusion_reason" not in membership_columns:
                conn.execute("ALTER TABLE night_memberships ADD COLUMN analysis_exclusion_reason TEXT")
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def create_session(
        self,
        *,
        session_id: str,
        label: str,
        board: str,
        board_id: int | None,
        preset: str | None,
        output_dir: Path,
        requested_duration_s: float | None,
        started_at: str | None,
        status: str = SESSION_STATE_STARTING,
    ) -> None:
        now = utc_now_iso()
        status = validate_session_state(status)
        manifest_path = output_dir / "manifest.json"
        _ensure_private_directory(output_dir)
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO sessions(
                    id, label, board, board_id, preset, status, output_dir, manifest_path,
                    requested_duration_s, started_at, created_at, updated_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    label,
                    board,
                    board_id,
                    preset,
                    status,
                    self.stored_path(output_dir),
                    self.stored_path(manifest_path),
                    requested_duration_s,
                    started_at,
                    now,
                    now,
                ),
            )
        self.write_manifest(session_id, {"events": [{"at": now, "event": "session_created"}]})

    def update_session(self, session_id: str, **fields: Any) -> None:
        if not fields:
            return
        unknown_fields = sorted(set(fields) - SESSION_MUTABLE_FIELDS)
        if unknown_fields:
            raise ValueError(f"Unknown mutable session fields: {', '.join(unknown_fields)}")

        updated = False
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row is None:
                return
            if "status" in fields:
                next_status = validate_session_state(str(fields["status"]))
                fields["status"] = validate_session_transition(str(row["status"] or ""), next_status)
            fields["updated_at"] = utc_now_iso()
            assignments = ", ".join(f"{key}=?" for key in fields)
            values = list(fields.values()) + [session_id]
            conn.execute(f"UPDATE sessions SET {assignments} WHERE id=?", values)
            updated = True
        if updated:
            self.write_manifest(session_id)

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row is None:
                return None
            session = self._session_row(row)
            artifacts = conn.execute(
                "SELECT id, kind, path, metadata_json, created_at FROM artifacts WHERE session_id=? ORDER BY id",
                (session_id,),
            ).fetchall()
            jobs = conn.execute(
                "SELECT * FROM jobs WHERE session_id=? ORDER BY created_at DESC",
                (session_id,),
            ).fetchall()
        session["artifacts"] = [self._decode_artifact(row) for row in artifacts]
        session["jobs"] = [self._decode_job(row) for row in jobs]
        for job in session["jobs"]:
            if job.get("kind") != "recording":
                continue
            progress = job.get("recording_progress")
            if isinstance(progress, dict):
                session["recording_progress"] = progress
                session["recordingProgress"] = progress
                sample_count = progress.get("latest_sample_count")
                if sample_count is not None:
                    session["sample_count"] = sample_count
                    session["sampleCount"] = sample_count
                break
        return session

    def get_artifact(self, session_id: str, artifact_id: int) -> dict[str, Any] | None:
        """Look up an artifact only when it belongs to the requested session."""

        with self.connect() as conn:
            row = conn.execute(
                "SELECT id, kind, path, metadata_json, created_at FROM artifacts WHERE session_id=? AND id=?",
                (session_id, artifact_id),
            ).fetchone()
        return self._decode_artifact(row) if row is not None else None

    def list_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        return self._list_sessions(limit)

    def _list_sessions(self, limit: int | None = 50) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if limit is None:
                rows = conn.execute("SELECT * FROM sessions ORDER BY created_at DESC").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM sessions ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        sessions = [self._session_row(row) for row in rows]
        self._attach_recording_progress(sessions)
        return sessions

    def list_sessions_with_logical_nights(self, limit: int = 50) -> dict[str, list[dict[str, Any]]]:
        sessions = self._list_sessions(limit)
        all_sessions = self._list_sessions(None)
        nights = self._logical_nights_from_sessions(all_sessions)
        parts_by_id = {
            part_id: night
            for night in nights
            for part_id in cast(list[str], night.get("part_session_ids") or [])
        }
        enriched: list[dict[str, Any]] = []
        for session in sessions:
            night = parts_by_id.get(str(session["id"]))
            item = dict(session)
            if night is not None:
                item["logical_night_id"] = night["id"]
                item["logicalNightId"] = night["id"]
                item["logical_part_session_ids"] = night["part_session_ids"]
                item["logicalPartSessionIds"] = night["part_session_ids"]
                item["logical_part_count"] = night["part_count"]
                item["logicalPartCount"] = night["part_count"]
                item["logical_report_session_id"] = night["report_session_id"]
                item["logicalReportSessionId"] = night["report_session_id"]
            enriched.append(item)
        return {"sessions": enriched, "nights": nights[:limit]}

    def list_logical_nights(self, limit: int = 50) -> list[dict[str, Any]]:
        return self._logical_nights_from_sessions(self._list_sessions(None))[:limit]

    def get_logical_night(self, night_id: str) -> dict[str, Any] | None:
        for night in self._logical_nights_from_sessions(self._list_sessions(None)):
            if night.get("id") == night_id:
                return night
        return None

    def merge_logical_nights(self, night_id: str, other_night_ids: list[str]) -> dict[str, Any]:
        """Explicitly combine stopped recording chains without changing capture evidence."""
        requested = list(dict.fromkeys([night_id, *other_night_ids]))
        if len(requested) < 2:
            raise ValueError("Choose at least two nights to combine.")
        nights_by_id = {str(night["id"]): night for night in self.list_logical_nights(limit=1_000_000)}
        selected = []
        for selected_id in requested:
            if selected_id not in nights_by_id:
                raise KeyError(f"Unknown night: {selected_id}")
            selected.append(nights_by_id[selected_id])
        if len({(night.get("board"), night.get("preset")) for night in selected}) != 1:
            raise ValueError("Only nights with the same board and preset can be combined.")
        part_ids = list(dict.fromkeys(part for night in selected for part in night["part_session_ids"]))
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for part_id in part_ids:
                row = conn.execute("SELECT status FROM sessions WHERE id=?", (part_id,)).fetchone()
                if row is None or row["status"] in ACTIVE_SESSION_STATES:
                    raise ValueError("End recording before combining nights.")
            for part_id in part_ids:
                conn.execute(
                    "INSERT INTO night_memberships(session_id,night_id,created_at) VALUES(?,?,?) "
                    "ON CONFLICT(session_id) DO UPDATE SET night_id=excluded.night_id",
                    (part_id, night_id, utc_now_iso()),
                )
        merged = self.get_logical_night(night_id)
        if merged is None:
            raise RuntimeError("Combined night could not be loaded.")
        return merged

    def set_night_membership_exclusion(self, session_id: str, reason: str | None) -> None:
        """Mark one retained raw part as excluded from aggregate analysis."""

        normalized = str(reason).strip() if reason is not None else None
        if normalized == "":
            normalized = None
        with self.connect() as conn:
            row = conn.execute(
                "SELECT session_id FROM night_memberships WHERE session_id=?",
                (session_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Session is not an explicit night member: {session_id}")
            conn.execute(
                "UPDATE night_memberships SET analysis_exclusion_reason=? WHERE session_id=?",
                (normalized, session_id),
            )

    def _logical_nights_from_sessions(self, sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        sessions_by_id = {str(session["id"]): session for session in sessions}
        restart_events = self._restart_events_for_sessions(set(sessions_by_id))
        edges = {
            source_id: str(event["restarted_as"])
            for source_id, event in restart_events.items()
            if isinstance(event.get("restarted_as"), str)
        }
        incoming = {target for target in edges.values() if target in sessions_by_id}
        roots = [
            str(session["id"])
            for session in sessions
            if str(session["id"]) not in incoming
        ]
        seen: set[str] = set()
        nights: list[dict[str, Any]] = []
        for root in roots:
            if root in seen:
                continue
            chain: list[str] = []
            current = root
            while current in sessions_by_id and current not in chain:
                chain.append(current)
                seen.add(current)
                next_id = edges.get(current)
                if not next_id or next_id not in sessions_by_id:
                    break
                current = next_id
            nights.append(self._logical_night_summary(chain, sessions_by_id, restart_events))
        for session_id in sessions_by_id:
            if session_id not in seen:
                nights.append(self._logical_night_summary([session_id], sessions_by_id, restart_events))
        with self.connect() as conn:
            memberships = {
                str(row["session_id"]): {
                    "night_id": str(row["night_id"]),
                    "analysis_exclusion_reason": row["analysis_exclusion_reason"],
                }
                for row in conn.execute("SELECT session_id,night_id,analysis_exclusion_reason FROM night_memberships")
            }
        combined: dict[str, list[str]] = {}
        exclusions: dict[str, dict[str, str]] = {}
        remaining = []
        for night in nights:
            targets = {memberships[part_id]["night_id"] for part_id in night["part_session_ids"] if part_id in memberships}
            if targets:
                target = sorted(targets)[0]
                combined.setdefault(target, []).extend(night["part_session_ids"])
                for part_id in night["part_session_ids"]:
                    membership = memberships.get(part_id)
                    reason = membership.get("analysis_exclusion_reason") if membership else None
                    if reason:
                        exclusions.setdefault(target, {})[part_id] = str(reason)
            else:
                remaining.append(night)
        for target, part_ids in combined.items():
            ordered = sorted(set(part_ids), key=lambda part_id: str(sessions_by_id[part_id].get("started_at") or ""))
            summary = self._logical_night_summary(ordered, sessions_by_id, restart_events, exclusions.get(target))
            summary.update({"id": target, "report_url": f"/api/nights/{quote(target, safe='')}/report", "reportUrl": f"/api/nights/{quote(target, safe='')}/report", "membership_source": "explicit"})
            remaining.append(summary)
        nights = remaining
        nights.sort(key=lambda night: str(night.get("started_at") or night.get("created_at") or ""), reverse=True)
        return nights

    def _attach_recording_progress(self, sessions: list[dict[str, Any]]) -> None:
        session_ids = [str(session.get("id")) for session in sessions if session.get("id")]
        if not session_ids:
            return
        placeholders = ", ".join("?" for _ in session_ids)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT session_id, result_json, updated_at
                FROM jobs
                WHERE kind='recording' AND session_id IN ({placeholders})
                ORDER BY updated_at DESC
                """,
                session_ids,
            ).fetchall()
        by_session: dict[str, dict[str, Any]] = {}
        for row in rows:
            session_id = str(row["session_id"])
            if session_id in by_session:
                continue
            try:
                result = json.loads(str(row["result_json"] or "{}"))
            except json.JSONDecodeError:
                continue
            progress = self._recording_progress_from_result(result)
            if progress:
                by_session[session_id] = progress
        for session in sessions:
            progress = by_session.get(str(session.get("id")))
            if not progress:
                continue
            session["recording_progress"] = progress
            session["recordingProgress"] = progress
            sample_count = progress.get("latest_sample_count")
            if sample_count is not None:
                session["sample_count"] = sample_count
                session["sampleCount"] = sample_count

    def _restart_edges_for_sessions(self, session_ids: set[str]) -> dict[str, str]:
        return {
            source_id: str(event["restarted_as"])
            for source_id, event in self._restart_events_for_sessions(session_ids).items()
            if isinstance(event.get("restarted_as"), str)
        }

    def _restart_events_for_sessions(self, session_ids: set[str]) -> dict[str, dict[str, Any]]:
        if not session_ids:
            return {}
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, result_json, error, updated_at, finished_at
                FROM jobs
                WHERE kind='recording'
                """
            ).fetchall()
        events: dict[str, dict[str, Any]] = {}
        for row in rows:
            job_id = str(row["id"])
            if not job_id.endswith(":record"):
                continue
            source_id = job_id[: -len(":record")]
            if source_id not in session_ids:
                continue
            try:
                result = self._resolve_job_result(json.loads(str(row["result_json"] or "{}")))
            except json.JSONDecodeError:
                continue
            target_id = result.get("restarted_as") if isinstance(result, dict) else None
            if isinstance(target_id, str) and target_id in session_ids and target_id != source_id:
                event = {
                    "session_id": source_id,
                    "sessionId": source_id,
                    "restarted_as": target_id,
                    "restartedAs": target_id,
                    "reason": str(row["error"] or "") or None,
                    "at": row["finished_at"] or row["updated_at"],
                }
                timing = result.get("timing")
                if isinstance(timing, dict):
                    event["timing"] = timing
                capture_chain_file = result.get("capture_chain_file")
                if isinstance(capture_chain_file, str):
                    event["capture_chain_file"] = capture_chain_file
                    event["captureChainFile"] = capture_chain_file
                child_returncode = result.get("child_returncode")
                if isinstance(child_returncode, int):
                    event["child_returncode"] = child_returncode
                    event["childReturncode"] = child_returncode
                events[source_id] = event
        return events

    @staticmethod
    def _logical_night_summary(
        chain: list[str],
        sessions_by_id: dict[str, dict[str, Any]],
        restart_events_by_source: dict[str, dict[str, Any]] | None = None,
        analysis_exclusions: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        restart_events_by_source = restart_events_by_source or {}
        analysis_exclusions = analysis_exclusions or {}
        parts = [sessions_by_id[session_id] for session_id in chain]
        first = parts[0]
        last = parts[-1]
        started_at = min((str(part.get("started_at") or part.get("created_at") or "") for part in parts), default="")
        stopped_candidates = [str(part.get("stopped_at") or "") for part in parts if part.get("stopped_at")]
        stopped_at = max(stopped_candidates) if stopped_candidates else None
        wall_recorded_duration_s = sum(_numeric_or_zero(part.get("actual_duration_s")) for part in parts)
        recorded_duration_s = sum(
            _verified_capture_duration_s(part)
            for part in parts
            if str(part.get("id")) not in analysis_exclusions
        )
        requested_duration_s = _numeric_or_none(first.get("requested_duration_s"))
        wall_clock_duration_s = _iso_duration_seconds(started_at, stopped_at) if stopped_at else None
        failed_parts = [part for part in parts if str(part.get("status") or "").lower() == "failed"]
        active_part = next((part for part in reversed(parts) if str(part.get("status") or "").lower() in ACTIVE_SESSION_STATES), None)
        status = str(active_part.get("status")) if active_part is not None else str(last.get("status") or "unknown")
        if len(parts) > 1 and status == "finished" and failed_parts:
            status = "fragmented"
        report_session_id = str(last["id"])
        part_summaries = []
        for part in parts:
            part_summary = dict(part)
            part_id = str(part_summary["id"])
            part_summary["verified_recorded_duration_s"] = _verified_capture_duration_s(part)
            part_summary["verifiedRecordedDurationSeconds"] = part_summary["verified_recorded_duration_s"]
            exclusion_reason = analysis_exclusions.get(part_id)
            part_summary["analysis_exclusion_reason"] = exclusion_reason
            part_summary["analysisExclusionReason"] = exclusion_reason
            restart_event = restart_events_by_source.get(part_id)
            if restart_event is not None:
                part_summary["restart_event"] = restart_event
                part_summary["restartEvent"] = restart_event
                part_summary["restarted_as"] = restart_event.get("restarted_as")
                part_summary["restartedAs"] = restart_event.get("restarted_as")
            part_summaries.append(part_summary)
        restart_events = [restart_events_by_source[part_id] for part_id in chain if part_id in restart_events_by_source]
        artifact_revision = sum(int(part.get("artifact_revision") or 0) for part in parts)
        summary = {
            "id": str(first["id"]),
            "label": first.get("label"),
            "status": status,
            "started_at": started_at or None,
            "startedAt": started_at or None,
            "stopped_at": stopped_at,
            "stoppedAt": stopped_at,
            "duration_seconds": wall_clock_duration_s if wall_clock_duration_s is not None else recorded_duration_s or requested_duration_s,
            "durationSeconds": wall_clock_duration_s if wall_clock_duration_s is not None else recorded_duration_s or requested_duration_s,
            "recorded_duration_s": recorded_duration_s,
            "recordedDurationSeconds": recorded_duration_s,
            "wall_recorded_duration_s": wall_recorded_duration_s,
            "wallRecordedDurationSeconds": wall_recorded_duration_s,
            "coverage_basis": "verified_eeg_capture_duration",
            "wall_clock_duration_s": wall_clock_duration_s,
            "wallClockDurationSeconds": wall_clock_duration_s,
            "requested_duration_s": requested_duration_s,
            "requestedDurationSeconds": requested_duration_s,
            "coverage_fraction": recorded_duration_s / wall_clock_duration_s if wall_clock_duration_s and recorded_duration_s else None,
            "coverageFraction": recorded_duration_s / wall_clock_duration_s if wall_clock_duration_s and recorded_duration_s else None,
            "part_count": len(parts),
            "partCount": len(parts),
            "failed_part_count": len(failed_parts),
            "failedPartCount": len(failed_parts),
            "part_session_ids": chain,
            "partSessionIds": chain,
            "part_summaries": part_summaries,
            "partSummaries": part_summaries,
            "restart_events": restart_events,
            "restartEvents": restart_events,
            "report_session_id": report_session_id,
            "reportSessionId": report_session_id,
            "report_url": f"/api/nights/{quote(str(first['id']), safe='')}/report",
            "reportUrl": f"/api/nights/{quote(str(first['id']), safe='')}/report",
            "board": first.get("board"),
            "preset": first.get("preset"),
            "error": last.get("error") if len(parts) == 1 else None,
            "artifact_revision": artifact_revision,
            "artifactRevision": artifact_revision,
        }
        return summary

    def fail_stale_recordings(self, reason: str) -> list[str]:
        now = utc_now_iso()
        with self.connect() as conn:
            active_states = tuple(sorted(ACTIVE_SESSION_STATES))
            placeholders = ", ".join("?" for _ in active_states)
            rows = conn.execute(f"SELECT id FROM sessions WHERE status IN ({placeholders})", active_states).fetchall()
            session_ids = [str(row["id"]) for row in rows]
            if not session_ids:
                return []
            conn.execute(
                f"""
                UPDATE sessions
                SET status='failed', error=?, stopped_at=?, updated_at=?
                WHERE status IN ({placeholders})
                """,
                (reason, now, now, *active_states),
            )
            conn.execute(
                """
                UPDATE jobs
                SET status='failed', progress=1.0, message=?, error=?, finished_at=?, updated_at=?
                WHERE status='running' AND kind='recording'
                """,
                (reason, reason, now, now),
            )
        for session_id in session_ids:
            self.write_manifest(session_id)
        return session_ids

    def reconcile_terminal_recording_jobs(self) -> list[str]:
        now = utc_now_iso()
        changed: list[str] = []
        with self.connect() as conn:
            active_states = tuple(sorted(ACTIVE_SESSION_STATES))
            placeholders = ", ".join("?" for _ in active_states)
            rows = conn.execute(
                f"""
                SELECT
                    jobs.id AS job_id,
                    jobs.session_id AS session_id,
                    sessions.status AS session_status,
                    sessions.error AS session_error
                FROM jobs
                JOIN sessions ON sessions.id = jobs.session_id
                WHERE jobs.kind='recording'
                  AND jobs.status='running'
                  AND sessions.status NOT IN ({placeholders})
                """,
                active_states,
            ).fetchall()
            for row in rows:
                artifacts = conn.execute(
                    "SELECT kind FROM artifacts WHERE session_id=?",
                    (row["session_id"],),
                ).fetchall()
                has_eeg = any(artifact["kind"] == "brainflow_eeg_csv" for artifact in artifacts)
                failed = row["session_status"] == "failed" or bool(row["session_error"]) or not has_eeg
                status = "failed" if failed else "done"
                error = row["session_error"] or ("No EEG samples were captured from the Muse stream." if failed else None)
                message = error or "Recording saved"
                conn.execute(
                    """
                    UPDATE jobs
                    SET status=?, progress=1.0, message=?, error=?, finished_at=?, updated_at=?
                    WHERE id=?
                    """,
                    (status, message, error, now, now, row["job_id"]),
                )
                if failed and row["session_status"] != "failed":
                    conn.execute(
                        """
                        UPDATE sessions
                        SET status='failed', error=?, stopped_at=COALESCE(stopped_at, ?), updated_at=?
                        WHERE id=?
                        """,
                        (error, now, now, row["session_id"]),
                    )
                changed.append(str(row["session_id"]))
        for session_id in changed:
            self.write_manifest(session_id)
        return changed

    def cancel_stale_background_jobs(self, reason: str) -> list[dict[str, str | None]]:
        """Close non-recording jobs left running by a previous backend process."""

        now = utc_now_iso()
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, session_id, title FROM jobs WHERE status='running' AND kind!='recording' ORDER BY id"
            ).fetchall()
            jobs = [
                {
                    "id": str(row["id"]),
                    "session_id": str(row["session_id"]) if row["session_id"] is not None else None,
                    "title": str(row["title"]),
                }
                for row in rows
            ]
            if not jobs:
                return []
            conn.execute(
                """
                UPDATE jobs
                SET status='cancelled', progress=1.0, message=?, error=?, finished_at=?, updated_at=?
                WHERE status='running' AND kind!='recording'
                """,
                (reason, reason, now, now),
            )
        return jobs

    def add_artifact(self, session_id: str, artifact: Artifact) -> None:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO artifacts(session_id, kind, path, metadata_json, created_at)
                VALUES(?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    artifact.kind,
                    self.stored_path(artifact.path),
                    json.dumps(relativize_tree(artifact.metadata or {}, self.base_dir), sort_keys=True),
                    now,
                ),
            )
            conn.execute(
                "UPDATE sessions SET artifact_revision=artifact_revision + 1 WHERE id=?",
                (session_id,),
            )
        self.write_manifest(session_id)

    def reconcile_session_catalog(self, session_id: str) -> dict[str, list[str] | bool]:
        session = self.get_session_without_manifest(session_id)
        if session is None:
            raise ValueError(f"Unknown session: {session_id}")
        session_dir = Path(str(session["output_dir"]))
        now = utc_now_iso()
        added: list[str] = []
        removed: list[str] = []
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, kind, path FROM artifacts WHERE session_id=? ORDER BY id",
                (session_id,),
            ).fetchall()
            remaining_by_kind: dict[str, sqlite3.Row] = {}
            for row in rows:
                path = self.resolve_path(str(row["path"]))
                if not path.exists():
                    conn.execute("DELETE FROM artifacts WHERE id=?", (row["id"],))
                    removed.append(str(row["kind"]))
                    continue
                remaining_by_kind[str(row["kind"])] = row
            for kind, relative_name in KNOWN_SESSION_ARTIFACTS.items():
                path = session_dir / relative_name
                if path.exists() and kind not in remaining_by_kind:
                    conn.execute(
                        """
                        INSERT INTO artifacts(session_id, kind, path, metadata_json, created_at)
                        VALUES(?, ?, ?, ?, ?)
                        """,
                        (
                            session_id,
                            kind,
                            self.stored_path(path),
                            json.dumps({"reconciled": True}, sort_keys=True),
                            now,
                        ),
                    )
                    added.append(kind)
            if added or removed:
                conn.execute(
                    "UPDATE sessions SET artifact_revision=artifact_revision + 1 WHERE id=?",
                    (session_id,),
                )
        self.write_manifest(session_id)
        return {"added": added, "removed": removed, "manifest_rewritten": True}

    def upsert_job(
        self,
        *,
        job_id: str,
        kind: str,
        lane: str,
        title: str,
        status: str,
        session_id: str | None = None,
        progress: float = 0,
        message: str | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs(
                    id, session_id, kind, lane, title, status, progress, message,
                    result_json, error, created_at, started_at, finished_at, updated_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    session_id=excluded.session_id,
                    kind=excluded.kind,
                    lane=excluded.lane,
                    title=excluded.title,
                    status=excluded.status,
                    progress=excluded.progress,
                    message=excluded.message,
                    result_json=excluded.result_json,
                    error=excluded.error,
                    started_at=COALESCE(jobs.started_at, excluded.started_at),
                    finished_at=excluded.finished_at,
                    updated_at=excluded.updated_at
                """,
                (
                    job_id,
                    session_id,
                    kind,
                    lane,
                    title,
                    status,
                    progress,
                    message,
                    json.dumps(relativize_tree(result or {}, self.base_dir), sort_keys=True),
                    error,
                    now,
                    now if status in {"running", "done", "failed"} else None,
                    now if status in {"done", "failed", "cancelled"} else None,
                    now,
                ),
            )

    def list_jobs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM jobs ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [self._decode_job(row) for row in rows]

    def record_analysis(
        self,
        *,
        run_id: str,
        session_id: str,
        scorer: str,
        status: str,
        outputs: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        error: str | None = None,
        started_at: str | None = None,
        finished_at: str | None = None,
    ) -> None:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO analysis_runs(
                    id, session_id, scorer, status, outputs_json, metadata_json, error, started_at, finished_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    session_id,
                    scorer,
                    status,
                    json.dumps(relativize_tree(outputs or {}, self.base_dir), sort_keys=True),
                    json.dumps(relativize_tree(metadata or {}, self.base_dir), sort_keys=True),
                    error,
                    started_at or now,
                    finished_at,
                ),
            )

    def write_latest_session(self, session_dir: Path) -> None:
        (self.base_dir / "latest_session.txt").write_text(self.stored_path(session_dir) + "\n", encoding="utf-8")

    def write_manifest(self, session_id: str, extra: dict[str, Any] | None = None) -> None:
        # Keep the catalog snapshot and atomic replacement in one critical
        # section so a delayed older snapshot cannot overwrite a newer one.
        with self._manifest_lock:
            with _exclusive_file_lock(self._manifest_lock_path):
                session = self.get_session_without_manifest(session_id, resolve_paths=False)
                if session is None:
                    return
                manifest_path = self.resolve_path(str(session["manifest_path"]))
                payload: dict[str, Any] = {
                    "schema_version": SCHEMA_VERSION,
                    "session": session,
                    "updated_at": utc_now_iso(),
                }
                if extra:
                    payload.update(extra)
                write_json_atomically(manifest_path, payload)

    def get_session_without_manifest(self, session_id: str, *, resolve_paths: bool = True) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row is None:
                return None
            artifacts = conn.execute(
                "SELECT id, kind, path, metadata_json, created_at FROM artifacts WHERE session_id=? ORDER BY id",
                (session_id,),
            ).fetchall()
        session = self._resolve_session_paths(dict(row)) if resolve_paths else dict(row)
        session["artifact_revision"] = int(session.get("artifact_revision") or 0)
        session["artifactRevision"] = session["artifact_revision"]
        session["artifacts"] = [self._decode_artifact(row, resolve_paths=resolve_paths) for row in artifacts]
        return session

    def stored_path(self, path: Path | str) -> str:
        """Return the catalog form of a path: relative to the recordings root when inside it."""

        return stored_path(path, self.base_dir)

    def resolve_path(self, value: Path | str) -> Path:
        """Resolve a stored catalog path (relative or legacy absolute) against this root."""

        return resolve_stored_path(value, self.base_dir)

    def _resolve_session_paths(self, data: dict[str, Any]) -> dict[str, Any]:
        for field in ("output_dir", "manifest_path"):
            value = data.get(field)
            if isinstance(value, str) and value:
                data[field] = str(self.resolve_path(value))
        return data

    def _session_row(self, row: sqlite3.Row) -> dict[str, Any]:
        data = self._resolve_session_paths(dict(row))
        duration = data.get("actual_duration_s") or data.get("requested_duration_s")
        data["duration_seconds"] = duration
        data["durationSeconds"] = duration
        data["artifact_revision"] = int(data.get("artifact_revision") or 0)
        data["artifactRevision"] = data["artifact_revision"]
        return data

    @staticmethod
    def _decode_json_fields(row: dict[str, Any], fields: list[str]) -> dict[str, Any]:
        for field in fields:
            value = row.get(field)
            if isinstance(value, str):
                try:
                    row[field.removesuffix("_json")] = json.loads(value)
                except json.JSONDecodeError:
                    row[field.removesuffix("_json")] = {}
        return row

    @classmethod
    def _recording_progress_from_result(cls, result: object) -> dict[str, Any] | None:
        if not isinstance(result, dict):
            return None
        result = cast(dict[str, Any], result)
        progress = result.get("recording_progress") or result.get("recordingProgress")
        if not isinstance(progress, dict):
            return None
        normalized = dict(progress)
        if "latest_sample_count" not in normalized and "latestSampleCount" in normalized:
            normalized["latest_sample_count"] = normalized["latestSampleCount"]
        if "sample_count" not in normalized and "sampleCount" in normalized:
            normalized["sample_count"] = normalized["sampleCount"]
        if "sample_count" not in normalized and "latest_sample_count" in normalized:
            normalized["sample_count"] = normalized["latest_sample_count"]
        reconnect = result.get("reconnect") or result.get("retry")
        if isinstance(reconnect, dict):
            pending = bool(reconnect.get("pending"))
            attempt = reconnect.get("retry_count")
            try:
                attempt = int(attempt) if attempt is not None else None
            except (TypeError, ValueError):
                attempt = None
            normalized.update(
                {
                    "retry_armed": pending,
                    "reconnect_state": "waiting_for_reconnect" if pending else "reconnect_attempted",
                    "reconnect_attempt": attempt,
                    "reconnect_next_attempt_at": reconnect.get("next_retry_at") if pending else None,
                    "reconnect_reason": reconnect.get("reason"),
                }
            )
        camel_pairs = {
            "stream_started": "streamStarted",
            "has_default_segments": "hasDefaultSegments",
            "has_eeg_samples": "hasEegSamples",
            "latest_sample_count": "latestSampleCount",
            "sample_count": "sampleCount",
            "default_segment_count": "defaultSegmentCount",
            "segment_sample_count": "segmentSampleCount",
            "last_segment_sample_count": "lastSegmentSampleCount",
            "last_segment_index": "lastSegmentIndex",
            "first_sample_time": "firstSampleTime",
            "last_sample_time": "lastSampleTime",
            "first_sample_elapsed_s": "firstSampleElapsedSeconds",
            "last_sample_elapsed_s": "lastSampleElapsedSeconds",
            "evidence_source": "evidenceSource",
            "retry_armed": "retryArmed",
            "reconnect_state": "reconnectState",
            "reconnect_attempt": "reconnectAttempt",
            "reconnect_next_attempt_at": "reconnectNextAttemptAt",
            "reconnect_reason": "reconnectReason",
        }
        for snake, camel in camel_pairs.items():
            if snake in normalized and camel not in normalized:
                normalized[camel] = normalized[snake]
        return normalized

    def _resolve_job_result(self, result: Any) -> Any:
        return resolve_path_fields(resolve_tree(result, self.base_dir), self.base_dir)

    def _decode_job(self, row: sqlite3.Row) -> dict[str, Any]:
        data = self._decode_json_fields(dict(row), ["result_json"])
        result = data.get("result")
        if not isinstance(result, dict):
            return data
        validation = result.get("stage_validation")
        if isinstance(validation, dict):
            data["stage_validation"] = validation
            data["stageValidation"] = validation
        if data.get("kind") != "recording":
            # Only recording progress reads paths from a job result; resolving
            # every path in large analysis results made each job poll slow.
            return data
        result = self._resolve_job_result(result)
        data["result"] = result
        recording_progress = self._recording_progress_from_result(result)
        if recording_progress is not None:
            data["recording_progress"] = recording_progress
            data["recordingProgress"] = recording_progress
            sample_count = recording_progress.get("latest_sample_count")
            if sample_count is not None:
                data["sample_count"] = sample_count
                data["sampleCount"] = sample_count
        restarted_as = result.get("restarted_as")
        if isinstance(restarted_as, str):
            data["restarted_as"] = restarted_as
            data["restartedAs"] = restarted_as
        timing = result.get("timing")
        if isinstance(timing, dict):
            data["restart_timing"] = timing
            data["restartTiming"] = timing
        capture_chain_file = result.get("capture_chain_file")
        if isinstance(capture_chain_file, str):
            data["capture_chain_file"] = capture_chain_file
            data["captureChainFile"] = capture_chain_file
        child_returncode = result.get("child_returncode")
        if isinstance(child_returncode, int):
            data["child_returncode"] = child_returncode
            data["childReturncode"] = child_returncode
        if any(key in data for key in ("restarted_as", "restart_timing", "capture_chain_file", "child_returncode")):
            data["recording_restart"] = {
                "session_id": data.get("session_id"),
                "sessionId": data.get("session_id"),
                "restarted_as": data.get("restarted_as"),
                "restartedAs": data.get("restarted_as"),
                "timing": data.get("restart_timing"),
                "capture_chain_file": data.get("capture_chain_file"),
                "captureChainFile": data.get("capture_chain_file"),
                "child_returncode": data.get("child_returncode"),
                "childReturncode": data.get("child_returncode"),
                "reason": data.get("error"),
            }
            data["recordingRestart"] = data["recording_restart"]
        return data

    def _decode_artifact(self, row: sqlite3.Row, *, resolve_paths: bool = True) -> dict[str, Any]:
        data = dict(row)
        if resolve_paths and isinstance(data.get("path"), str) and data["path"]:
            data["path"] = str(self.resolve_path(data["path"]))
        try:
            data["metadata"] = json.loads(data.pop("metadata_json"))
        except (KeyError, json.JSONDecodeError):
            data["metadata"] = {}
        if resolve_paths:
            data["metadata"] = resolve_tree(data["metadata"], self.base_dir)
        return data
