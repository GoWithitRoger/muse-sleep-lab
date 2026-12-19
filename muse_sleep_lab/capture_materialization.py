"""Materialize stable capture artifacts from durable BrainFlow segments.

This module owns the boundary between append-only acquisition evidence and
downstream consumers. Analysis asks for a stable capture snapshot; it does not
need to understand the segment index, BrainFlow CSV layout, or derived-artifact
failure policy.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import numpy as np
from brainflow.data_filter import DataFilter

from .quality import build_signal_quality_summary
from .session_metadata import write_json_atomically
from .timeutils import utc_now_iso

SEGMENT_DIR = "segments"
SEGMENT_INDEX_FILE = "segment_index.jsonl"
PARTIAL_ANALYSIS_DIR = "partial_analysis"
# Assembled BrainFlow CSVs are derived from the durable segments and are
# stored gzip-compressed (docs/adr/0002-compressed-derived-capture-artifacts.md).
# Segments themselves stay plain BrainFlow CSV.
COMPRESSED_SUFFIX = ".gz"
COMPRESSION_LEVEL = 6
STREAM_OUTPUTS = {
    "default": ("brainflow_eeg.csv.gz", "brainflow_eeg_csv"),
    "auxiliary": ("brainflow_imu.csv.gz", "brainflow_imu_csv"),
    "ancillary": ("brainflow_ancillary.csv.gz", "brainflow_ancillary_csv"),
}

# Analysis reads only the EEG stream. Older snapshots also hold a copied IMU
# file, which PRUNABLE_SNAPSHOT_FILES keeps prunable.
SNAPSHOT_STREAMS = frozenset({"default"})

AssemblyHeartbeat = Callable[[str, dict[str, Any]], None]


@dataclass(frozen=True)
class CaptureMaterialization:
    """Stable, read-only capture input prepared for downstream analysis."""

    path: Path
    source_session_dir: Path
    created_at: str
    outputs: dict[str, str]
    segment_counts: dict[str, int]
    sample_count: int
    provenance: dict[str, Any]

    def as_result(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "source_session_dir": str(self.source_session_dir),
            "created_at": self.created_at,
            "outputs": self.outputs,
            "segment_counts": self.segment_counts,
            "sample_count": self.sample_count,
            "provenance": self.provenance,
        }


def materialize_capture_for_analysis(
    source_session_dir: Path | str,
    *,
    run_id: str | None = None,
) -> CaptureMaterialization:
    """Create an immutable, indexed-segment-only snapshot for analysis.

    The active source session and catalog are never mutated. A valid assembled
    EEG CSV is the success criterion; signal-quality and EDF generation remain
    best effort and record their failures in snapshot metadata.
    """

    source_path = Path(source_session_dir).expanduser()
    if source_path.is_symlink() or not source_path.is_dir():
        raise RuntimeError("The source session directory is missing or is a symbolic link.")
    source_path = source_path.resolve()
    metadata = _read_json(source_path / "metadata.json")
    if not metadata:
        raise RuntimeError("Session metadata could not be read; no safe in-progress snapshot can be built.")
    board_id = _as_int(metadata.get("board_id"))
    if board_id is None:
        raise RuntimeError("Session metadata has no board_id; no safe in-progress snapshot can be built.")

    source_session_id = str(metadata.get("session_id") or source_path.name)
    paths = indexed_complete_segment_paths(
        source_path,
        expected_session_id=source_session_id,
        expected_board_id=board_id,
    )
    if not paths["default"]:
        raise RuntimeError("No complete durable EEG segments are available yet; wait for the next recorder checkpoint.")

    created_at = utc_now_iso()
    snapshot_id = _snapshot_id(run_id, created_at)
    snapshot_root = source_path / PARTIAL_ANALYSIS_DIR
    snapshot_path = snapshot_root / snapshot_id
    staging_path = snapshot_root / f".{snapshot_id}.tmp-{uuid.uuid4().hex[:8]}"
    if snapshot_root.is_symlink():
        raise RuntimeError("The partial-analysis directory cannot be a symbolic link.")
    snapshot_root.mkdir(parents=True, exist_ok=True)
    if snapshot_root.resolve().parent != source_path:
        raise RuntimeError("The partial-analysis directory escaped the source session.")
    staging_path.mkdir(mode=0o700)

    manifest = _read_json(source_path / "manifest.json")
    manifest_session = _as_dict(manifest.get("session"))
    source_status = str(manifest_session.get("status") or metadata.get("status") or "") or None
    source_errors = json.loads(json.dumps(metadata.get("errors") if isinstance(metadata.get("errors"), list) else []))
    provenance: dict[str, Any] = {
        "kind": "analysis_snapshot",
        "materialized_at": created_at,
        "run_id": run_id,
        "source_session_id": source_session_id,
        "source_session_dir": str(source_path),
        "source_status": source_status,
        "source_started_at_iso": metadata.get("started_at_iso"),
        "source_stopped_at_iso": metadata.get("stopped_at_iso"),
        "source_errors": source_errors,
        "segment_index": str(Path(SEGMENT_DIR) / SEGMENT_INDEX_FILE),
        "indexed_complete_segments_only": True,
    }

    try:
        snapshot_metadata = json.loads(json.dumps(metadata))
        snapshot_metadata["analysis_scope"] = "partial_in_progress"
        snapshot_metadata["materialization"] = provenance
        errors = snapshot_metadata.get("errors")
        if not isinstance(errors, list):
            errors = []
        snapshot_metadata["errors"] = errors

        outputs: dict[str, str] = {}
        files: dict[str, str] = {}
        summaries: dict[str, dict[str, int]] = {}
        segment_counts = {stream: len(stream_paths) for stream, stream_paths in paths.items()}
        provenance["included_segment_counts"] = dict(segment_counts)
        provenance["segment_cutoff"] = {
            stream: _segment_cutoff(source_path, stream_paths)
            for stream, stream_paths in paths.items()
        }
        for stream_name, (filename, output_key) in STREAM_OUTPUTS.items():
            stream_paths = paths[stream_name]
            # Analysis reads EEG (EDF, timestamps) only; IMU and ancillary stay
            # in the durable segments and the part's root files.
            if not stream_paths or stream_name not in SNAPSHOT_STREAMS:
                continue
            summary = assemble_brainflow_csv(
                stream_paths,
                staging_path / filename,
                snapshot_metadata,
                f"analysis_snapshot_{stream_name}",
                board_id=board_id,
                stream_name=stream_name,
                strict=True,
            )
            if summary["sample_count"] <= 0:
                continue
            summaries[stream_name] = summary
            files[output_key] = filename
            outputs[output_key] = str(snapshot_path / filename)

        for stream_name in summaries:
            filename = STREAM_OUTPUTS[stream_name][0]
            _link_if_identical(staging_path / filename, source_path / filename)

        default_summary = summaries.get("default")
        eeg_file = staging_path / STREAM_OUTPUTS["default"][0]
        if not default_summary or eeg_file.is_symlink() or not eeg_file.is_file():
            raise RuntimeError("Durable EEG segments could not be assembled for partial analysis.")

        eeg_data = read_brainflow_csv(eeg_file, snapshot_metadata, "analysis_snapshot_default")
        if not eeg_data.size or eeg_data.shape[1] < 2:
            raise RuntimeError("The assembled EEG snapshot could not be read or contained fewer than two samples.")

        snapshot_metadata["data_summary"] = {
            # Only the EEG stream is assembled into a snapshot; the auxiliary and
            # ancillary streams stay in the source session and are counted by segment.
            "default": default_summary,
            "checkpoint_segments": segment_counts["default"],
            "auxiliary_segments": segment_counts["auxiliary"],
            "ancillary_segments": segment_counts["ancillary"],
        }

        # Import lazily so recording can use the shared bounded CSV assembler
        # without creating a module import cycle.
        from .recording import eeg_capture_summary_from_counts, eeg_rows_for_export, export_eeg_edf

        eeg_rows, _eeg_names, _sampling_rate = eeg_rows_for_export(eeg_data, board_id, False)
        if not eeg_rows:
            raise RuntimeError("The assembled capture did not contain a usable EEG channel.")

        snapshot_metadata["capture_summary"] = eeg_capture_summary_from_counts(
            default_summary["sample_count"], board_id, snapshot_metadata
        )
        snapshot_metadata["actual_duration_s"] = snapshot_metadata["capture_summary"]["eeg_capture_duration_s"]
        provenance["sample_count"] = default_summary["sample_count"]

        try:
            _write_signal_quality(staging_path, snapshot_metadata, board_id, eeg_data)
        except Exception as exc:
            errors.append({"at": utc_now_iso(), "stage": "analysis_snapshot_signal_quality", "error": str(exc)})
        else:
            if (staging_path / "signal_quality.json").is_file():
                files["signal_quality_json"] = "signal_quality.json"
                outputs["signal_quality_json"] = str(snapshot_path / "signal_quality.json")

        edf_temporary = staging_path / ".eeg.tmp.edf"
        edf_final = staging_path / "eeg.edf"
        try:
            edf = export_eeg_edf(
                eeg_data=eeg_data,
                board_id=board_id,
                started_at_iso=str(snapshot_metadata.get("started_at_iso") or created_at),
                out_file=edf_temporary,
                include_other=False,
            )
            publish_edf_atomically(edf_temporary, edf_final)
        except Exception as exc:
            for incomplete_edf in (edf_temporary, edf_final):
                try:
                    incomplete_edf.unlink(missing_ok=True)
                except OSError as cleanup_exc:
                    errors.append(
                        {
                            "at": utc_now_iso(),
                            "stage": "analysis_snapshot_cleanup_eeg_edf",
                            "error": str(cleanup_exc),
                        }
                    )
            errors.append({"at": utc_now_iso(), "stage": "analysis_snapshot_export_eeg_edf", "error": str(exc)})
        else:
            edf["edf_file"] = str(snapshot_path / "eeg.edf")
            files["eeg_edf"] = "eeg.edf"
            outputs["eeg_edf"] = str(snapshot_path / "eeg.edf")
            snapshot_metadata["edf"] = edf

        snapshot_metadata["files"] = files
        write_json_atomically(staging_path / "metadata.json", snapshot_metadata)
        write_json_atomically(
            staging_path / "manifest.json",
            {
                "schema_version": 1,
                "updated_at": utc_now_iso(),
                "session": {
                    "id": provenance["source_session_id"],
                    "status": "partial_in_progress",
                    "output_dir": str(snapshot_path),
                    "source_output_dir": str(source_path),
                    "source_status": source_status,
                    "artifacts": [],
                },
            },
        )
        outputs["metadata"] = str(snapshot_path / "metadata.json")
        outputs["manifest"] = str(snapshot_path / "manifest.json")
        _publish_snapshot(staging_path, snapshot_path, snapshot_root)
        return CaptureMaterialization(
            path=snapshot_path,
            source_session_dir=source_path,
            created_at=created_at,
            outputs=outputs,
            segment_counts=segment_counts,
            sample_count=default_summary["sample_count"],
            provenance=provenance,
        )
    except Exception:
        shutil.rmtree(staging_path, ignore_errors=True)
        raise


def indexed_complete_segment_paths(
    session_dir: Path,
    *,
    expected_session_id: str,
    expected_board_id: int,
) -> dict[str, list[Path]]:
    """Return only safe, complete paths published in the segment index."""

    grouped: dict[str, list[tuple[float, int, Path]]] = {stream: [] for stream in STREAM_OUTPUTS}
    seen: dict[str, set[Path]] = {stream: set() for stream in STREAM_OUTPUTS}
    index_file = session_dir / SEGMENT_DIR / SEGMENT_INDEX_FILE
    if index_file.is_symlink():
        return {stream: [] for stream in STREAM_OUTPUTS}
    try:
        index_text = index_file.read_text(encoding="utf-8")
    except OSError:
        return {stream: [] for stream in STREAM_OUTPUTS}
    lines = index_text.splitlines()
    for line_number, line in enumerate(lines, start=1):
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            # The recorder appends and fsyncs one JSONL row. A reader can catch
            # only the final row mid-append; earlier malformed rows, or a final
            # row already terminated by a newline, are durable corruption.
            if line_number == len(lines) and not index_text.endswith("\n"):
                continue
            raise RuntimeError(f"Durable segment index row {line_number} is malformed: {exc}") from exc
        if not isinstance(row, dict) or row.get("complete") is not True:
            continue
        stream_name, segment_index, path = validate_complete_segment_row(
            session_dir,
            row,
            expected_session_id=expected_session_id,
            expected_board_id=expected_board_id,
            line_number=line_number,
        )
        if path in seen[stream_name]:
            raise RuntimeError(f"Complete durable segment index row {line_number} duplicates a segment path.")
        seen[stream_name].add(path)
        first_timestamp = _as_float(row.get("first_brainflow_timestamp"))
        if first_timestamp is None:
            first_timestamp = _as_float(row.get("first_timestamp"))
        sort_timestamp = first_timestamp if first_timestamp is not None else float(segment_index)
        grouped[stream_name].append((sort_timestamp, segment_index, path))
    return {
        stream: [path for _, _, path in sorted(items, key=lambda item: (item[0], item[1]))]
        for stream, items in grouped.items()
    }


def validate_complete_segment_row(
    session_dir: Path,
    row: dict[str, Any],
    *,
    expected_session_id: str,
    expected_board_id: int,
    line_number: int | None = None,
) -> tuple[str, int, Path]:
    """Validate one indexed segment against the canonical capture identity."""

    row_label = f" row {line_number}" if line_number is not None else ""
    stream_name = str(row.get("stream_kind") or "")
    relative_path = row.get("relative_path")
    segment_index = row.get("segment_index")
    if (
        stream_name not in STREAM_OUTPUTS
        or not isinstance(relative_path, str)
        or not isinstance(segment_index, int)
        or isinstance(segment_index, bool)
        or segment_index < 1
    ):
        raise RuntimeError(f"Complete durable segment index{row_label} has invalid identity fields.")
    if row.get("session_id") != expected_session_id or _as_int(row.get("board_id")) != expected_board_id:
        raise RuntimeError(f"Complete durable segment index{row_label} belongs to a different capture.")
    expected_path = Path(SEGMENT_DIR) / stream_name / f"brainflow_{stream_name}_segment_{segment_index:06d}.csv"
    if Path(relative_path) != expected_path:
        raise RuntimeError(
            f"Complete durable segment index{row_label} does not match the canonical {stream_name} segment path."
        )
    if _path_has_symlink(session_dir, expected_path):
        raise RuntimeError(f"Complete durable segment index{row_label} traverses a symbolic link.")
    raw_path = session_dir / expected_path
    try:
        path = raw_path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise RuntimeError(f"Complete durable segment index{row_label} has an unreadable path: {exc}") from exc
    session_root = session_dir.resolve()
    if not _is_relative_to(path, session_root) or not path.is_file():
        raise RuntimeError(f"Complete durable segment index{row_label} is missing its canonical segment file.")
    if path.stat().st_size <= 0:
        raise RuntimeError(f"Complete durable segment index{row_label} points to an empty segment file.")
    return stream_name, segment_index, path


def assemble_brainflow_csv(
    paths: list[Path],
    out_file: Path,
    metadata: dict[str, Any],
    label: str,
    *,
    board_id: int | None = None,
    stream_name: str = "default",
    heartbeat: AssemblyHeartbeat | None = None,
    strict: bool = False,
) -> dict[str, int]:
    """Stream ordered segment files into one atomic BrainFlow CSV."""

    if not is_compressed_csv(out_file):
        raise ValueError(f"Assembled BrainFlow CSVs are stored gzip-compressed; {out_file.name} must end in {COMPRESSED_SUFFIX}.")
    summary = {"row_count": 0, "sample_count": 0}
    tmp_file = out_file.with_name(f".{out_file.name}.tmp")
    try:
        tmp_file.unlink(missing_ok=True)
    except OSError as exc:
        _append_error(metadata, f"prepare_final_csv:{label}", exc)
        if strict:
            raise RuntimeError(f"Could not prepare {stream_name} materialization output: {exc}") from exc
        return summary
    mode = "w"
    seen_timestamps = np.empty(0, dtype=np.float64)
    for completed_segments, path in enumerate(paths, start=1):
        written_size: int | None = None
        segment_timestamps = seen_timestamps
        try:
            if heartbeat is not None:
                heartbeat(
                    "final_csv_segment_read",
                    {
                        "stream": stream_name,
                        "completed_segments": completed_segments - 1,
                        "total_segments": len(paths),
                        "sample_count": summary["sample_count"],
                    },
                )
            data = DataFilter.read_file(str(path))
            if data.size == 0 or data.shape[1] == 0:
                if strict:
                    raise RuntimeError(f"Complete {stream_name} segment {path.name} contained no samples.")
                continue
            if summary["row_count"] and int(data.shape[0]) != summary["row_count"]:
                raise RuntimeError(f"Segment row count {data.shape[0]} did not match {summary['row_count']}.")
            if board_id is not None:
                timestamp_row = _timestamp_row_for_stream(metadata, stream_name, int(data.shape[0]))
                if timestamp_row is not None:
                    data, segment_timestamps = _drop_duplicate_timestamp_columns(data, timestamp_row, seen_timestamps)
                    if data.size == 0 or data.shape[1] == 0:
                        continue
            written_size = tmp_file.stat().st_size if mode == "a" else 0
            DataFilter.write_file(np.ascontiguousarray(data, dtype=np.float64), str(tmp_file), mode)
        except Exception as exc:
            _append_error(metadata, f"assemble_final_csv:{label}", exc, path=path)
            if strict:
                raise RuntimeError(f"Could not materialize complete {stream_name} segment {path.name}: {exc}") from exc
            if written_size is None:
                continue
            # A failed write may have left a torn segment in the output. Roll
            # back to the last complete segment, or publish nothing.
            try:
                if written_size:
                    os.truncate(tmp_file, written_size)
                else:
                    tmp_file.unlink(missing_ok=True)
            except OSError as rollback_exc:
                _append_error(metadata, f"rollback_final_csv:{label}", rollback_exc, path=path)
                try:
                    tmp_file.unlink(missing_ok=True)
                except OSError:
                    pass
                return {"row_count": 0, "sample_count": 0}
            continue
        seen_timestamps = segment_timestamps
        summary["row_count"] = int(data.shape[0])
        summary["sample_count"] += int(data.shape[1])
        if heartbeat is not None:
            heartbeat(
                "final_csv_segment_written",
                {
                    "stream": stream_name,
                    "completed_segments": completed_segments,
                    "total_segments": len(paths),
                    "sample_count": summary["sample_count"],
                },
            )
        mode = "a"
    if summary["sample_count"] == 0:
        try:
            tmp_file.unlink(missing_ok=True)
        except OSError as exc:
            _append_error(metadata, f"cleanup_final_csv:{label}", exc)
            if strict:
                raise RuntimeError(f"Could not clean up the empty {stream_name} materialization output: {exc}") from exc
        return summary
    published = False
    compressed_tmp = out_file.with_name(f".{out_file.name}.gztmp")
    try:
        _gzip_file(tmp_file, compressed_tmp)
        tmp_file.unlink()
        compressed_tmp.replace(out_file)
        published = True
        _fsync_directory(out_file.parent)
    except OSError as exc:
        _append_error(metadata, f"finalize_csv:{label}", exc)
        for leftover in (tmp_file, compressed_tmp):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass
        if published:
            try:
                out_file.unlink(missing_ok=True)
                _fsync_directory(out_file.parent)
            except OSError as cleanup_exc:
                _append_error(metadata, f"cleanup_published_csv:{label}", cleanup_exc, path=out_file)
        if strict:
            raise RuntimeError(f"Could not publish the {stream_name} materialization output: {exc}") from exc
        return {"row_count": 0, "sample_count": 0}
    return summary


def is_compressed_csv(path: Path) -> bool:
    return path.name.endswith(COMPRESSED_SUFFIX)


def read_brainflow_file(path: Path) -> np.ndarray:
    """Read an assembled, gzip-compressed BrainFlow CSV as ``(rows, samples)``."""

    if not is_compressed_csv(path):
        raise ValueError(f"Assembled BrainFlow CSVs are stored gzip-compressed; {path.name} is not.")
    import pandas as pd

    frame = pd.read_csv(
        path,
        sep="\t",
        header=None,
        dtype=np.float64,
        compression="gzip",
        float_precision="round_trip",
    )
    return np.ascontiguousarray(frame.to_numpy(dtype=np.float64).T)


def read_brainflow_csv(path: Path, metadata: dict[str, Any], label: str) -> np.ndarray:
    """Read a BrainFlow CSV while recording a structured materialization error."""

    try:
        return read_brainflow_file(path)
    except Exception as exc:
        _append_error(metadata, f"read_final_csv:{label}", exc, path=path)
        return np.empty((0, 0))


def write_compressed_brainflow_csv(data: np.ndarray, out_file: Path) -> bool:
    """Atomically write in-memory BrainFlow data as a gzip-compressed CSV."""

    if data.size == 0 or data.shape[1] == 0:
        return False
    out_file.parent.mkdir(parents=True, exist_ok=True)
    plain_tmp = out_file.with_name(f".{out_file.name}.tmp")
    compressed_tmp = out_file.with_name(f".{out_file.name}.gztmp")
    try:
        DataFilter.write_file(np.ascontiguousarray(data, dtype=np.float64), str(plain_tmp), "w")
        _gzip_file(plain_tmp, compressed_tmp)
        compressed_tmp.replace(out_file)
    finally:
        plain_tmp.unlink(missing_ok=True)
        compressed_tmp.unlink(missing_ok=True)
    try:
        _fsync_directory(out_file.parent)
    except OSError:
        # The file itself is fsynced and published; directory durability is
        # best effort here, as it was for the plain in-memory CSV writer.
        pass
    return True


def _link_if_identical(staged: Path, original: Path) -> None:
    """Replace ``staged`` with a hard link to ``original`` when their bytes match.

    A finished part's snapshot usually assembles the same indexed segments
    as its root CSV, and compression is deterministic, so the snapshot need
    not hold a second copy. Both files are only ever replaced by rename,
    never rewritten in place, so sharing an inode cannot leak a change.
    """

    if original.is_symlink() or not original.is_file():
        return
    if original.stat().st_size != staged.stat().st_size or _file_sha256(original) != _file_sha256(staged):
        return
    link = staged.with_name(f".{staged.name}.link")
    try:
        os.link(original, link)
        link.replace(staged)
    except OSError:
        # Linking only saves space; the staged copy is already correct.
        link.unlink(missing_ok=True)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _gzip_file(source: Path, destination: Path) -> None:
    """Compress ``source`` into ``destination`` and fsync the result."""

    with source.open("rb") as reader, destination.open("wb") as raw:
        # mtime=0 keeps identical inputs byte-identical across runs.
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=COMPRESSION_LEVEL, mtime=0) as writer:
            shutil.copyfileobj(reader, writer, 1024 * 1024)
        raw.flush()
        os.fsync(raw.fileno())


def _write_signal_quality(snapshot_path: Path, metadata: dict[str, Any], board_id: int, eeg_data: np.ndarray) -> None:
    from .recording import eeg_rows_for_export

    rows, channel_names, sfreq = eeg_rows_for_export(eeg_data, board_id, False)
    if not rows:
        return
    signal_quality = build_signal_quality_summary(
        eeg_data[rows, :],
        channel_names,
        session_id=str(metadata.get("session_id") or snapshot_path.name),
        sample_rate_hz=sfreq,
        source={
            "brainflow_rows": rows,
            "artifact": "brainflow_eeg.csv.gz",
            "analysis_scope": "partial_in_progress",
        },
    )
    write_json_atomically(snapshot_path / "signal_quality.json", signal_quality)
    metadata["signal_quality"] = {
        "file": "signal_quality.json",
        "quality": signal_quality["overall"]["quality"],
        "score": signal_quality["overall"]["score"],
        "channel_count": signal_quality["overall"]["channel_count"],
        "analysis_scope": "partial_in_progress",
    }


def _timestamp_row_for_stream(metadata: dict[str, Any], stream_name: str, row_count: int) -> int | None:
    channel_map = _as_dict(metadata.get("channel_map"))
    stream = _as_dict(channel_map.get(stream_name))
    channels = stream.get("timestamp_channel")
    if not isinstance(channels, list) or not channels:
        return None
    row = channels[0]
    return row if isinstance(row, int) and 0 <= row < row_count else None


def _drop_duplicate_timestamp_columns(
    data: np.ndarray, timestamp_row: int, seen: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Drop columns whose timestamp was already written; return kept data and the updated seen set.

    Segments arrive in timestamp order, so remembered timestamps older than
    this segment's earliest one cannot recur and are discarded. This keeps the
    working set to roughly one segment's overlap instead of the whole night.
    The caller commits the returned seen set only after the write succeeds.
    """
    timestamps = data[timestamp_row, :]
    finite = np.isfinite(timestamps)
    if not finite.any():
        return data, seen
    seen = seen[seen >= timestamps[finite].min()]
    keep = np.ones(timestamps.size, dtype=bool)
    finite_indices = np.flatnonzero(finite)
    _, first_indices = np.unique(timestamps[finite], return_index=True)
    first_occurrence = np.zeros(finite_indices.size, dtype=bool)
    first_occurrence[first_indices] = True
    keep[finite_indices] = first_occurrence & ~np.isin(timestamps[finite], seen)
    kept = timestamps[keep & finite]
    return data[:, keep], np.union1d(seen, kept)


