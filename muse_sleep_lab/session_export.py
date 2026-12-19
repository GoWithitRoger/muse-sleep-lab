"""Private, filesystem-first snapshots of one terminal recording session.

This is deliberately a snapshot format, not a restorable backup.  In
particular, the catalog database and files outside the allowlist never leave
the recordings directory.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import re
import secrets
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from shutil import disk_usage
from typing import Any, Callable

from .storage import LabStore, TERMINAL_SESSION_STATES
from .timeutils import utc_now_iso

MAX_EXPORT_MEMBERS = 10_000
MAX_EXPORT_BYTES = 20 * 1024 * 1024 * 1024
MAX_EXPORT_FILE_BYTES = 10 * 1024 * 1024 * 1024
MAX_STRUCTURED_FILE_BYTES = 16 * 1024 * 1024
SCHEMA_VERSION = 1
TOOL_VERSION = "muse-sleep-lab-session-export/1"

_ROOT_FILES = frozenset({
    "metadata.json", "manifest.json", "brainflow_eeg.csv.gz", "brainflow_imu.csv.gz",
    "brainflow_ancillary.csv.gz", "eeg.edf", "signal_quality.json",
    "review_annotations.json", "capture_chain.jsonl",
    "synthetic_truth.json", "synthetic_truth_hypnogram.csv",
})
_DIRS = frozenset({"segments", "checkpoints"})
_STREAM_NAMES = frozenset({"default", "auxiliary", "ancillary"})
_SEGMENT_FILE_RE = re.compile(r"^brainflow_(default|auxiliary|ancillary)_segment_[0-9]+\.csv$")
_CHECKPOINT_FILE_RE = re.compile(r"^brainflow_eeg_checkpoint_[0-9]+\.csv$")
_URI_RE = re.compile(r"\b(?:[A-Za-z][A-Za-z0-9+.-]*://|file:/{0,3})[^\s'\"<>]+", re.IGNORECASE)
_WINDOWS_PATH_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])[A-Z]:\\(?:[^\s'\"<>]+)")
_SYSTEM_ROOT_ALIASES = frozenset({Path("/etc"), Path("/tmp"), Path("/var")})


@dataclass(frozen=True)
class SessionExportRequest:
    session_id: str
    destination: Path | str
    include_raw: bool = True
    include_derived: bool = True


@dataclass(frozen=True)
class SessionExportResult:
    session_id: str
    destination: Path
    member_count: int
    total_bytes: int
    files: tuple[dict[str, Any], ...]


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _safe_member(rel: Path) -> bool:
    if (
        not rel.parts
        or any(part in ("", ".", "..") or "\\" in part or any(ord(char) < 32 for char in part) for part in rel.parts)
    ):
        return False
    if len(rel.parts) == 1:
        return rel.name in _ROOT_FILES
    if rel.parts == ("segments", "segment_index.jsonl"):
        return True
    if len(rel.parts) == 3 and rel.parts[0] == "segments" and rel.parts[1] in _STREAM_NAMES:
        match = _SEGMENT_FILE_RE.fullmatch(rel.name)
        return match is not None and match.group(1) == rel.parts[1]
    if len(rel.parts) == 2 and rel.parts[0] == "checkpoints":
        return _CHECKPOINT_FILE_RE.fullmatch(rel.name) is not None
    return False


def _safe_directory(rel: Path) -> bool:
    return (
        (len(rel.parts) == 1 and rel.name in _DIRS)
        or (
            len(rel.parts) == 2
            and rel.parts[0] == "segments"
            and rel.parts[1] in _STREAM_NAMES
        )
    )


def _enumerate(source: Path, include_raw: bool, include_derived: bool) -> list[tuple[Path, str]]:
    found: list[tuple[Path, str]] = []
    seen: set[str] = set()
    candidates: list[Path] = []
    for item in sorted(source.iterdir(), key=lambda p: p.name):
        if item.is_dir() and not item.is_symlink() and item.name in _DIRS:
            candidates.extend(sorted(item.rglob("*"), key=lambda p: p.as_posix()))
        else:
            candidates.append(item)
    for item in candidates:
        rel = item.relative_to(source)
        if item.is_symlink():
            raise ValueError(f"unsafe symlink in session source: {rel}")
        if item.is_dir():
            if _safe_directory(rel):
                continue
            if rel.parts[0] in _DIRS:
                raise ValueError(f"unexpected directory in allowlisted export tree: {rel}")
            continue
        if not item.is_file():
            raise ValueError(f"non-regular session member: {rel}")
        # Raw capture and durable evidence; derived analysis/report output can
        # be excluded independently by callers.
        is_raw = (rel.parts[0] in {"segments", "checkpoints"} or rel.name.startswith("brainflow_") or
                  rel.name in {"eeg.edf", "synthetic_truth.json", "synthetic_truth_hypnogram.csv"})
        is_core = rel.name in {"metadata.json", "manifest.json", "capture_chain.jsonl"}
        is_derived = not is_raw and not is_core
        if (is_derived and not include_derived) or (is_raw and not include_raw):
            continue
        if not _safe_member(rel):
            if len(rel.parts) > 1 and rel.parts[0] in _DIRS:
                raise ValueError(f"unexpected file in allowlisted export tree: {rel}")
            continue
        normalized = "/".join(rel.parts)
        if normalized in seen:
            raise ValueError(f"duplicate normalized export member: {normalized}")
        seen.add(normalized)
        found.append((item, normalized))
    return found


def _scoped_session(
    session: dict[str, Any],
    source: Path,
    copied_members: set[str],
) -> dict[str, Any]:
    keys = ("id", "label", "board", "board_id", "preset", "status", "requested_duration_s",
            "actual_duration_s", "started_at", "stopped_at", "stopped_early", "error",
            "created_at", "updated_at", "artifact_revision")
    out = {k: session.get(k) for k in keys if k in session}
    artifacts = []
    omitted_artifact_count = 0
    for artifact in session.get("artifacts", []):
        if not isinstance(artifact, dict):
            continue
        raw_path = Path(str(artifact.get("path", "")))
        candidate = raw_path if raw_path.is_absolute() else source / raw_path
        try:
            resolved = candidate.resolve()
            rel = resolved.relative_to(source).as_posix()
            unsafe = candidate.is_symlink() or not _inside(resolved, source)
        except (ValueError, OSError):
            unsafe = True
            rel = ""
        if unsafe or rel not in copied_members:
            omitted_artifact_count += 1
            continue
        artifacts.append({"kind": artifact.get("kind"), "path": rel, "metadata": _sanitize(artifact.get("metadata"))})
    clean = _sanitize(out)
    clean["artifacts"] = artifacts
    clean["omitted_artifact_count"] = omitted_artifact_count
    return clean


def _open_anchored_source(source_fd: int, relative_path: str) -> int:
    parts = Path(relative_path).parts
    if not parts or not _safe_member(Path(relative_path)):
        raise ValueError(f"unsafe export member path: {relative_path}")
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    current_fd = os.dup(source_fd)
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, directory_flags, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
        file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        return os.open(parts[-1], file_flags, dir_fd=current_fd)
    finally:
        os.close(current_fd)


def _open_directory_nofollow(path: Path) -> int:
    if not path.is_absolute():
        raise ValueError("directory anchor must be absolute")
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    current_fd = os.open(path.anchor, directory_flags)
    try:
        for part in path.parts[1:]:
            next_fd = os.open(part, directory_flags, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
        result = current_fd
        current_fd = -1
        return result
    finally:
        if current_fd >= 0:
            os.close(current_fd)


def _open_directory_below(root_fd: int, relative_path: Path) -> int:
    if relative_path.is_absolute() or any(part in {"", ".", ".."} for part in relative_path.parts):
        raise ValueError("unsafe directory path below anchor")
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    current_fd = os.dup(root_fd)
    try:
        for part in relative_path.parts:
            next_fd = os.open(part, directory_flags, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
        result = current_fd
        current_fd = -1
        return result
    finally:
        if current_fd >= 0:
            os.close(current_fd)


def _open_private_output(root_fd: int, relative_path: str) -> int:
    rel = Path(relative_path)
    if relative_path not in {"session.json", "export_manifest.json"} and not _safe_member(rel):
        raise ValueError(f"unsafe export output path: {relative_path}")
    parts = rel.parts
    if not parts or rel.is_absolute():
        raise ValueError(f"unsafe export output path: {relative_path}")
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    current_fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            try:
                os.mkdir(part, 0o700, dir_fd=current_fd)
            except FileExistsError:
                pass
            next_fd = os.open(part, directory_flags, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        return os.open(parts[-1], flags, 0o600, dir_fd=current_fd)
    finally:
        os.close(current_fd)


def _create_private_stage(parent_fd: int) -> tuple[str, int]:
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    for _ in range(100):
        stage_name = f".muse-session-export-{secrets.token_hex(8)}"
        try:
            os.mkdir(stage_name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            continue
        try:
            return stage_name, os.open(stage_name, directory_flags, dir_fd=parent_fd)
        except Exception:
            os.rmdir(stage_name, dir_fd=parent_fd)
            raise
    raise FileExistsError("could not reserve a unique export staging directory")


def _write_private_json_at(root_fd: int, relative_path: str, value: Any) -> None:
    payload = (json.dumps(value, sort_keys=True, indent=2) + "\n").encode("utf-8")
    descriptor = _open_private_output(root_fd, relative_path)
    with os.fdopen(descriptor, "wb", buffering=0) as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())


def _fsync_tree(directory_fd: int) -> None:
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    for name in os.listdir(directory_fd):
        current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if stat.S_ISDIR(current.st_mode):
            child_fd = os.open(name, directory_flags, dir_fd=directory_fd)
            try:
                _fsync_tree(child_fd)
            finally:
                os.close(child_fd)
        elif not stat.S_ISREG(current.st_mode):
            raise RuntimeError(f"unexpected staged export member: {name}")
    os.fsync(directory_fd)


def _fsync_parent(parent_fd: int) -> None:
    os.fsync(parent_fd)


def _rename_no_replace(parent_fd: int, source_name: str, destination_name: str) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    source = os.fsencode(source_name)
    destination = os.fsencode(destination_name)
    if sys.platform == "darwin" and hasattr(libc, "renameatx_np"):
        rename = libc.renameatx_np
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        result = rename(parent_fd, source, parent_fd, destination, 0x00000004)
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        rename = libc.renameat2
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        result = rename(parent_fd, source, parent_fd, destination, 0x00000001)
    else:
        raise OSError(errno.ENOTSUP, "atomic no-replace rename is unavailable on this platform")
    if result == 0:
        return
    error_number = ctypes.get_errno()
    if error_number in {errno.EEXIST, errno.ENOTEMPTY}:
        raise FileExistsError(error_number, "export destination already exists", destination_name)
    raise OSError(error_number, os.strerror(error_number), destination_name)


def _remove_tree_at(parent_fd: int, name: str, expected_identity: tuple[int, int] | None = None) -> bool:
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    identity = (current.st_dev, current.st_ino)
    if expected_identity is not None and identity != expected_identity:
        return False
    if not stat.S_ISDIR(current.st_mode):
        return False
    child_fd = os.open(name, directory_flags, dir_fd=parent_fd)
    try:
        for child_name in os.listdir(child_fd):
            child = os.stat(child_name, dir_fd=child_fd, follow_symlinks=False)
            if stat.S_ISDIR(child.st_mode):
                _remove_tree_at(child_fd, child_name)
            else:
                os.unlink(child_name, dir_fd=child_fd)
    finally:
        os.close(child_fd)
    os.rmdir(name, dir_fd=parent_fd)
    return True


def _has_existing_symlink_component(path: Path) -> bool:
    absolute = path if path.is_absolute() else Path.cwd() / path
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current /= part
        if (
            os.path.lexists(current)
            and current.is_symlink()
            and current not in _SYSTEM_ROOT_ALIASES
        ):
            return True
    return False


def _sanitize(value: Any, key: str = "") -> Any:
    """Keep catalog metadata useful while ensuring no host paths escape."""
    if any(token in key.lower() for token in ("path", "output_dir", "manifest", "url")):
        if isinstance(value, str) and value:
            candidate = Path(value)
            has_scheme = re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", value) is not None
            if (
                not candidate.is_absolute()
                and not value.startswith("~")
                and "\\" not in value
                and ".." not in candidate.parts
                and not has_scheme
            ):
                return value
        return None
    if isinstance(value, dict):
        result = {}
        for k, v in value.items():
            clean = _sanitize(v, str(k))
            if clean is not None:
                result[str(k)] = clean
        return result
    if isinstance(value, list):
        return [_sanitize(v, key) for v in value]
    if isinstance(value, str):
        if value.startswith(("/", "~")) or _WINDOWS_PATH_RE.match(value) or value.lower().startswith("file:"):
            return None
        redacted = _URI_RE.sub("<local-reference>", value)
        redacted = _WINDOWS_PATH_RE.sub("<local-path>", redacted)
        return re.sub(r"(?<![A-Za-z0-9_])/(?:[^\s'\"<>]+)", "<local-path>", redacted)
    return value


def _session_generation(session: dict[str, Any]) -> tuple[Any, ...]:
    jobs = tuple(
        sorted(
            (
                str(job.get("id") or ""),
                str(job.get("status") or ""),
                str(job.get("updated_at") or ""),
            )
            for job in session.get("jobs", [])
            if isinstance(job, dict)
        )
    )
    return (
        int(session.get("artifact_revision") or 0),
        str(session.get("updated_at") or ""),
        jobs,
    )


def _verify_source_hash(
    source_fd: int,
    relative_path: str,
    expected_stat: tuple[int, int, int, int, int],
) -> str:
    descriptor = _open_anchored_source(source_fd, relative_path)
    digest = hashlib.sha256()
    total = 0
    with os.fdopen(descriptor, "rb", buffering=0) as handle:
        opened = os.fstat(handle.fileno())
        observed = (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_nlink)
        if not stat.S_ISREG(opened.st_mode) or observed != expected_stat:
            raise RuntimeError(f"session member changed before verification: {relative_path}")
        while chunk := handle.read(1024 * 1024):
            total += len(chunk)
            if total > expected_stat[2] or total > MAX_EXPORT_FILE_BYTES:
                raise RuntimeError(f"session member grew during verification: {relative_path}")
            digest.update(chunk)
        after = os.fstat(handle.fileno())
        final = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_nlink)
        if total != expected_stat[2] or final != expected_stat:
            raise RuntimeError(f"session member changed during verification: {relative_path}")
    return digest.hexdigest()


def _copy_member(
    source_handle: Any,
    target_handle: Any,
    relative_path: str,
    expected_source_bytes: int,
) -> tuple[str, str, bool]:
    """Copy one member while stripping host paths from structured/text evidence."""

    source_digest = hashlib.sha256()
    output_digest = hashlib.sha256()
    source_bytes = 0
    transformed = relative_path.endswith((".json", ".jsonl"))
    if relative_path.endswith(".json"):
        if expected_source_bytes > MAX_STRUCTURED_FILE_BYTES:
            raise ValueError(f"structured export member exceeds transform limit: {relative_path}")
        payload = source_handle.read(MAX_STRUCTURED_FILE_BYTES + 1)
        source_bytes += len(payload)
        source_digest.update(payload)
        if len(payload) > MAX_STRUCTURED_FILE_BYTES:
            raise ValueError(f"structured export member exceeds transform limit: {relative_path}")
        try:
            value = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid JSON export member: {relative_path}") from exc
        output = (json.dumps(_sanitize(value), sort_keys=True, indent=2) + "\n").encode("utf-8")
        target_handle.write(output)
        output_digest.update(output)
    elif relative_path.endswith(".jsonl"):
        for raw_line in source_handle:
            source_bytes += len(raw_line)
            if source_bytes > expected_source_bytes or source_bytes > MAX_EXPORT_FILE_BYTES:
                raise ValueError(f"export member grew while reading: {relative_path}")
            source_digest.update(raw_line)
            if len(raw_line) > MAX_STRUCTURED_FILE_BYTES:
                raise ValueError(f"structured export line exceeds transform limit: {relative_path}")
            try:
                value = json.loads(raw_line.decode("utf-8"))
                output = (json.dumps(_sanitize(value), sort_keys=True) + "\n").encode("utf-8")
            except (UnicodeDecodeError, json.JSONDecodeError):
                output = (str(_sanitize(raw_line.decode("utf-8", errors="replace"))).rstrip("\n") + "\n").encode("utf-8")
            target_handle.write(output)
            output_digest.update(output)
    else:
        while chunk := source_handle.read(1024 * 1024):
            source_bytes += len(chunk)
            if source_bytes > expected_source_bytes or source_bytes > MAX_EXPORT_FILE_BYTES:
                raise ValueError(f"export member grew while reading: {relative_path}")
            source_digest.update(chunk)
            output_digest.update(chunk)
            target_handle.write(chunk)
    if source_bytes != expected_source_bytes:
        raise RuntimeError(f"export member size changed while reading: {relative_path}")
    return source_digest.hexdigest(), output_digest.hexdigest(), transformed


def export_session(
    store: LabStore,
    request: SessionExportRequest,
    *,
    revision_reader: Callable[[LabStore, str], object] | None = None,
) -> SessionExportResult:
    """Publish a private snapshot for a terminal catalog session."""
    session = store.get_session(request.session_id)
    if session is None:
        raise ValueError(f"unknown session: {request.session_id}")
    status = str(session.get("status", "")).lower()
    if status not in TERMINAL_SESSION_STATES:
        raise ValueError(f"session is not terminal: {status}")
    if any(str(job.get("status", "")).lower() in {"queued", "starting", "running", "active", "pending"}
           for job in session.get("jobs", [])):
        raise ValueError("session has an active job")
    root_input = Path(store.base_dir).expanduser()
    root_unresolved = root_input if root_input.is_absolute() else Path.cwd() / root_input
    root = root_unresolved.resolve()
    source_input = Path(str(session.get("output_dir", ""))).expanduser()
    source_unresolved = source_input if source_input.is_absolute() else root_unresolved / source_input
    if _has_existing_symlink_component(source_unresolved):
        raise ValueError("session source may not contain symlink components")
    source = source_unresolved.resolve()
    if source == root or not _inside(source, root) or not source.is_dir() or source.is_symlink():
        raise ValueError("session source is not a directory beneath recordings root")
    destination_input = Path(request.destination).expanduser()
    destination_unresolved = destination_input if destination_input.is_absolute() else Path.cwd() / destination_input
    if os.path.lexists(destination_unresolved) and destination_unresolved.is_symlink():
        raise FileExistsError(f"export destination already exists or is a symlink: {destination_unresolved}")
    if _has_existing_symlink_component(destination_unresolved):
        raise ValueError("export destination may not contain symlink components")
    destination = destination_unresolved.resolve()
    if not destination.name or any(ord(char) < 32 for char in destination.name):
        raise ValueError("export destination must have a safe directory name")
    if _inside(destination, root) or destination == root:
        raise ValueError("export destination must be outside recordings root")
    if os.path.lexists(destination_unresolved):
        raise FileExistsError(f"export destination already exists or is a symlink: {destination_unresolved}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if _has_existing_symlink_component(destination_unresolved):
        raise ValueError("export destination may not contain symlink components")
    if destination_unresolved.resolve() != destination:
        raise RuntimeError("export destination parent changed during setup")
    if revision_reader is None:
        def reader(current_store, current_id):
            return _session_generation(current_store.get_session(current_id) or {})
    else:
        reader = revision_reader
    source_root_stat = source.stat(follow_symlinks=False)
    source_root_identity = (source_root_stat.st_dev, source_root_stat.st_ino)
    before = reader(store, request.session_id)
    members = _enumerate(source, request.include_raw, request.include_derived)
    if len(members) > MAX_EXPORT_MEMBERS:
        raise ValueError("export member limit exceeded")
    total = 0
    source_stats: dict[str, tuple[int, int, int, int, int]] = {}
    for path, rel in members:
        source_stat = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(source_stat.st_mode) or source_stat.st_nlink != 1:
            raise ValueError(f"export source must be one regular, unlinked file: {rel}")
        size = source_stat.st_size
        if size > MAX_EXPORT_FILE_BYTES:
            raise ValueError(f"export file byte limit exceeded: {rel}")
        source_stats[rel] = (
            source_stat.st_dev,
            source_stat.st_ino,
            source_stat.st_size,
            source_stat.st_mtime_ns,
            source_stat.st_nlink,
        )
        total += size
        if total > MAX_EXPORT_BYTES:
            raise ValueError("export byte limit exceeded")
    planned_source_root = source.stat(follow_symlinks=False)
    if (planned_source_root.st_dev, planned_source_root.st_ino) != source_root_identity:
        raise RuntimeError("session directory changed while planning export")
    # Account for staging output plus JSON pretty-print expansion. Runtime byte
    # limits remain authoritative if a structured file expands more than this.
    required_free = max(total * 2, total + 4 * 1024 * 1024)
    if disk_usage(destination.parent).free < required_free:
        raise OSError("insufficient unallocated disk space for private snapshot")
    root_path_stat = root.stat(follow_symlinks=False)
    root_fd = _open_directory_nofollow(root)
    try:
        opened_root = os.fstat(root_fd)
        if (opened_root.st_dev, opened_root.st_ino) != (root_path_stat.st_dev, root_path_stat.st_ino):
            raise RuntimeError("recordings root changed before export")
        source_fd = _open_directory_below(root_fd, source.relative_to(root))
    finally:
        os.close(root_fd)
    parent_fd: int | None = None
    stage_fd: int | None = None
    stage_name: str | None = None
    stage_identity: tuple[int, int] | None = None
    published = False
    records: list[dict[str, Any]] = []
    output_total = 0
    try:
        opened_source_root = os.fstat(source_fd)
        if (
            not stat.S_ISDIR(opened_source_root.st_mode)
            or (opened_source_root.st_dev, opened_source_root.st_ino) != source_root_identity
        ):
            raise RuntimeError("session directory changed before export")
        parent_path_stat = destination.parent.stat(follow_symlinks=False)
        parent_fd = _open_directory_nofollow(destination.parent)
        opened_parent = os.fstat(parent_fd)
        parent_identity = (opened_parent.st_dev, opened_parent.st_ino)
        if not stat.S_ISDIR(opened_parent.st_mode) or parent_identity != (
            parent_path_stat.st_dev,
            parent_path_stat.st_ino,
        ):
            raise RuntimeError("export destination parent changed before staging")
        stage_name, stage_fd = _create_private_stage(parent_fd)
        staged = os.fstat(stage_fd)
        stage_identity = (staged.st_dev, staged.st_ino)
        for _src, rel in members:
            in_fd = _open_anchored_source(source_fd, rel)
            with os.fdopen(in_fd, "rb", buffering=0) as inp:
                opened = os.fstat(inp.fileno())
                if (
                    not stat.S_ISREG(opened.st_mode)
                    or opened.st_nlink != 1
                    or (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_nlink)
                    != source_stats[rel]
                ):
                    raise RuntimeError(f"session member changed before export: {rel}")
                out_fd = _open_private_output(stage_fd, rel)
                with os.fdopen(out_fd, "wb", buffering=0) as out:
                    source_sha256, output_sha256, transformed = _copy_member(
                        inp,
                        out,
                        rel,
                        opened.st_size,
                    )
                    out.flush()
                    os.fsync(out.fileno())
                    output_bytes = os.fstat(out.fileno()).st_size
                after = os.fstat(inp.fileno())
                if (
                    not stat.S_ISREG(after.st_mode)
                    or after.st_nlink != 1
                    or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_nlink)
                    != source_stats[rel]
                ):
                    raise RuntimeError(f"session member changed during export: {rel}")
            record = {
                "path": rel,
                "bytes": output_bytes,
                "sha256": output_sha256,
                "source_sha256": source_sha256,
            }
            if transformed:
                record["transform"] = "local_paths_removed"
            records.append(record)
            output_total += int(record["bytes"])
            if output_total > MAX_EXPORT_BYTES:
                raise ValueError("export output byte limit exceeded")
        copied_members = {str(record["path"]) for record in records}
        scoped = _scoped_session(session, source, copied_members)
        _write_private_json_at(stage_fd, "session.json", scoped)
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "tool": TOOL_VERSION,
            "private_snapshot": True,
            "scope": "terminal_session_part",
            "session_id": request.session_id,
            "include_raw": request.include_raw,
            "include_derived": request.include_derived,
            "created_at": utc_now_iso(),
            "member_count": len(records),
            "total_bytes": output_total,
            "member_count_note": "Counts copied source files only; excludes session.json and export_manifest.json.",
            "files": records,
            "source_revision": {
                "artifact_revision": int(session.get("artifact_revision") or 0),
                "updated_at": str(session.get("updated_at") or ""),
            },
            "warning": "Private sleep and sensor data; not a restorable backup or support attachment.",
        }
        _write_private_json_at(stage_fd, "export_manifest.json", manifest)
        if reader(store, request.session_id) != before:
            raise RuntimeError("session changed during export; no snapshot published")
        current_source_root = source.stat(follow_symlinks=False)
        if (current_source_root.st_dev, current_source_root.st_ino) != source_root_identity:
            raise RuntimeError("session directory changed during export")
        final_members = _enumerate(source, request.include_raw, request.include_derived)
        final_stats: dict[str, tuple[int, int, int, int, int]] = {}
        for path, rel in final_members:
            current_stat = path.stat(follow_symlinks=False)
            if not stat.S_ISREG(current_stat.st_mode) or current_stat.st_nlink != 1:
                raise RuntimeError(f"session member type changed during export: {rel}")
            final_stats[rel] = (
                current_stat.st_dev,
                current_stat.st_ino,
                current_stat.st_size,
                current_stat.st_mtime_ns,
                current_stat.st_nlink,
            )
        if final_stats != source_stats:
            raise RuntimeError("session files changed during export; no snapshot published")
        expected_hashes = {str(record["path"]): str(record["source_sha256"]) for record in records}
        for rel, expected_stat in source_stats.items():
            if _verify_source_hash(source_fd, rel, expected_stat) != expected_hashes[rel]:
                raise RuntimeError(f"session member content changed during export: {rel}")
        current_source_root = source.stat(follow_symlinks=False)
        if (current_source_root.st_dev, current_source_root.st_ino) != source_root_identity:
            raise RuntimeError("session directory changed during export")
        _fsync_tree(stage_fd)
        if reader(store, request.session_id) != before:
            raise RuntimeError("session changed before export publication; no snapshot published")
        current_parent = destination.parent.stat(follow_symlinks=False)
        if (current_parent.st_dev, current_parent.st_ino) != parent_identity:
            raise RuntimeError("export destination parent changed during staging")
        _rename_no_replace(parent_fd, stage_name, destination.name)
        published = True
        current_parent = destination.parent.stat(follow_symlinks=False)
        if (current_parent.st_dev, current_parent.st_ino) != parent_identity:
            raise RuntimeError("export destination parent changed during publication")
        published_stat = os.stat(destination.name, dir_fd=parent_fd, follow_symlinks=False)
        if (published_stat.st_dev, published_stat.st_ino) != stage_identity:
            raise RuntimeError("published export identity changed before durability check")
        _fsync_parent(parent_fd)
    except Exception:
        if not published and parent_fd is not None and stage_identity is not None:
            if stage_name is not None:
                try:
                    _remove_tree_at(parent_fd, stage_name, stage_identity)
                except OSError:
                    pass
        raise
    finally:
        if stage_fd is not None:
            os.close(stage_fd)
        if parent_fd is not None:
            os.close(parent_fd)
        os.close(source_fd)
    return SessionExportResult(
        request.session_id,
        destination,
        len(records),
        sum(int(record["bytes"]) for record in records),
        tuple(records),
    )


export_session_part = export_session
