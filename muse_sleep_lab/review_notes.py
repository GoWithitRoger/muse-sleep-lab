"""Versioned personal observations kept separate from raw/scorer artifacts."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
from typing import Any

from .session_metadata import write_json_atomically
from .timeutils import utc_now_iso

FILENAME = "review_annotations.json"
MAX_BYTES = 2 * 1024 * 1024
MAX_REVISIONS = 2000


class ReviewConflict(ValueError):
    pass


def read_notes(session_dir: Path) -> dict[str, Any]:
    path = session_dir / FILENAME
    if path.is_symlink():
        raise ValueError("Review notes cannot be a symbolic link.")
    if not path.exists():
        return {"schema_version": 1, "revision": 0, "entries": []}
    if path.stat().st_size > MAX_BYTES:
        raise ValueError("Review notes exceed the local size limit.")
    value = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(value, dict) or value.get("schema_version") != 1
            or not isinstance(value.get("entries"), list)
            or type(value.get("revision")) is not int):
        raise ValueError("Review notes are malformed; existing data was preserved.")
    entries = value["entries"]
    if value["revision"] != len(entries) or len(entries) > MAX_REVISIONS:
        raise ValueError("Review note history has inconsistent revisions; existing data was preserved.")
    for index, entry in enumerate(entries, 1):
        if (not isinstance(entry, dict) or entry.get("revision") != index
                or type(entry.get("epoch_index")) is not int
                or not 0 <= entry["epoch_index"] < 20000
                or not isinstance(entry.get("text"), str)
                or not isinstance(entry.get("author"), str)
                or not isinstance(entry.get("updated_at"), str)):
            raise ValueError("Review note history is malformed; existing data was preserved.")
    return value


def save_note(session_dir: Path, payload: dict[str, Any]) -> dict[str, Any]:
    epoch = payload.get("epoch_index")
    revision = payload.get("revision")
    text = payload.get("text")
    if type(epoch) is not int or not 0 <= epoch < 20000:
        raise ValueError("Choose a valid 30-second review epoch.")
    if type(revision) is not int or revision < 0:
        raise ValueError("A current note revision is required.")
    if not isinstance(text, str) or len(text) > 4000:
        raise ValueError("Notes must be text of at most 4000 characters.")
    lock_path = session_dir / ".review-notes.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        current = read_notes(session_dir)
        if current["revision"] != revision:
            raise ReviewConflict("Notes changed in another view. Reload before saving.")
        if len(current["entries"]) >= MAX_REVISIONS:
            raise ValueError("Note history is full; export a private snapshot before continuing.")
        entry = {
            "revision": revision + 1, "epoch_index": epoch, "onset_s": epoch * 30,
            "duration_s": 30, "text": text.strip(), "author": "local user",
            "updated_at": utc_now_iso(), "kind": "personal_observation",
        }
        result = {"schema_version": 1, "revision": revision + 1, "entries": [*current["entries"], entry]}
        if len(json.dumps(result).encode("utf-8")) > MAX_BYTES:
            raise ValueError("Review notes exceed the local size limit.")
        write_json_atomically(session_dir / FILENAME, result)
        return result