def _append_error(metadata: dict[str, Any], stage: str, exc: Exception, *, path: Path | None = None) -> None:
    errors = metadata.get("errors")
    if not isinstance(errors, list):
        errors = []
        metadata["errors"] = errors
    entry: dict[str, Any] = {"at": utc_now_iso(), "stage": stage, "error": str(exc)}
    if path is not None:
        entry["path"] = str(path)
    errors.append(entry)


def _read_json(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _snapshot_id(run_id: str | None, created_at: str) -> str:
    raw = run_id or uuid.uuid4().hex[:8]
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", raw).strip("-")
    return f"{created_at.replace(':', '').replace('+', 'Z')}-{safe or uuid.uuid4().hex[:8]}"


def _as_dict(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _as_int(value: object) -> int | None:
    try:
        return int(value) if isinstance(value, (int, float, str)) else None
    except (TypeError, ValueError):
        return None


def _as_float(value: object) -> float | None:
    try:
        return float(value) if isinstance(value, (int, float, str)) else None
    except (TypeError, ValueError):
        return None


def _is_relative_to(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
    except ValueError:
        return False
    return True


def _path_has_symlink(root: Path, relative_path: Path) -> bool:
    current = root
    for part in relative_path.parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _segment_cutoff(source_path: Path, paths: list[Path]) -> dict[str, Any]:
    identities = [path.relative_to(source_path).as_posix() for path in paths]
    digest = hashlib.sha256("\n".join(identities).encode("utf-8")).hexdigest()
    return {
        "count": len(identities),
        "first": identities[0] if identities else None,
        "last": identities[-1] if identities else None,
        "paths_sha256": digest,
    }


def _fsync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def publish_edf_atomically(temporary: Path, final: Path) -> None:
    """Durably publish a best-effort EDF without weakening raw capture output."""

    with temporary.open("rb") as handle:
        os.fsync(handle.fileno())
    temporary.replace(final)
    try:
        _fsync_directory(final.parent)
    except Exception:
        final.unlink(missing_ok=True)
        try:
            _fsync_directory(final.parent)
        except Exception:
            pass
        raise


def _publish_snapshot(staging: Path, final: Path, parent: Path) -> None:
    """Publish a snapshot or remove it if parent-directory durability fails."""

    staging.replace(final)
    try:
        _fsync_directory(parent)
    except Exception as publish_exc:
        try:
            shutil.rmtree(final)
        except OSError as cleanup_exc:
            raise RuntimeError(
                f"Snapshot publication durability failed and the published directory could not be rolled back: {cleanup_exc}"
            ) from publish_exc
        try:
            _fsync_directory(parent)
        except Exception:
            pass
        raise


# Bulky snapshot inputs that are re-derivable from the durable segments.
# Analysis outputs (hypnograms, stage probabilities, JSON results, figures)
# are small and are kept so superseded runs stay reviewable.
PRUNABLE_SNAPSHOT_FILES = frozenset({*(name for name, _ in STREAM_OUTPUTS.values()), "eeg.edf"})
SNAPSHOT_PRUNE_RECORD = "pruned.json"


def night_snapshot_run_prefix(night_id: str, session_id: str) -> str:
    """Return the run-id prefix night analysis uses for one part's snapshots."""

    return f"night-{night_id}-{session_id}-"


def prune_superseded_snapshots(source_session_dir: Path, *, current: Path, run_prefix: str) -> list[dict[str, Any]]:
    """Remove re-derivable capture copies from older snapshots of one run family.

    Only snapshots under ``source_session_dir/partial_analysis`` whose id was
    built from ``run_prefix`` plus an 8-hex-digit run suffix and that were
    created before ``current`` are considered; ``current`` is kept whole. Original segments, root artifacts,
    and every analysis output are untouched; each pruned snapshot gains a
    ``pruned.json`` record of what was removed.
    """

    source_path = Path(source_session_dir)
    snapshot_root = source_path / PARTIAL_ANALYSIS_DIR
    if snapshot_root.is_symlink() or not snapshot_root.is_dir():
        return []
    root_resolved = snapshot_root.resolve()
    if root_resolved.parent != source_path.resolve():
        return []
    safe_prefix = re.sub(r"[^A-Za-z0-9_.-]+", "-", run_prefix).strip("-")
    pattern = re.compile(rf"^.+-{re.escape(safe_prefix)}-[0-9a-f]{{8}}$")
    current_resolved = Path(current).resolve()
    pruned: list[dict[str, Any]] = []
    for snapshot in sorted(snapshot_root.iterdir()):
        if snapshot.is_symlink() or not snapshot.is_dir() or not pattern.fullmatch(snapshot.name):
            continue
        # Snapshot ids start with their creation time, so a later name is a
        # newer (possibly still running) analysis that must not be touched.
        if snapshot.resolve() == current_resolved or snapshot.name >= current_resolved.name:
            continue
        removed: list[dict[str, Any]] = []
        try:
            for name in sorted(PRUNABLE_SNAPSHOT_FILES):
                candidate = snapshot / name
                if candidate.is_symlink() or not candidate.is_file():
                    continue
                size = candidate.stat().st_size
                candidate.unlink()
                removed.append({"name": name, "bytes": size})
        finally:
            # Record what is already gone even if a later unlink fails; the
            # failure itself still propagates to the caller.
            if removed:
                _write_prune_record(snapshot, removed, superseded_by=current_resolved.name)
                pruned.append({"snapshot": snapshot.name, "removed": removed})
                _fsync_directory(snapshot_root)
    return pruned


def _write_prune_record(snapshot: Path, removed: list[dict[str, Any]], *, superseded_by: str) -> None:
    record_path = snapshot / SNAPSHOT_PRUNE_RECORD
    previous_removed = _read_json(record_path).get("removed")
    history = previous_removed if isinstance(previous_removed, list) else []
    write_json_atomically(
        record_path,
        {
            "schema_version": 1,
            "pruned_at": utc_now_iso(),
            "superseded_by": superseded_by,
            "reason": "A newer analysis snapshot of the same capture replaced this one; the removed files are re-derivable from the durable segments.",
            "removed": [*history, *removed],
        },
    )
