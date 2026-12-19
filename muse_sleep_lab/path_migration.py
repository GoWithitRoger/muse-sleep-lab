"""One-time rewrite of stored catalog paths to recordings-root-relative form.

Older releases stored absolute paths (or paths relative to the project
checkout) in SQLite rows and JSON artifacts, which broke every session when the
recordings folder moved. Readers already accept every historical form; this
migration only normalizes what is on disk.

It is idempotent and refuses to run while a recording or background job is
active. It copies the catalog database and every JSON file it will rewrite into
``.backups/path-migration-<stamp>/`` first, and only replaces a row or file
that still holds exactly what was planned: anything written after planning is
left alone and reported as a conflict. Nothing is deleted.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from .paths import STORE_DB_NAME, relativize_tree, stored_path
from .session_metadata import write_json_atomically
from .storage import ACTIVE_SESSION_STATES, _exclusive_file_lock
from .timeutils import local_session_stamp, utc_now_iso


BACKUP_DIR_NAME = ".backups"
MIGRATION_META_KEY = "catalog_paths"
MIGRATION_ATTEMPT_META_KEY = "catalog_paths_last_attempt"
MIGRATION_META_VALUE = "recordings_root_relative_v1"
TERMINAL_JOB_STATES = ("cancelled", "done", "failed", "partial_failed", "skipped")


@dataclass
class _ColumnRewrite:
    table: str
    key: str
    column: str
    is_json: bool


_REWRITES = (
    _ColumnRewrite("sessions", "id", "output_dir", is_json=False),
    _ColumnRewrite("sessions", "id", "manifest_path", is_json=False),
    _ColumnRewrite("artifacts", "id", "path", is_json=False),
    _ColumnRewrite("artifacts", "id", "metadata_json", is_json=True),
    _ColumnRewrite("analysis_runs", "id", "outputs_json", is_json=True),
    _ColumnRewrite("analysis_runs", "id", "metadata_json", is_json=True),
    _ColumnRewrite("jobs", "id", "result_json", is_json=True),
)


@dataclass
class _RowUpdate:
    table: str
    key: str
    column: str
    row_id: Any
    original: str
    updated: str


@dataclass
class _FileUpdate:
    path: Path
    original: bytes
    updated: Any


@dataclass
class PathMigrationPlan:
    root: Path
    row_updates: list[_RowUpdate] = field(default_factory=list)
    json_updates: list[_FileUpdate] = field(default_factory=list)
    latest_session: _FileUpdate | None = None
    skipped_json: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.row_updates or self.json_updates or self.latest_session is not None)

    def summary(self) -> dict[str, Any]:
        rows_by_column: dict[str, int] = {}
        for update in self.row_updates:
            name = f"{update.table}.{update.column}"
            rows_by_column[name] = rows_by_column.get(name, 0) + 1
        return {
            "recordings_root": str(self.root),
            "rows_to_rewrite": rows_by_column,
            "json_files_to_rewrite": len(self.json_updates),
            "latest_session_rewrite": self.latest_session is not None,
            "unreadable_json_skipped": self.skipped_json,
        }


def plan_path_migration(root: Path | str) -> PathMigrationPlan:
    """Compute every rewrite without touching disk."""

    base = Path(root).expanduser().resolve()
    db_path = base / STORE_DB_NAME
    if not db_path.is_file():
        raise FileNotFoundError(f"No Muse Sleep Lab catalog at {db_path}")
    plan = PathMigrationPlan(root=base)
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        tables = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for rewrite in _REWRITES:
            if rewrite.table not in tables:
                continue
            query = f"SELECT {rewrite.key}, {rewrite.column} FROM {rewrite.table}"
            for row_id, value in conn.execute(query):
                if not isinstance(value, str) or not value:
                    continue
                updated = _rewrite_value(value, base, is_json=rewrite.is_json)
                if updated is not None and updated != value:
                    plan.row_updates.append(_RowUpdate(rewrite.table, rewrite.key, rewrite.column, row_id, value, updated))
    for path in _catalog_json_files(base):
        try:
            original = path.read_bytes()
            payload = json.loads(original.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            plan.skipped_json.append(path.relative_to(base).as_posix())
            continue
        rewritten = relativize_tree(payload, base)
        if rewritten != payload:
            plan.json_updates.append(_FileUpdate(path, original, rewritten))
    latest = base / "latest_session.txt"
    if latest.is_file() and not latest.is_symlink():
        original = latest.read_bytes()
        current = original.decode("utf-8", errors="replace").strip()
        if current:
            relative = stored_path(current, base)
            if relative != current:
                plan.latest_session = _FileUpdate(latest, original, relative + "\n")
    return plan


def apply_path_migration(root: Path | str) -> dict[str, Any]:
    """Back up, then rewrite stored paths under ``root``. Safe to re-run.

    Rows and files changed since planning are skipped and listed under
    ``conflicts``; write errors are listed under ``failures``. The completion
    marker is recorded only when both lists are empty, so a re-run finishes
    the job.
    """

    plan = plan_path_migration(root)
    base = plan.root
    db_path = base / STORE_DB_NAME
    with sqlite3.connect(db_path) as conn:
        _refuse_while_busy(conn)
    summary = plan.summary()
    if not plan.changed:
        _record_outcome(db_path, conflicts=[], failures=[])
        return {**summary, "applied": False, "backup_dir": None, "complete": True, "conflicts": [], "failures": []}

    backup_dir = _backup(plan)
    conflicts: list[str] = []
    failures: list[str] = []
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _refuse_while_busy(conn)
            for update in plan.row_updates:
                cursor = conn.execute(
                    f"UPDATE {update.table} SET {update.column}=? WHERE {update.key}=? AND {update.column}=?",
                    (update.updated, update.row_id, update.original),
                )
                if cursor.rowcount != 1:
                    conflicts.append(f"{update.table}.{update.column}[{update.row_id}]")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    # Manifest writers hold this lock; holding it narrows the window between
    # the content check and the replacement for every file.
    with _exclusive_file_lock(base / ".manifest.lock"):
        for update in plan.json_updates:
            _replace_if_unchanged(update, base, conflicts, failures, json_payload=True)
        if plan.latest_session is not None:
            _replace_if_unchanged(plan.latest_session, base, conflicts, failures, json_payload=False)

    _record_outcome(db_path, conflicts=conflicts, failures=failures)
    return {
        **summary,
        "applied": True,
        "backup_dir": str(backup_dir),
        "complete": not conflicts and not failures,
        "conflicts": conflicts,
        "failures": failures,
    }


def _refuse_while_busy(conn: sqlite3.Connection) -> None:
    active_sessions = [
        str(row[0])
        for row in conn.execute(
            f"SELECT id FROM sessions WHERE status IN ({','.join('?' for _ in ACTIVE_SESSION_STATES)})",
            sorted(ACTIVE_SESSION_STATES),
        )
    ]
    open_jobs = [
        f"{row[0]} ({row[1]})"
        for row in conn.execute(
            f"SELECT id, status FROM jobs WHERE status NOT IN ({','.join('?' for _ in TERMINAL_JOB_STATES)})",
            TERMINAL_JOB_STATES,
        )
    ]
    if active_sessions or open_jobs:
        busy = [f"session {item}" for item in active_sessions] + [f"job {item}" for item in open_jobs]
        raise RuntimeError(
            "Refusing to migrate while the lab is busy: "
            + ", ".join(busy)
            + ". Quit the Lab Center and let recordings and jobs finish first."
        )


def _replace_if_unchanged(
    update: _FileUpdate,
    base: Path,
    conflicts: list[str],
    failures: list[str],
    *,
    json_payload: bool,
) -> None:
    name = update.path.relative_to(base).as_posix()
    try:
        if update.path.is_symlink() or update.path.read_bytes() != update.original:
            conflicts.append(name)
            return
        if json_payload:
            write_json_atomically(update.path, cast(dict[str, Any], update.updated))
        else:
            update.path.write_text(str(update.updated), encoding="utf-8")
    except OSError as exc:
        failures.append(f"{name}: {exc}")


def _rewrite_value(value: str, root: Path, *, is_json: bool) -> str | None:
    if not is_json:
        return stored_path(value, root)
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError:
        return None
    rewritten = relativize_tree(decoded, root)
    return json.dumps(rewritten, sort_keys=True) if rewritten != decoded else None


def _catalog_json_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root.rglob("*.json")):
        relative = path.relative_to(root)
        if any(part.startswith(".") for part in relative.parts):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        files.append(path)
    return files


def _backup(plan: PathMigrationPlan) -> Path:
    base = plan.root
    backups = base / BACKUP_DIR_NAME
    backup_dir = backups / f"path-migration-{local_session_stamp()}"
    suffix = 1
    while backup_dir.exists():
        suffix += 1
        backup_dir = backups / f"path-migration-{local_session_stamp()}-{suffix}"
    backup_dir.mkdir(mode=0o700, parents=True)
    backups.chmod(0o700)
    with sqlite3.connect(base / STORE_DB_NAME) as source, sqlite3.connect(backup_dir / STORE_DB_NAME) as target:
        source.backup(target)
    written = [backup_dir / STORE_DB_NAME]
    file_updates = list(plan.json_updates)
    if plan.latest_session is not None:
        file_updates.append(plan.latest_session)
    for update in file_updates:
        destination = backup_dir / "files" / update.path.relative_to(base)
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copy2(update.path, destination)
        written.append(destination)
    plan_file = backup_dir / "migration_plan.json"
    plan_file.write_text(json.dumps(plan.summary(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    written.append(plan_file)
    # The rewrite starts right after this returns, so the copies must be on
    # disk before any original is replaced.
    for path in written:
        _fsync(path)
    for directory in sorted({path.parent for path in written} | {backup_dir, backups, base}, key=lambda item: len(item.parts), reverse=True):
        _fsync(directory)
    return backup_dir


def _fsync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _record_outcome(db_path: Path, *, conflicts: list[str], failures: list[str]) -> None:
    now = utc_now_iso()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
            (MIGRATION_ATTEMPT_META_KEY, json.dumps({"at": now, "conflicts": conflicts, "failures": failures})),
        )
        if conflicts or failures:
            return
        existing = conn.execute("SELECT value FROM meta WHERE key=?", (MIGRATION_META_KEY,)).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?)",
                (MIGRATION_META_KEY, json.dumps({"format": MIGRATION_META_VALUE, "migrated_at": now})),
            )
