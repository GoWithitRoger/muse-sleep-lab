#!/usr/bin/env python3
"""Run a synthetic long-duration durable-capture soak.

This exercises the segment-first recording pipeline without Muse hardware. It can
run accelerated for development, or real-time for an actual overnight soak.
"""

from __future__ import annotations

import argparse
import json
import math
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from brainflow import BrainFlowPresets

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from muse_sleep_lab.capture_materialization import (  # noqa: E402
    assemble_brainflow_csv,
    indexed_complete_segment_paths,
    read_brainflow_csv,
)
from muse_sleep_lab.recording import (  # noqa: E402
    PARENT_RECOVERY_EXIT_CODE,
    PARENT_RECOVERY_STAGE,
    RecorderConfig,
    _as_positive_float,
    _drain_and_write_segments,
    _stream_stall_error,
    _write_metadata,
    _write_recording_artifacts,
    board_id_for,
    eeg_capture_summary_from_counts,
    eeg_coverage_error,
    recording_safety_cap_s,
)
import muse_sleep_lab.server as server_module  # noqa: E402
from muse_sleep_lab.server import LabRuntime, LiveHub  # noqa: E402
from muse_sleep_lab.storage import LabStore  # noqa: E402
from muse_sleep_lab.timeutils import utc_now_iso  # noqa: E402

PARENT_RECOVERY_FAILURE = "parent-recovery"
STARTUP_WEDGE_FAILURE = "startup-wedge"
BOARD_NOT_READY_FAILURE = "board-not-ready"
NO_FAILURE = "none"


@dataclass
class SyntheticSoakResult:
    session_dir: Path
    status: str
    error: str | None
    capture_summary: dict[str, Any]
    segment_counts: dict[str, int]


@dataclass
class SupervisedSyntheticSoakResult:
    root_session_id: str
    sessions: list[str]
    statuses: dict[str, str]
    restarted_as: dict[str, str]
    restart_timing: dict[str, dict[str, Any]]


@dataclass
class SupervisedStopWedgeResult:
    session_id: str
    status: str
    error: str | None
    files: dict[str, str]
    child_returncode: int | None = None


class SyntheticMuseBoard:
    """Small BrainFlow-shaped generator for durable drain stress tests."""

    def __init__(
        self,
        *,
        default_sfreq: int = 256,
        auxiliary_sfreq: int = 52,
        ancillary_sfreq: int = 64,
        chunk_s: float = 10.0,
        start_s: float = 0.0,
        stall_after_s: float | None = None,
        repeat_after_s: float | None = None,
        drain_exception_at_s: float | None = None,
        drain_exception_streams: tuple[str, ...] = ("default",),
        persistent_drain_exception: bool = False,
        backward_timestamp_after_s: float | None = None,
        backward_timestamp_offset_s: float = 120.0,
        forward_timestamp_after_s: float | None = None,
        forward_timestamp_offset_s: float = 120.0,
        board_not_ready_after_s: float | None = None,
        board_not_ready_streams: tuple[str, ...] = ("default",),
    ) -> None:
        self.default_sfreq = default_sfreq
        self.auxiliary_sfreq = auxiliary_sfreq
        self.ancillary_sfreq = ancillary_sfreq
        self.chunk_s = chunk_s
        self.stall_after_s = stall_after_s
        self.repeat_after_s = repeat_after_s
        self.drain_exception_at_s = drain_exception_at_s
        self.drain_exception_streams = set(drain_exception_streams)
        self.persistent_drain_exception = persistent_drain_exception
        self.backward_timestamp_after_s = backward_timestamp_after_s
        self.backward_timestamp_offset_s = backward_timestamp_offset_s
        self.forward_timestamp_after_s = forward_timestamp_after_s
        self.forward_timestamp_offset_s = forward_timestamp_offset_s
        self.board_not_ready_after_s = board_not_ready_after_s
        self.board_not_ready_streams = set(board_not_ready_streams)
        self._cursor_s = start_s
        self._last_by_preset: dict[int, np.ndarray] = {}
        self._raised_drain_exceptions: set[str] = set()

    def get_board_data(self, preset: BrainFlowPresets) -> np.ndarray:
        preset_value = int(preset.value)
        stream_name = {
            int(BrainFlowPresets.DEFAULT_PRESET.value): "default",
            int(BrainFlowPresets.AUXILIARY_PRESET.value): "auxiliary",
            int(BrainFlowPresets.ANCILLARY_PRESET.value): "ancillary",
        }.get(preset_value, "default")
        stream_sfreq = {
            int(BrainFlowPresets.DEFAULT_PRESET.value): self.default_sfreq,
            int(BrainFlowPresets.AUXILIARY_PRESET.value): self.auxiliary_sfreq,
            int(BrainFlowPresets.ANCILLARY_PRESET.value): self.ancillary_sfreq,
        }.get(preset_value, self.default_sfreq)
        cursor_s = self._cursor_s
        if preset == BrainFlowPresets.DEFAULT_PRESET:
            self._cursor_s += self.chunk_s
        if (
            self.drain_exception_at_s is not None
            and cursor_s >= self.drain_exception_at_s
            and stream_name in self.drain_exception_streams
            and (self.persistent_drain_exception or stream_name not in self._raised_drain_exceptions)
        ):
            self._raised_drain_exceptions.add(stream_name)
            raise RuntimeError(f"Synthetic {stream_name} drain exception at {cursor_s:.3f}s.")
        if (
            self.board_not_ready_after_s is not None
            and cursor_s >= self.board_not_ready_after_s
            and stream_name in self.board_not_ready_streams
        ):
            raise RuntimeError(f"BOARD_NOT_READY_ERROR:7 Synthetic {stream_name} post-disconnect drain at {cursor_s:.3f}s.")
        if self.stall_after_s is not None and cursor_s >= self.stall_after_s:
            return np.empty((0, 0))
        if self.repeat_after_s is not None and cursor_s >= self.repeat_after_s:
            return self._last_by_preset.get(preset_value, np.empty((0, 0))).copy()

        data = self._chunk_for_preset(preset, cursor_s, stream_sfreq)
        if self.backward_timestamp_after_s is not None and cursor_s >= self.backward_timestamp_after_s:
            data = self._with_timestamp_offset(preset, data, -self.backward_timestamp_offset_s)
        if self.forward_timestamp_after_s is not None and cursor_s >= self.forward_timestamp_after_s:
            data = self._with_timestamp_offset(preset, data, self.forward_timestamp_offset_s)
        self._last_by_preset[preset_value] = data
        return data

    def _with_timestamp_offset(self, preset: BrainFlowPresets, data: np.ndarray, offset_s: float) -> np.ndarray:
        shifted = data.copy()
        timestamp_row = {
            int(BrainFlowPresets.DEFAULT_PRESET.value): 9,
            int(BrainFlowPresets.AUXILIARY_PRESET.value): 7,
            int(BrainFlowPresets.ANCILLARY_PRESET.value): 4,
        }.get(int(preset.value))
        if timestamp_row is not None and timestamp_row < shifted.shape[0]:
            shifted[timestamp_row, :] = shifted[timestamp_row, :] + offset_s
        return shifted

    def _chunk_for_preset(self, preset: BrainFlowPresets, start_s: float, sfreq: int) -> np.ndarray:
        sample_count = max(1, int(round(self.chunk_s * sfreq)))
        t = start_s + np.arange(sample_count) / sfreq
        if preset == BrainFlowPresets.DEFAULT_PRESET:
            data = np.zeros((10, sample_count), dtype=np.float64)
            data[1, :] = 35 * np.sin(2 * np.pi * 10 * t) + 3 * np.sin(2 * np.pi * 0.2 * t)
            data[2, :] = 24 * np.sin(2 * np.pi * 8 * t + 0.4)
            data[3, :] = 20 * np.sin(2 * np.pi * 6 * t + 0.2)
            data[4, :] = 18 * np.sin(2 * np.pi * 12 * t + 0.8)
            data[9, :] = t
            return data
        if preset == BrainFlowPresets.AUXILIARY_PRESET:
            data = np.zeros((9, sample_count), dtype=np.float64)
            data[1, :] = 0.01 * np.sin(2 * np.pi * 0.1 * t)
            data[2, :] = 0.01 * np.cos(2 * np.pi * 0.1 * t)
            data[3, :] = 1.0
            data[7, :] = t
            return data
        data = np.zeros((6, sample_count), dtype=np.float64)
        data[1, :] = 50000 + 100 * np.sin(2 * np.pi * 1.0 * t)
        data[2, :] = 48000 + 80 * np.cos(2 * np.pi * 1.2 * t)
        data[3, :] = 47000 + 60 * np.sin(2 * np.pi * 0.8 * t)
        data[4, :] = t
        return data


