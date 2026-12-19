"""Incremental progress evidence reader for recorder subprocesses."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


_MARKERS = (
    "Stream started",
    "Found Muse device",
    "Connected to Muse Device",
)


class RecorderProgressReader:
    """Read recorder log/index progress without rereading growing files.

    The returned mapping intentionally matches the legacy server progress
    state. A file replacement or truncation resets only that file's parser and
    aggregate, so a newly-created recorder part cannot inherit old evidence.
    """

    def __init__(self, session_dir: Path, log_file: Path) -> None:
        self.session_dir = session_dir
        self.log_file = log_file
        self.segment_index = session_dir / "segments" / "segment_index.jsonl"
        self._log_identity: tuple[int, int] | None = None
        self._log_offset = 0
        self._log_partial = ""
        self._log_markers = {marker: False for marker in _MARKERS}
        self._index_identity: tuple[int, int] | None = None
        self._index_offset = 0
        self._index_partial = ""
        self._default_count = 0
        self._last_segment = 0
        self._sample_total = 0

    def read(self) -> dict[str, Any]:
        log_stat = self._read_log()
        index_stat = self._read_index()
        if index_stat is not None and index_stat.st_size > 0:
            default_signature = (
                ("default_segments", self._default_count, self._last_segment, self._sample_total)
                if self._default_count
                else None
            )
            return {
                "source": "segments",
                "has_durable_segments": True,
                "has_default_segments": default_signature is not None,
                "default_signature": default_signature,
                "signature": ("segments", index_stat.st_size, index_stat.st_mtime_ns),
                **self._marker_state(),
            }
        if log_stat is None:
            return {
                "source": "none",
                "has_durable_segments": False,
                "has_default_segments": False,
                "default_signature": None,
                "signature": ("none", 0, 0),
                **self._marker_state(),
            }
        return {
            "source": "log",
            "has_durable_segments": False,
            "has_default_segments": False,
            "default_signature": None,
            "signature": ("log", log_stat.st_size, log_stat.st_mtime_ns),
            **self._marker_state(),
        }

    def _marker_state(self) -> dict[str, bool]:
        return {
            "has_stream_started": self._log_markers["Stream started"],
            "has_found_muse_device": self._log_markers["Found Muse device"],
            "has_connected_muse_device": self._log_markers["Connected to Muse Device"],
        }

    def _read_log(self) -> os.stat_result | None:
        try:
            stat_result = self.log_file.stat()
        except OSError:
            return None
        identity = (stat_result.st_dev, stat_result.st_ino)
        if self._log_identity != identity or stat_result.st_size < self._log_offset:
            self._log_identity = identity
            self._log_offset = 0
            self._log_partial = ""
            self._log_markers = {marker: False for marker in _MARKERS}
        try:
            with self.log_file.open("r", encoding="utf-8", errors="replace") as handle:
                handle.seek(self._log_offset)
                chunk = handle.read()
                self._log_offset = handle.tell()
        except (OSError, UnicodeError):
            return stat_result
        text = self._log_partial + chunk
        lines = text.split("\n")
        self._log_partial = lines.pop() if lines else ""
        scan = "\n".join(lines)
        # Retain a short suffix so a marker split over two writes is found.
        scan += "\n" + self._log_partial
        for marker in _MARKERS:
            if marker in scan:
                self._log_markers[marker] = True
        if len(self._log_partial) > max(map(len, _MARKERS)):
            self._log_partial = self._log_partial[-max(map(len, _MARKERS)) :]
        return stat_result

    def _read_index(self) -> os.stat_result | None:
        try:
            stat_result = self.segment_index.stat()
        except OSError:
            return None
        identity = (stat_result.st_dev, stat_result.st_ino)
        if self._index_identity != identity or stat_result.st_size < self._index_offset:
            self._index_identity = identity
            self._index_offset = 0
            self._index_partial = ""
            self._default_count = 0
            self._last_segment = 0
            self._sample_total = 0
        try:
            with self.segment_index.open("r", encoding="utf-8", errors="replace") as handle:
                handle.seek(self._index_offset)
                chunk = handle.read()
                self._index_offset = handle.tell()
        except (OSError, UnicodeError):
            return stat_result
        lines = (self._index_partial + chunk).split("\n")
        self._index_partial = lines.pop() if lines else ""
        for line in lines:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict) or row.get("stream_kind") != "default":
                continue
            self._default_count += 1
            try:
                self._last_segment = max(self._last_segment, int(row.get("segment_index") or 0))
                self._sample_total += int(row.get("sample_count") or 0)
            except (TypeError, ValueError):
                continue
        return stat_result
