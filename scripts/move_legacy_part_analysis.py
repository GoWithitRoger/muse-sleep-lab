#!/usr/bin/env python3
"""Move per-part analysis artifacts of the removed pipelines out of session folders (one time).

Before whole-night staging, every recording part was analyzed on its own
(single-channel YASA, the Muse heuristic, per-channel YASA comparison, scorer
agreement, a per-session HTML report, and per-part AISleep imports). Those
results are superseded by the night analysis. This script moves them, never
deleting anything, into

    <recordings root>/_legacy_part_analysis_backup_<YYYYMMDD>/<session_id>/

and removes the matching ``artifacts`` catalog rows. It only touches the files
named in ``LEGACY_FILE_NAMES`` (plus ``aisleep_spike_hypnogram_<channel>.csv``)
that sit directly in a catalog session folder. Raw capture files, durable
segments, the segment index, assembled CSV/EDF files, signal quality, analysis
snapshots, and night analysis outputs are never touched.

Dry-run is the default; pass ``--apply`` to move files and edit the catalog.
Run it with Lab Center stopped. It is idempotent.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from muse_sleep_lab.paths import STORE_DB_NAME, default_recordings_dir, escapes_root, resolve_stored_path  # noqa: E402
from muse_sleep_lab.storage import ACTIVE_SESSION_STATES, LabStore  # noqa: E402

BACKUP_PREFIX = "_legacy_part_analysis_backup_"
LOCK_FILE_NAME = ".lab-center.lock"

# Outputs written into a session folder by the removed per-part pipelines:
# run_yasa_baseline, run_nap_analysis, run_session_analysis, scorer agreement,
# generate_html_report, and the per-session AISleep runner/importer.
LEGACY_FILE_NAMES = frozenset(
    {
        "hypnogram.csv",
        "stage_probabilities.csv",
        "sleep_stats.json",
        "spectrogram_hypnogram.png",
        "analysis_yasa_baseline.json",
        "analysis_muse_nap.json",
        "analysis_muse_heuristic.json",
        "analysis_scorer_agreement.json",
        "analysis_aisleep_spike.json",
        "analysis_aisleep_spike_state.json",
        "muse_heuristic_epochs.csv",
        "yasa_channel_epochs.csv",
        "yasa_channel_comparison.csv",
        "report.html",
        "report_inputs.json",
        "aisleep_spike_runner_stdout.log",
        "aisleep_spike_runner_stderr.log",
    }
)
_AISLEEP_HYPNOGRAM = re.compile(r"^aisleep_spike_hypnogram_[A-Za-z0-9_-]{1,64}\.csv$")


def is_legacy_name(name: str) -> bool:
    return name in LEGACY_FILE_NAMES or _AISLEEP_HYPNOGRAM.fullmatch(name) is not None


def plan(root: Path) -> list[dict[str, Any]]:
    """Return, per catalog session, the legacy files present and the artifact rows to remove."""

    db_path = root / STORE_DB_NAME
    if not db_path.is_file():
        raise FileNotFoundError(f"No catalog at {db_path}. Pass --recordings-dir.")
    resolved_root = root.resolve()
    entries: list[dict[str, Any]] = []
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        sessions = conn.execute("SELECT id, output_dir, status FROM sessions ORDER BY id").fetchall()
        for session in sessions:
            if escapes_root(str(session["output_dir"])):
                continue
            session_dir = resolve_stored_path(session["output_dir"], resolved_root)
            if not session_dir.is_dir() or session_dir.is_symlink() or resolved_root not in session_dir.resolve().parents:
                continue
            session_dir = session_dir.resolve()
            files = sorted(
                item.name
                for item in session_dir.iterdir()
                if is_legacy_name(item.name) and item.is_file() and not item.is_symlink()
            )
            artifact_ids: list[int] = []
            for artifact in conn.execute("SELECT id, path FROM artifacts WHERE session_id=? ORDER BY id", (session["id"],)):
                if escapes_root(str(artifact["path"])):
                    continue
                target = resolve_stored_path(artifact["path"], resolved_root)
                if target.parent == session_dir and is_legacy_name(target.name):
                    artifact_ids.append(int(artifact["id"]))
            if files or artifact_ids:
                entries.append(
                    {
                        "session_id": str(session["id"]),
                        "status": str(session["status"]),
                        "session_dir": str(session_dir),
                        "files": files,
                        "artifact_row_ids": artifact_ids,
                    }
                )
    return entries


def apply_plan(root: Path, entries: list[dict[str, Any]], stamp: str) -> dict[str, Any]:
    root = root.resolve()
    backup_root = root / f"{BACKUP_PREFIX}{stamp}"
    moved: list[str] = []
    conflicts: list[str] = []
    for entry in entries:
        session_dir = Path(entry["session_dir"])
        destination = backup_root / entry["session_id"]
        for name in entry["files"]:
            source = session_dir / name
            target = destination / name
            if target.exists():
                conflicts.append(f"{entry['session_id']}/{name}: already in {destination}; left in place")
                continue
            destination.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
            moved.append(f"{entry['session_id']}/{name}")
    rows_removed = 0
    conflicted_sessions = {item.split("/", 1)[0] for item in conflicts}
    touched: list[str] = []
    with sqlite3.connect(root / STORE_DB_NAME) as conn:
        for entry in entries:
            if entry["session_id"] in conflicted_sessions or not entry["artifact_row_ids"]:
                continue
            marks = ",".join("?" for _ in entry["artifact_row_ids"])
            cursor = conn.execute(f"DELETE FROM artifacts WHERE id IN ({marks}) AND session_id=?", (*entry["artifact_row_ids"], entry["session_id"]))
            rows_removed += cursor.rowcount
            conn.execute("UPDATE sessions SET artifact_revision=artifact_revision + 1 WHERE id=?", (entry["session_id"],))
            touched.append(entry["session_id"])
    if touched:
        store = LabStore(root)
        for session_id in touched:
            store.write_manifest(session_id)
    return {"backup_dir": str(backup_root), "files_moved": moved, "artifact_rows_removed": rows_removed, "conflicts": conflicts}


def run(root: Path, *, apply: bool, stamp: str) -> dict[str, Any]:
    entries = plan(root)
    summary: dict[str, Any] = {
        "recordings_root": str(root.resolve()),
        "applied": apply,
        "dry_run": not apply,
        "sessions": entries,
        "file_count": sum(len(entry["files"]) for entry in entries),
        "artifact_row_count": sum(len(entry["artifact_row_ids"]) for entry in entries),
    }
    if not apply:
        return summary
    active = [entry["session_id"] for entry in entries if entry["status"] in ACTIVE_SESSION_STATES]
    if active:
        raise RuntimeError(f"Recording sessions are still active: {', '.join(active)}. Wait for them to finish, then re-run.")
    lock_path = root / LOCK_FILE_NAME
    with lock_path.open("a+b") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("Lab Center is running against this recordings folder. Quit it, then re-run with --apply.") from None
        summary.update(apply_plan(root, entries, stamp))
    return summary


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--recordings-dir", default=None, help="Recordings root holding muse_sleep_lab.sqlite3 (default: the app's recordings directory).")
    parser.add_argument("--apply", action="store_true", help="Move the files and remove the artifact rows. Without this flag, only report.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, *, today: datetime | None = None) -> int:
    args = parse_args(argv)
    root = Path(args.recordings_dir).expanduser() if args.recordings_dir else default_recordings_dir()
    stamp = (today or datetime.now()).strftime("%Y%m%d")
    try:
        result = run(root, apply=args.apply, stamp=stamp)
    except (FileNotFoundError, RuntimeError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, indent=2, sort_keys=True))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 1 if result.get("conflicts") else 0


if __name__ == "__main__":
    raise SystemExit(main())