def synthetic_muse_channel_map() -> dict[str, Any]:
    return {
        "default": {
            "sampling_rate_hz": 256,
            "eeg_channels": [1, 2, 3, 4],
            "other_channels": [5],
            "accel_channels": [],
            "gyro_channels": [],
            "ppg_channels": [],
            "optical_channels": [],
            "battery_channel": [],
            "timestamp_channel": [9],
        },
        "auxiliary": {
            "sampling_rate_hz": 52,
            "eeg_channels": [],
            "other_channels": [],
            "accel_channels": [1, 2, 3],
            "gyro_channels": [4, 5, 6],
            "ppg_channels": [],
            "optical_channels": [],
            "battery_channel": [],
            "timestamp_channel": [7],
        },
        "ancillary": {
            "sampling_rate_hz": 64,
            "eeg_channels": [],
            "other_channels": [],
            "accel_channels": [],
            "gyro_channels": [],
            "ppg_channels": [1, 2, 3],
            "optical_channels": [1, 2, 3],
            "battery_channel": [],
            "timestamp_channel": [4],
        },
    }


def run_synthetic_soak(
    *,
    output_dir: Path,
    session_id: str,
    duration_s: float,
    drain_interval_s: float = 10.0,
    real_time: bool = False,
    stall_after_s: float | None = None,
    repeat_after_s: float | None = None,
    drain_exception_at_s: float | None = None,
    drain_exception_streams: tuple[str, ...] = ("default",),
    persistent_drain_exception: bool = False,
    backward_timestamp_after_s: float | None = None,
    backward_timestamp_offset_s: float = 120.0,
    forward_timestamp_after_s: float | None = None,
    forward_timestamp_offset_s: float = 120.0,
    board_not_ready_after_s: float | None = None,
    board_not_ready_streams: tuple[str, ...] = ("default",),
    recover_on_stall: bool = True,
    export_edf: bool = True,
    persist_terminal_status: bool = True,
) -> SyntheticSoakResult:
    store = LabStore(output_dir)
    session_dir = output_dir / session_id
    board_id = board_id_for("synthetic")
    config = RecorderConfig(
        session_id=session_id,
        label="synthetic-soak",
        board="synthetic",
        minutes=duration_s / 60.0,
        output_dir=output_dir,
        preset="p61",
        checkpoint_interval_s=drain_interval_s,
    )
    started_at = utc_now_iso()
    store.create_session(
        session_id=session_id,
        label="synthetic-soak",
        board="synthetic-muse-soak",
        board_id=board_id,
        preset="p61",
        output_dir=session_dir,
        requested_duration_s=duration_s,
        started_at=started_at,
        status="recording",
    )
    store.write_latest_session(session_dir)
    store.upsert_job(
        job_id=f"{session_id}:record",
        session_id=session_id,
        kind="recording",
        lane="acquisition",
        title="Synthetic soak recording",
        status="running",
        progress=0.0,
        message="Synthetic soak starting",
    )
    metadata: dict[str, Any] = {
        "schema_version": 1,
        "session_id": session_id,
        "started_at_iso": started_at,
        "requested_duration_s": duration_s,
        "board": "synthetic-muse-soak",
        "board_id": board_id,
        "preset": "p61",
        "channel_map": synthetic_muse_channel_map(),
        "files": {},
        "errors": [],
    }
    _write_metadata(session_dir, metadata)

    board = SyntheticMuseBoard(
        chunk_s=drain_interval_s,
        stall_after_s=stall_after_s,
        repeat_after_s=repeat_after_s,
        drain_exception_at_s=drain_exception_at_s,
        drain_exception_streams=drain_exception_streams,
        persistent_drain_exception=persistent_drain_exception,
        backward_timestamp_after_s=backward_timestamp_after_s,
        backward_timestamp_offset_s=backward_timestamp_offset_s,
        forward_timestamp_after_s=forward_timestamp_after_s,
        forward_timestamp_offset_s=forward_timestamp_offset_s,
        board_not_ready_after_s=board_not_ready_after_s,
        board_not_ready_streams=board_not_ready_streams,
    )
    recovery_count = 0
    default_index = 0
    auxiliary_index = 0
    ancillary_index = 0
    durable_default_samples = 0
    last_default_sample_elapsed: float | None = None
    last_default_timestamp: float | None = None
    error: str | None = None
    iterations = int(math.ceil(duration_s / drain_interval_s))

    for index in range(iterations):
        chunk_s = min(drain_interval_s, duration_s - (index * drain_interval_s))
        board.chunk_s = max(0.001, chunk_s)
        elapsed = min(duration_s, (index * drain_interval_s) + board.chunk_s)
        drained = _drain_and_write_segments(
            board=board,
            board_id=board_id,
            session_dir=session_dir,
            session_id=session_id,
            duration_s=int(duration_s),
            elapsed=elapsed,
            store=store,
            metadata=metadata,
            default_index=default_index,
            auxiliary_index=auxiliary_index,
            ancillary_index=ancillary_index,
        )
        default_index = int(drained["default_index"])
        auxiliary_index = int(drained["auxiliary_index"])
        ancillary_index = int(drained["ancillary_index"])
        default_sample_count = int(drained["default_sample_count"])
        durable_default_samples += default_sample_count

        default_last_timestamp = _as_positive_float(drained.get("default_last_timestamp"))
        previous_default_timestamp = last_default_timestamp
        timestamp_advanced = (
            default_last_timestamp is not None
            and (previous_default_timestamp is None or default_last_timestamp > previous_default_timestamp + 0.5)
        )
        timestamp_forward_jump = (
            default_last_timestamp is not None
            and previous_default_timestamp is not None
            and default_last_timestamp > previous_default_timestamp + board.chunk_s + 5.0
        )
        if default_sample_count > 0 and (timestamp_advanced or default_last_timestamp is None):
            last_default_sample_elapsed = elapsed
        if timestamp_advanced:
            last_default_timestamp = default_last_timestamp
        if timestamp_forward_jump:
            error = (
                "EEG timestamp jumped forward by "
                f"{default_last_timestamp - previous_default_timestamp:.1f}s; "
                "recording likely disconnected or replayed discontinuous data."
            )
            error_stage = "timestamp_discontinuity"
        else:
            error = _stream_stall_error(
                elapsed=elapsed,
                durable_default_samples=durable_default_samples,
                last_default_sample_elapsed=last_default_sample_elapsed,
            )
            error_stage = "stream_stall"
        if error:
            metadata["errors"].append({"at": utc_now_iso(), "stage": error_stage, "error": error})
            if not recover_on_stall:
                break
            recovery_count += 1
            metadata.setdefault("stream_recoveries", []).append(
                {"at": utc_now_iso(), "elapsed_s": round(elapsed, 3), "reason": error}
            )
            board = SyntheticMuseBoard(chunk_s=drain_interval_s, start_s=elapsed)
            last_default_sample_elapsed = elapsed
            last_default_timestamp = None
            error = None
        store.upsert_job(
            job_id=f"{session_id}:record",
            session_id=session_id,
            kind="recording",
            lane="acquisition",
            title="Synthetic soak recording",
            status="running",
            progress=min(0.95, elapsed / duration_s),
            message=f"Synthetic soak captured {int(durable_default_samples)} EEG samples",
            result={
                "elapsed_s": round(elapsed, 3),
                "default_segments": default_index,
                "auxiliary_segments": auxiliary_index,
                "ancillary_segments": ancillary_index,
                "recoveries": recovery_count,
            },
        )
        if real_time and index < iterations - 1:
            time.sleep(drain_interval_s)

    metadata["actual_duration_s"] = elapsed if "elapsed" in locals() else 0.0
    indexed_paths = indexed_complete_segment_paths(
        session_dir,
        expected_session_id=session_id,
        expected_board_id=board_id,
    )
    default_paths = indexed_paths["default"]
    auxiliary_paths = indexed_paths["auxiliary"]
    ancillary_paths = indexed_paths["ancillary"]
    segment_summaries: dict[str, dict[str, int]] = {}
    files: dict[str, str] = {}
    final_csv_error: str | None = None
    if default_paths:
        eeg_csv = session_dir / "brainflow_eeg.csv.gz"
        summary = assemble_brainflow_csv(
            default_paths,
            eeg_csv,
            metadata,
            "default_segments",
        )
        segment_summaries["default"] = summary
        if summary["sample_count"] > 0 and eeg_csv.exists():
            files["brainflow_eeg_csv"] = "brainflow_eeg.csv.gz"
        else:
            final_csv_error = "Synthetic soak final EEG CSV assembly produced no root brainflow_eeg.csv.gz."
            metadata["errors"].append({"at": utc_now_iso(), "stage": "synthetic_final_csv", "error": final_csv_error})
    if auxiliary_paths:
        imu_csv = session_dir / "brainflow_imu.csv.gz"
        summary = assemble_brainflow_csv(
            auxiliary_paths,
            imu_csv,
            metadata,
            "auxiliary_segments",
        )
        segment_summaries["auxiliary"] = summary
        if summary["sample_count"] > 0 and imu_csv.exists():
            files["brainflow_imu_csv"] = "brainflow_imu.csv.gz"
    if ancillary_paths:
        ancillary_csv = session_dir / "brainflow_ancillary.csv.gz"
        summary = assemble_brainflow_csv(
            ancillary_paths,
            ancillary_csv,
            metadata,
            "ancillary_segments",
        )
        segment_summaries["ancillary"] = summary
        if summary["sample_count"] > 0 and ancillary_csv.exists():
            files["brainflow_ancillary_csv"] = "brainflow_ancillary.csv.gz"

    metadata["data_summary"] = {
        "default": segment_summaries.get("default", {"row_count": 0, "sample_count": 0}),
        "auxiliary": segment_summaries.get("auxiliary", {"row_count": 0, "sample_count": 0}),
        "ancillary": segment_summaries.get("ancillary", {"row_count": 0, "sample_count": 0}),
        "checkpoint_segments": len(default_paths),
        "auxiliary_segments": len(auxiliary_paths),
        "ancillary_segments": len(ancillary_paths),
    }
    metadata["capture_summary"] = eeg_capture_summary_from_counts(durable_default_samples, board_id, metadata)
    coverage_error = eeg_coverage_error(metadata["capture_summary"])
    if error is None and final_csv_error:
        error = final_csv_error
    if error is None and coverage_error:
        error = coverage_error
        metadata["errors"].append({"at": utc_now_iso(), "stage": "finalize", "error": error})

    if export_edf and error is None:
        eeg_data = read_brainflow_csv(session_dir / "brainflow_eeg.csv.gz", metadata, "default_final")
        files = _write_recording_artifacts(
            config,
            store,
            session_dir,
            metadata,
            board_id,
            eeg_data,
            np.empty((0, 0)),
            np.empty((0, 0)),
            files=files,
            write_csv=False,
        )
    metadata["files"] = files
    metadata["stopped_at_iso"] = utc_now_iso()
    status = "failed" if error else "finished"
    drain_error_count = sum(
        1
        for item in metadata.get("errors", [])
        if isinstance(item, dict)
        and (
            str(item.get("stage") or "").startswith("durable_drain:")
            or str(item.get("stage") or "").endswith("_durable_drain")
        )
    )
    board_not_ready_error_count = sum(
        1
        for item in metadata.get("errors", [])
        if isinstance(item, dict) and "BOARD_NOT_READY" in str(item.get("error") or "")
    )
    timestamp_discontinuity_count = sum(
        1
        for item in metadata.get("errors", [])
        if isinstance(item, dict) and item.get("stage") == "timestamp_discontinuity"
    )
    _write_metadata(session_dir, metadata)
    if persist_terminal_status:
        store.update_session(
            session_id,
            status=status,
            actual_duration_s=metadata["actual_duration_s"],
            stopped_at=metadata["stopped_at_iso"],
            stopped_early=0,
            error=error,
        )
        store.upsert_job(
            job_id=f"{session_id}:record",
            session_id=session_id,
            kind="recording",
            lane="acquisition",
            title="Synthetic soak recording",
            status="failed" if error else "done",
            progress=1.0,
            message="Synthetic soak failed" if error else "Synthetic soak finished",
            result={
                "files": files,
                "capture_summary": metadata["capture_summary"],
                "segment_counts": {
                    "default": len(default_paths),
                    "auxiliary": len(auxiliary_paths),
                    "ancillary": len(ancillary_paths),
                    "recoveries": recovery_count,
                    "drain_errors": drain_error_count,
                    "board_not_ready_errors": board_not_ready_error_count,
                    "timestamp_discontinuities": timestamp_discontinuity_count,
                },
            },
            error=error,
        )
    return SyntheticSoakResult(
        session_dir=session_dir,
        status=status,
        error=error,
        capture_summary=metadata["capture_summary"],
        segment_counts={
            "default": len(default_paths),
            "auxiliary": len(auxiliary_paths),
            "ancillary": len(ancillary_paths),
            "recoveries": recovery_count,
            "drain_errors": drain_error_count,
            "board_not_ready_errors": board_not_ready_error_count,
            "timestamp_discontinuities": timestamp_discontinuity_count,
        },
    )


