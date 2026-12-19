"""Redacted support bundle helpers for local diagnostic sharing."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import zipfile
from pathlib import Path
from typing import Any


MAX_SUPPORT_FILE_BYTES = 2 * 1024 * 1024
MAX_SUPPORT_BUNDLE_BYTES = 8 * 1024 * 1024
SUPPORT_BUNDLE_FILES = {
    "metadata.json",
    "manifest.json",
    "record_worker.log",
    "capture_chain.jsonl",
    "synthetic_matrix_summary.json",
    "signal_quality.json",
}
SENSITIVE_KEYS = {
    "device",
    "device_name",
    "mac",
    "mac_address",
    "output_dir",
    "path",
    "recordings_dir",
    "serial",
    "serial_number",
    "session_dir",
}
REDACTIONS = [
    (re.compile(r"\b(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\b"), "[REDACTED_MAC]"),
    (re.compile(r"\bMuseS-[A-Za-z0-9_-]+\b"), "[REDACTED_MUSE_DEVICE]"),
    (re.compile(r"/" + r"(?:Users|home)/[^\n\"'<>]+"), "[REDACTED_PATH]"),
    (re.compile(r"/private/(?:tmp|var)/[^\n\"'<>]+"), "[REDACTED_PATH]"),
    (re.compile(r"\b20\d{6}[-_]\d{6}(?:[-_][A-Za-z0-9_-]+)?\b"), "[REDACTED_SESSION_ID]"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\b"), "[REDACTED_TIMESTAMP]"),
    (re.compile(r"\b20\d{2}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?\b"), "[REDACTED_TIMESTAMP]"),
    (re.compile(r"\b20\d{2}-\d{2}-\d{2}\b"), "[REDACTED_DATE]"),
]

_NORMALIZED_SENSITIVE_KEYS = {
    re.sub(r"[\s_-]+", "", key).lower() for key in SENSITIVE_KEYS
}


def build_support_bundle(session_dir: Path, output_path: Path | None = None) -> Path:
    # Refuse a symlinked session root: resolving it would silently widen the
    # caller's intended source tree.
    if session_dir.is_symlink():
        raise ValueError("Session directory must not be a symlink.")
    session_dir = session_dir.resolve()
    if not session_dir.exists() or not session_dir.is_dir():
        raise ValueError(f"Session directory does not exist: {session_dir}")
    target = output_path or session_dir.parent / f"{session_dir.name}-support-bundle.zip"
    if target.suffix.lower() != ".zip":
        raise ValueError("Support bundle output must use the .zip extension.")
    # Do not follow an output symlink (including a dangling one), and never
    # place the result in the source tree where it could become an input.
    if os.path.lexists(target):
        raise ValueError("Support bundle output already exists or is a symlink.")
    resolved_target = target.resolve()
    if resolved_target == session_dir or session_dir in resolved_target.parents:
        raise ValueError("Support bundle output cannot be inside the session directory.")
    target.parent.mkdir(parents=True, exist_ok=True)
    files = []
    for path in _support_files(session_dir):
        if path.is_symlink():
            raise ValueError(f"Support bundle source must not be a symlink: {path.name}")
        if path.exists() and path.is_file():
            files.append(path)

    temp_fd, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    published = False
    try:
        os.chmod(temp_name, 0o600)
        with os.fdopen(temp_fd, "wb") as temp_handle:
            temp_fd = -1
            with zipfile.ZipFile(temp_handle, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
                summary = {
                    "created_at": "[REDACTED_TIMESTAMP]",
                    "source": redact_text(str(session_dir)),
                    "limitations": "Redacted diagnostic bundle. Does not include raw EEG/IMU CSVs, EDF files, SQLite databases, full reports, or screenshots.",
                    "files": [str(path.relative_to(session_dir)) for path in files],
                }
                bundle.writestr("support_summary.json", json.dumps(summary, indent=2, sort_keys=True))
                for path in files:
                    relative = path.relative_to(session_dir)
                    bundle.writestr(str(relative), _redacted_file_text(path))
            temp_handle.flush()
            os.fsync(temp_handle.fileno())
        if os.stat(temp_name).st_size > MAX_SUPPORT_BUNDLE_BYTES:
            raise ValueError(f"Support bundle exceeds the {MAX_SUPPORT_BUNDLE_BYTES} byte limit.")
        # link(2) is atomic and refuses to replace an output created by a
        # concurrent caller, providing no-clobber publication.
        os.link(temp_name, target)
        published = True
        os.unlink(temp_name)
        directory_fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        if temp_fd >= 0:
            os.close(temp_fd)
        if published:
            try:
                os.unlink(target)
            except FileNotFoundError:
                pass
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise
    return target


def redact_text(text: str) -> str:
    redacted = text
    for pattern, replacement in REDACTIONS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def redact_json(value: Any) -> Any:
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for key, item in value.items():
            normalized_key = re.sub(r"[\s_-]+", "", key).lower()
            if normalized_key in _NORMALIZED_SENSITIVE_KEYS:
                redacted[key] = "[REDACTED]"
            else:
                redacted[key] = redact_json(item)
        return redacted
    if isinstance(value, list):
        return [redact_json(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def _support_files(session_dir: Path) -> list[Path]:
    return [session_dir / name for name in sorted(SUPPORT_BUNDLE_FILES)]


def _redacted_file_text(path: Path) -> str:
    descriptor = -1
    try:
        # Keep a last-line defense against a source being swapped for a
        # symlink between validation and reading.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(path, flags)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError("support source is not a regular file")
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            payload = handle.read(MAX_SUPPORT_FILE_BYTES + 1)
    except OSError as exc:
        return f"[REDACTED: support file could not be read: {redact_text(str(exc))}]\n"
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(payload) > MAX_SUPPORT_FILE_BYTES:
        return f"[REDACTED: support file exceeds the {MAX_SUPPORT_FILE_BYTES} byte limit]\n"
    text = payload.decode("utf-8", errors="replace")
    if path.suffix == ".json":
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return redact_text(text)
        return json.dumps(redact_json(parsed), indent=2, sort_keys=True)
    if path.suffix == ".jsonl":
        lines = []
        for line in text.splitlines():
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                lines.append(redact_text(line))
            else:
                lines.append(json.dumps(redact_json(parsed), sort_keys=True))
        return "\n".join(lines) + ("\n" if lines else "")
    return redact_text(text)
