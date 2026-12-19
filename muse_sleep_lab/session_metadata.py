"""Atomic, cooperative persistence for per-session metadata."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .paths import catalog_json
from .timeutils import utc_now_iso


def read_session_metadata(session_dir: Path) -> dict[str, Any]:
    """Read metadata without exposing malformed or non-object JSON to callers."""

    return _read_metadata_file(session_dir / "metadata.json")


def write_session_metadata(session_dir: Path, metadata: dict[str, Any]) -> None:
    """Atomically replace metadata while preserving concurrently recorded errors."""

    session_dir.mkdir(parents=True, exist_ok=True)
    with _metadata_lock(session_dir):
        current = _read_metadata_file(session_dir / "metadata.json")
        payload = dict(metadata)
        payload["errors"] = _merge_errors(current.get("errors"), payload.get("errors"))
        write_json_atomically(session_dir / "metadata.json", payload)


def append_session_metadata_error(session_dir: Path, stage: str, error: str) -> None:
    """Append one durable error without racing the recorder's metadata writer."""

    session_dir.mkdir(parents=True, exist_ok=True)
    with _metadata_lock(session_dir):
        metadata_file = session_dir / "metadata.json"
        metadata = _read_metadata_file(metadata_file)
        errors = _error_entries(metadata.get("errors"))
        errors.append({"at": utc_now_iso(), "stage": stage, "error": error})
        metadata["errors"] = errors
        write_json_atomically(metadata_file, metadata)


@contextmanager
def _metadata_lock(session_dir: Path) -> Generator[None, None, None]:
    lock_file = session_dir / ".metadata.lock"
    with lock_file.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _read_metadata_file(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _merge_errors(existing: object, incoming: object) -> list[Any]:
    merged: list[Any] = []
    seen: set[str] = set()
    for entry in [*_error_entries(existing), *_error_entries(incoming)]:
        identity = json.dumps(entry, sort_keys=True, separators=(",", ":"), default=str)
        if identity in seen:
            continue
        seen.add(identity)
        merged.append(entry)
    return merged


def _error_entries(value: object) -> list[Any]:
    return list(value) if isinstance(value, list) else []


def write_json_atomically(path: Path, value: dict[str, Any]) -> None:
    """Durably replace one JSON object without exposing a partial file."""

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(catalog_json(value, path), handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _fsync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