def run_supervised_synthetic_process_soak(
    *,
    output_dir: Path,
    root_session_id: str,
    duration_s: float,
    drain_interval_s: float = 10.0,
    fail_parts: int = 1,
    failure_modes: list[str] | None = None,
    part_capture_s: float = 40.0,
    export_edf: bool = False,
    recovery_exit_code: int = PARENT_RECOVERY_EXIT_CODE,
    watchdog_timeout_s: float | None = None,
    watchdog_interval_s: float | None = None,
    terminate_grace_s: float | None = None,
    startup_wedge_sleep_s: float = 3600.0,
    startup_wedge_log_interval_s: float | None = None,
) -> SupervisedSyntheticSoakResult:
    """Exercise LabRuntime's subprocess restart path with synthetic child parts."""
    store = LabStore(output_dir)
    hub = LiveHub()
    runtime = LabRuntime(store, hub)
    sessions: list[str] = []
    plan = failure_modes if failure_modes is not None else [PARENT_RECOVERY_FAILURE] * max(0, fail_parts)

    def start_synthetic_child(config: RecorderConfig, *, root_session_id: str | None = None) -> str:
        root = root_session_id or config.session_id
        part_number = len(sessions) + 1
        sessions.append(config.session_id)
        session_dir = output_dir / config.session_id
        session_dir.mkdir(parents=True, exist_ok=True)
        failure_mode = plan[part_number - 1] if part_number - 1 < len(plan) else NO_FAILURE
        requested_duration_s = recording_safety_cap_s(config) or duration_s
        cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--process-child",
            "--session-id",
            config.session_id,
            "--output-dir",
            str(output_dir),
            "--duration-s",
            str(max(1.0, min(part_capture_s, requested_duration_s))),
            "--requested-duration-s",
            str(max(1.0, requested_duration_s)),
            "--drain-interval-s",
            str(drain_interval_s),
            "--label",
            config.label,
        ]
        if failure_mode == PARENT_RECOVERY_FAILURE:
            cmd.extend(["--request-parent-recovery", "--recovery-exit-code", str(recovery_exit_code)])
        elif failure_mode == BOARD_NOT_READY_FAILURE:
            cmd.extend(
                [
                    "--request-parent-recovery",
                    "--recovery-exit-code",
                    str(recovery_exit_code),
                    "--board-not-ready-after-s",
                    str(max(drain_interval_s, min(10.0, part_capture_s / 2.0))),
                ]
            )
        elif failure_mode == STARTUP_WEDGE_FAILURE:
            cmd.extend(["--startup-wedge", "--startup-wedge-sleep-s", str(startup_wedge_sleep_s)])
            if startup_wedge_log_interval_s is not None:
                cmd.extend(["--startup-wedge-log-interval-s", str(startup_wedge_log_interval_s)])
        elif failure_mode != NO_FAILURE:
            raise ValueError(f"Unknown supervised synthetic failure mode: {failure_mode}")
        if not export_edf:
            cmd.append("--skip-edf")
        process = subprocess.Popen(
            cmd,
            cwd=Path(__file__).resolve().parents[1],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        launched_at = utc_now_iso()
        with runtime._lock:
            runtime._processes[config.session_id] = process
            runtime._process_roots[config.session_id] = root
            runtime._restart_counts.setdefault(root, 0)
        log_file = session_dir / "record_worker.log"
        monitor = threading.Thread(
            target=runtime._record_process_monitor,
            args=(config, process, log_file),
            daemon=False,
            name=f"synthetic-monitor-{config.session_id}",
        )
        monitor.start()
        watchdog: threading.Thread | None = None
        if failure_mode == STARTUP_WEDGE_FAILURE:
            session_deadline = time.monotonic() + 10.0
            while time.monotonic() < session_deadline and store.get_session(config.session_id) is None:
                time.sleep(0.02)
            watchdog = threading.Thread(
                target=runtime._record_process_watchdog,
                args=(config, process, log_file),
                daemon=False,
                name=f"synthetic-watchdog-{config.session_id}",
            )
            watchdog.start()
        monitor.join()
        if watchdog is not None:
            watchdog.join()
        if process.stdout is not None:
            process.stdout.close()
        return launched_at

    original_startup_timeout = server_module.RECORD_PROCESS_STARTUP_TIMEOUT_S
    original_timeout = server_module.RECORD_PROCESS_STALL_TIMEOUT_S
    original_interval = server_module.RECORD_PROCESS_WATCHDOG_INTERVAL_S
    original_terminate = server_module.RECORD_PROCESS_TERMINATE_GRACE_S
    try:
        if watchdog_timeout_s is not None:
            server_module.RECORD_PROCESS_STARTUP_TIMEOUT_S = float(watchdog_timeout_s)
            server_module.RECORD_PROCESS_STALL_TIMEOUT_S = float(watchdog_timeout_s)
        if watchdog_interval_s is not None:
            server_module.RECORD_PROCESS_WATCHDOG_INTERVAL_S = float(watchdog_interval_s)
        if terminate_grace_s is not None:
            server_module.RECORD_PROCESS_TERMINATE_GRACE_S = float(terminate_grace_s)
        setattr(runtime, "_start_record_process", start_synthetic_child)
        initial = RecorderConfig(
            session_id=root_session_id,
            label="synthetic-process-soak",
            board="synthetic",
            minutes=duration_s / 60.0,
            output_dir=output_dir,
            preset="p61",
            checkpoint_interval_s=drain_interval_s,
        )
        runtime._start_record_process(initial, root_session_id=root_session_id)
    finally:
        server_module.RECORD_PROCESS_STARTUP_TIMEOUT_S = original_startup_timeout
        server_module.RECORD_PROCESS_STALL_TIMEOUT_S = original_timeout
        server_module.RECORD_PROCESS_WATCHDOG_INTERVAL_S = original_interval
        server_module.RECORD_PROCESS_TERMINATE_GRACE_S = original_terminate
    statuses: dict[str, str] = {}
    restarted_as: dict[str, str] = {}
    restart_timing: dict[str, dict[str, Any]] = {}
    for session_id in sessions:
        session = store.get_session(session_id) or {}
        statuses[session_id] = str(session.get("status") or "missing")
        job = next(
            (
                item
                for item in session.get("jobs", [])
                if isinstance(item, dict) and item.get("id") == f"{session_id}:record"
            ),
            {},
        )
        result = job.get("result") if isinstance(job, dict) else None
        if isinstance(result, dict) and isinstance(result.get("restarted_as"), str):
            restarted_as[session_id] = result["restarted_as"]
        if isinstance(result, dict) and isinstance(result.get("timing"), dict):
            restart_timing[session_id] = result["timing"]
    return SupervisedSyntheticSoakResult(
        root_session_id=root_session_id,
        sessions=sessions,
        statuses=statuses,
        restarted_as=restarted_as,
        restart_timing=restart_timing,
    )


def run_process_child(
    *,
    output_dir: Path,
    session_id: str,
    label: str,
    duration_s: float,
    requested_duration_s: float | None,
    drain_interval_s: float,
    request_parent_recovery: bool,
    export_edf: bool,
    recovery_exit_code: int,
    board_not_ready_after_s: float | None = None,
) -> int:
    result = run_synthetic_soak(
        output_dir=output_dir,
        session_id=session_id,
        duration_s=duration_s,
        drain_interval_s=drain_interval_s,
        board_not_ready_after_s=board_not_ready_after_s,
        recover_on_stall=False,
        export_edf=export_edf,
    )
    del label
    store = LabStore(output_dir)
    if requested_duration_s is not None:
        store.update_session(session_id, requested_duration_s=requested_duration_s)
    if not request_parent_recovery:
        return 0 if result.status == "finished" else 1

    session_dir = output_dir / session_id
    metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
    error = "Synthetic process child requested parent recovery after durable samples stopped."
    errors = metadata.get("errors")
    if not isinstance(errors, list):
        errors = []
    errors.append({"at": utc_now_iso(), "stage": PARENT_RECOVERY_STAGE, "error": error})
    metadata["errors"] = errors
    metadata["stopped_at_iso"] = utc_now_iso()
    _write_metadata(session_dir, metadata)
    store.update_session(
        session_id,
        status="failed",
        actual_duration_s=metadata.get("actual_duration_s"),
        stopped_at=metadata["stopped_at_iso"],
        stopped_early=0,
        error=error,
    )
    store.upsert_job(
        job_id=f"{session_id}:record",
        session_id=session_id,
        kind="recording",
        lane="acquisition",
        title="Synthetic process child",
        status="failed",
        progress=1.0,
        message="Synthetic process child requested parent recovery",
        error=error,
        result={"files": metadata.get("files", {}), "capture_summary": metadata.get("capture_summary", {})},
    )
    return recovery_exit_code


def run_startup_wedge_child(
    *,
    output_dir: Path,
    session_id: str,
    label: str,
    requested_duration_s: float | None,
    sleep_s: float,
    log_interval_s: float | None,
) -> int:
    """Simulate BrainFlow finding the Muse advertisement and wedging before connect."""
    store = LabStore(output_dir)
    session_dir = output_dir / session_id
    started_at = utc_now_iso()
    board_id = board_id_for("synthetic")
    duration_s = requested_duration_s if requested_duration_s is not None else sleep_s
    store.create_session(
        session_id=session_id,
        label=label,
        board="synthetic-startup-wedge",
        board_id=board_id,
        preset="p61",
        output_dir=session_dir,
        requested_duration_s=duration_s,
        started_at=started_at,
        status="recording",
    )
    store.write_latest_session(session_dir)
    metadata = {
        "schema_version": 1,
        "session_id": session_id,
        "started_at_iso": started_at,
        "requested_duration_s": duration_s,
        "board": "synthetic-startup-wedge",
        "board_id": board_id,
        "preset": "p61",
        "channel_map": synthetic_muse_channel_map(),
        "files": {},
        "errors": [],
    }
    _write_metadata(session_dir, metadata)
    store.upsert_job(
        job_id=f"{session_id}:record",
        session_id=session_id,
        kind="recording",
        lane="acquisition",
        title="Synthetic startup wedge",
        status="running",
        progress=0.05,
        message="Synthetic Muse advertisement found; connect handshake wedged",
    )
    print("[board_logger] [info] Use Muse preset p61", flush=True)
    print("[board_logger] [info] Use timeout for discovery: 15", flush=True)
    print("[board_logger] [debug] use dyn lib: synthetic libsimpleble-c.dylib", flush=True)
    print("[board_logger] [info] found 1 BLE adapter(s)", flush=True)
    print("[board_logger] [trace] identifier synthetic-device", flush=True)
    print("[board_logger] [info] Found Muse device", flush=True)
    if log_interval_s is not None and log_interval_s > 0:
        deadline = time.monotonic() + sleep_s
        heartbeat = 0
        while time.monotonic() < deadline:
            heartbeat += 1
            print(f"[board_logger] [trace] connect handshake still pending {heartbeat}", flush=True)
            remaining_s = deadline - time.monotonic()
            time.sleep(max(0.0, min(log_interval_s, remaining_s)))
    else:
        time.sleep(sleep_s)
    return 0


def run_stop_wedge_child(
    *,
    output_dir: Path,
    session_id: str,
    label: str,
    duration_s: float,
    requested_duration_s: float | None,
    drain_interval_s: float,
    export_edf: bool,
    sleep_s: float,
) -> int:
    """Write durable samples, then ignore stop signals to mimic native cleanup wedge."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    result = run_synthetic_soak(
        output_dir=output_dir,
        session_id=session_id,
        duration_s=duration_s,
        drain_interval_s=drain_interval_s,
        recover_on_stall=False,
        export_edf=export_edf,
        persist_terminal_status=False,
    )
    store = LabStore(output_dir)
    session_dir = output_dir / session_id
    if requested_duration_s is not None:
        store.update_session(session_id, requested_duration_s=requested_duration_s)
    store.update_session(session_id, status="recording", stopped_at=None, error=None)
    store.upsert_job(
        job_id=f"{session_id}:record",
        session_id=session_id,
        kind="recording",
        lane="acquisition",
        title="Synthetic stop wedge",
        status="running",
        progress=0.95,
        message="Synthetic capture has durable samples; cleanup is wedged",
        result={"session_dir": str(result.session_dir)},
    )
    metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
    metadata.pop("stopped_at_iso", None)
    metadata.setdefault("errors", []).append(
        {"at": utc_now_iso(), "stage": "synthetic_stop_wedge", "error": "Synthetic child is wedged after durable capture."}
    )
    _write_metadata(session_dir, metadata)
    print("Synthetic child captured durable samples and is now wedged during cleanup.", flush=True)
    time.sleep(sleep_s)
    return 0


def run_supervised_synthetic_stop_wedge(
    *,
    output_dir: Path,
    session_id: str,
    duration_s: float = 120.0,
    part_capture_s: float = 20.0,
    drain_interval_s: float = 5.0,
    export_edf: bool = False,
    stop_grace_s: float | None = None,
    terminate_grace_s: float | None = None,
) -> SupervisedStopWedgeResult:
    """Exercise LabRuntime's stop escalator against a child that ignores SIGINT."""
    store = LabStore(output_dir)
    hub = LiveHub()
    runtime = LabRuntime(store, hub)
    session_dir = output_dir / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--process-child",
        "--stop-wedge",
        "--session-id",
        session_id,
        "--output-dir",
        str(output_dir),
        "--duration-s",
        str(part_capture_s),
        "--requested-duration-s",
        str(duration_s),
        "--drain-interval-s",
        str(drain_interval_s),
        "--label",
        "synthetic-stop-wedge",
        "--stop-wedge-sleep-s",
        "3600",
    ]
    if not export_edf:
        cmd.append("--skip-edf")
    process = subprocess.Popen(
        cmd,
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    log_file = session_dir / "record_worker.log"
    with runtime._lock:
        runtime._processes[session_id] = process
        runtime._process_roots[session_id] = session_id
    monitor = threading.Thread(
        target=runtime._record_process_monitor,
        args=(
            RecorderConfig(
                session_id=session_id,
                label="synthetic-stop-wedge",
                board="synthetic",
                minutes=duration_s / 60.0,
                output_dir=output_dir,
                preset="p61",
                checkpoint_interval_s=drain_interval_s,
            ),
            process,
            log_file,
        ),
        daemon=False,
        name=f"synthetic-stop-monitor-{session_id}",
    )
    original_stop = server_module.RECORD_PROCESS_STOP_GRACE_S
    original_terminate = server_module.RECORD_PROCESS_TERMINATE_GRACE_S
    try:
        if stop_grace_s is not None:
            server_module.RECORD_PROCESS_STOP_GRACE_S = float(stop_grace_s)
        if terminate_grace_s is not None:
            server_module.RECORD_PROCESS_TERMINATE_GRACE_S = float(terminate_grace_s)
        monitor.start()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            session = store.get_session(session_id)
            segment_index = session_dir / "segments" / "segment_index.jsonl"
            jobs = session.get("jobs", []) if isinstance(session, dict) else []
            record_job = next(
                (
                    item
                    for item in jobs
                    if isinstance(item, dict)
                    and item.get("id") == f"{session_id}:record"
                    and item.get("message") == "Synthetic capture has durable samples; cleanup is wedged"
                ),
                None,
            )
            if session and segment_index.exists() and record_job is not None:
                break
            time.sleep(0.02)
        runtime.stop_session(session_id)
        while True:
            with runtime._lock:
                stop_threads = list(runtime._stop_threads.values())
            if not stop_threads:
                break
            for thread in stop_threads:
                thread.join(timeout=1.0)
        monitor.join(timeout=5.0)
    finally:
        server_module.RECORD_PROCESS_STOP_GRACE_S = original_stop
        server_module.RECORD_PROCESS_TERMINATE_GRACE_S = original_terminate
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5.0)
        if process.stdout is not None:
            process.stdout.close()
    session = store.get_session(session_id) or {}
    job = next(
        (item for item in session.get("jobs", []) if isinstance(item, dict) and item.get("id") == f"{session_id}:record"),
        {},
    )
    result = job.get("result") if isinstance(job, dict) else {}
    files = {
        str(key): str(value)
        for key, value in result.get("files", {}).items()
    } if isinstance(result, dict) and isinstance(result.get("files"), dict) else {}
    return SupervisedStopWedgeResult(
        session_id=session_id,
        status=str(session.get("status") or "missing"),
        error=str(session.get("error") or "") or None,
        files=files,
        child_returncode=process.poll(),
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Stress the durable capture pipeline with generated Muse-shaped data.")
    parser.add_argument("--hours", type=float, default=8.0, help="Synthetic capture duration to generate.")
    parser.add_argument("--duration-s", type=float, default=None, help="Synthetic capture duration in seconds.")
    parser.add_argument("--requested-duration-s", type=float, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--drain-interval-s", type=float, default=10.0, help="Durable drain interval.")
    parser.add_argument("--output-dir", default="/private/tmp/muse-sleep-lab-soak", help="Output directory for soak artifacts.")
    parser.add_argument("--session-id", default=None, help="Optional fixed session id.")
    parser.add_argument("--label", default="synthetic-soak", help="Label for child process sessions.")
    parser.add_argument("--real-time", action="store_true", help="Sleep between drains; use for a true wall-clock soak.")
    parser.add_argument("--stall-after-s", type=float, default=None, help="Stop emitting new samples after this simulated time.")
    parser.add_argument("--repeat-after-s", type=float, default=None, help="Repeat the last chunk after this simulated time.")
    parser.add_argument("--drain-exception-at-s", type=float, default=None, help="Raise one synthetic drain exception at this simulated time.")
    parser.add_argument("--persistent-drain-exception", action="store_true", help="Repeat synthetic drain exceptions until recovery resets the board.")
    parser.add_argument(
        "--drain-exception-stream",
        action="append",
        choices=["default", "auxiliary", "ancillary"],
        help="Stream that should raise a synthetic drain exception. Repeat for multiple streams. Defaults to default.",
    )
    parser.add_argument("--backward-timestamp-after-s", type=float, default=None, help="Shift stream timestamps backward after this simulated time.")
    parser.add_argument("--backward-timestamp-offset-s", type=float, default=120.0, help="Seconds to subtract for backward timestamp simulation.")
    parser.add_argument("--forward-timestamp-after-s", type=float, default=None, help="Shift stream timestamps forward after this simulated time.")
    parser.add_argument("--forward-timestamp-offset-s", type=float, default=120.0, help="Seconds to add for forward timestamp simulation.")
    parser.add_argument("--board-not-ready-after-s", type=float, default=None, help="Raise BOARD_NOT_READY-style drain errors after this simulated time.")
    parser.add_argument(
        "--board-not-ready-stream",
        action="append",
        choices=["default", "auxiliary", "ancillary"],
        help="Stream that should raise BOARD_NOT_READY-style drain errors. Repeat for multiple streams. Defaults to default.",
    )
    parser.add_argument("--no-recover", action="store_true", help="Fail on a synthetic stall instead of simulating stream restart.")
    parser.add_argument("--skip-edf", action="store_true", help="Skip EDF/signal-quality export for very large stress runs.")
    parser.add_argument("--supervised-process", action="store_true", help="Run child processes through LabRuntime restart handling.")
    parser.add_argument(
        "--supervised-stop-wedge",
        action="store_true",
        help="Run stop/cleanup wedge child through LabRuntime stop handling.",
    )
    parser.add_argument("--process-child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--request-parent-recovery", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--startup-wedge", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--startup-wedge-sleep-s", type=float, default=3600.0, help=argparse.SUPPRESS)
    parser.add_argument("--stop-wedge", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--stop-wedge-sleep-s", type=float, default=3600.0, help=argparse.SUPPRESS)
    parser.add_argument("--recovery-exit-code", type=int, default=PARENT_RECOVERY_EXIT_CODE, help=argparse.SUPPRESS)
    parser.add_argument("--fail-parts", type=int, default=1, help="Number of supervised synthetic child parts that exit for parent recovery.")
    parser.add_argument(
        "--failure-mode",
        action="append",
        choices=[PARENT_RECOVERY_FAILURE, STARTUP_WEDGE_FAILURE, BOARD_NOT_READY_FAILURE, NO_FAILURE],
        help=(
            "Supervised child failure mode. Repeat to model mixed chains such as "
            "parent-recovery followed by startup-wedge."
        ),
    )
    parser.add_argument("--part-capture-s", type=float, default=40.0, help="Seconds of synthetic data each supervised child writes.")
    parser.add_argument("--watchdog-timeout-s", type=float, default=None, help="Override supervised process watchdog timeout.")
    parser.add_argument("--watchdog-interval-s", type=float, default=None, help="Override supervised process watchdog polling interval.")
    parser.add_argument("--terminate-grace-s", type=float, default=None, help="Override supervised process terminate/kill grace.")
    parser.add_argument("--stop-grace-s", type=float, default=None, help="Override stop timeout for supervised stop-wedge flow.")
    parser.add_argument(
        "--startup-wedge-log-interval-s",
        type=float,
        default=None,
        help="Emit repeated synthetic startup-wedge log lines at this interval.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    duration_s = max(1.0, args.duration_s if args.duration_s is not None else args.hours * 3600.0)
    session_id = args.session_id or f"synthetic-soak-{int(duration_s)}s"
    if args.process_child:
        if args.startup_wedge:
            return run_startup_wedge_child(
                output_dir=Path(args.output_dir),
                session_id=session_id,
                label=args.label,
                requested_duration_s=args.requested_duration_s,
                sleep_s=args.startup_wedge_sleep_s,
                log_interval_s=args.startup_wedge_log_interval_s,
            )
        if args.stop_wedge:
            return run_stop_wedge_child(
                output_dir=Path(args.output_dir),
                session_id=session_id,
                label=args.label,
                duration_s=duration_s,
                requested_duration_s=args.requested_duration_s,
                drain_interval_s=args.drain_interval_s,
                export_edf=not args.skip_edf,
                sleep_s=args.stop_wedge_sleep_s,
            )
        return run_process_child(
            output_dir=Path(args.output_dir),
            session_id=session_id,
            label=args.label,
            duration_s=duration_s,
            requested_duration_s=args.requested_duration_s,
            drain_interval_s=args.drain_interval_s,
            request_parent_recovery=args.request_parent_recovery,
            export_edf=not args.skip_edf,
            recovery_exit_code=args.recovery_exit_code,
            board_not_ready_after_s=args.board_not_ready_after_s,
        )
    if args.supervised_process:
        result = run_supervised_synthetic_process_soak(
            output_dir=Path(args.output_dir),
            root_session_id=session_id,
            duration_s=duration_s,
            drain_interval_s=args.drain_interval_s,
            fail_parts=max(0, args.fail_parts),
            failure_modes=args.failure_mode,
            part_capture_s=args.part_capture_s,
            export_edf=not args.skip_edf,
            recovery_exit_code=args.recovery_exit_code,
            watchdog_timeout_s=args.watchdog_timeout_s,
            watchdog_interval_s=args.watchdog_interval_s,
            terminate_grace_s=args.terminate_grace_s,
            startup_wedge_sleep_s=args.startup_wedge_sleep_s,
            startup_wedge_log_interval_s=args.startup_wedge_log_interval_s,
        )
        print(
            json.dumps(
                {
                    "root_session_id": result.root_session_id,
                    "sessions": result.sessions,
                    "statuses": result.statuses,
                    "restarted_as": result.restarted_as,
                    "restart_timing": result.restart_timing,
                },
                indent=2,
                sort_keys=True,
            )
        )
        final_status = result.statuses.get(result.sessions[-1]) if result.sessions else None
        return 0 if final_status == "finished" else 1
    if args.supervised_stop_wedge:
        run_fn = globals().get("run_supervised_synthetic_stop_wedge")
        if not callable(run_fn):
            raise RuntimeError("Supervised stop-wedge mode is not available in this build.")
        result = run_fn(
            output_dir=Path(args.output_dir),
            session_id=session_id,
            duration_s=duration_s,
            part_capture_s=args.part_capture_s,
            drain_interval_s=args.drain_interval_s,
            export_edf=not args.skip_edf,
            stop_grace_s=args.stop_grace_s,
            terminate_grace_s=args.terminate_grace_s,
        )
        print(
            json.dumps(
                {
                    "root_session_id": result.session_id,
                    "sessions": [result.session_id],
                    "statuses": {result.session_id: result.status},
                    "restarted_as": {},
                    "error": result.error,
                    "files": result.files,
                    "child_returncode": result.child_returncode,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0 if result.status == "finished" else 1
    result = run_synthetic_soak(
        output_dir=Path(args.output_dir),
        session_id=session_id,
        duration_s=duration_s,
        drain_interval_s=args.drain_interval_s,
        real_time=args.real_time,
        stall_after_s=args.stall_after_s,
        repeat_after_s=args.repeat_after_s,
        drain_exception_at_s=args.drain_exception_at_s,
        drain_exception_streams=tuple(args.drain_exception_stream or ["default"]),
        persistent_drain_exception=args.persistent_drain_exception,
        backward_timestamp_after_s=args.backward_timestamp_after_s,
        backward_timestamp_offset_s=args.backward_timestamp_offset_s,
        forward_timestamp_after_s=args.forward_timestamp_after_s,
        forward_timestamp_offset_s=args.forward_timestamp_offset_s,
        board_not_ready_after_s=args.board_not_ready_after_s,
        board_not_ready_streams=tuple(args.board_not_ready_stream or ["default"]),
        recover_on_stall=not args.no_recover,
        export_edf=not args.skip_edf,
    )
    print(
        json.dumps(
            {
                "status": result.status,
                "error": result.error,
                "session_dir": str(result.session_dir),
                "capture_summary": result.capture_summary,
                "segment_counts": result.segment_counts,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0 if result.status == "finished" else 1


if __name__ == "__main__":
    raise SystemExit(main())
