"""Durable BrainFlow recording pipeline for Muse Sleep Lab."""

from __future__ import annotations

import json
import os
import platform
import stat
import sys
import tempfile
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock
from typing import Any, Callable, Protocol, cast

import mne
import numpy as np
from brainflow.board_shim import BoardIds, BoardShim, BrainFlowInputParams, BrainFlowPresets
from brainflow.data_filter import DataFilter

from .aisleep_runner import aisleep_environment_status
from .capture_materialization import (
    SEGMENT_DIR,
    SEGMENT_INDEX_FILE,
    assemble_brainflow_csv,
    publish_edf_atomically,
    read_brainflow_csv,
    validate_complete_segment_row,
    write_compressed_brainflow_csv,
)
from .quality import MUSE_CHANNELS, build_signal_quality_summary, rolling_band_power, summarize_quality
from .session_metadata import write_json_atomically, write_session_metadata
from .storage import ACTIVE_SESSION_STATES, SESSION_STATE_ASSEMBLING, Artifact, LabStore
from .timeutils import ensure_utc_datetime, utc_now, utc_now_iso

CHANNEL_NAMES_4 = ["TP9", "AF7", "AF8", "TP10"]
OTHER_EEG_NAMES = ["EEG_AUX1", "EEG_AUX2", "EEG_AUX3", "EEG_AUX4"]
LiveCallback = Callable[[dict[str, Any]], None]


class BoardDataDrainer(Protocol):
    def get_board_data(self, preset: BrainFlowPresets) -> np.ndarray: ...


MAX_STREAM_BUFFER_S = 3 * 60
DEFAULT_SAFETY_CAP_S = 12 * 60 * 60
MIN_SAFETY_CAP_S = 3.0
MAX_SAFETY_CAP_S = 12 * 60 * 60
MIN_FINAL_EEG_COVERAGE_FRACTION = 0.85
MIN_FINAL_EEG_COVERAGE_EXPECTED_S = 60
STREAM_RECOVERY_VERIFY_TIMEOUT_S = 20.0
LIVE_UPDATE_INTERVAL_S = 1.0
DEFAULT_CHECKPOINT_INTERVAL_S = 10.0
DEFAULT_CHECKPOINT_OVERLAP_S = 5.0
CHECKPOINT_ARTIFACT_KIND = "brainflow_eeg_checkpoint_segment"
CHECKPOINT_DIR = "checkpoints"
MAX_DURABLE_DRAIN_INTERVAL_S = 10.0
STREAM_STALL_TIMEOUT_S = 15.0
STREAM_RECOVERY_RETRY_SLEEP_S = 5.0
SIGNAL_QUALITY_ARTIFACT_KIND = "signal_quality_json"
SEGMENT_SCHEMA_VERSION = 1
CHANNEL_MAP_VERSION = 1
SEGMENT_INDEX_WRITE_LOCK = Lock()
ASSEMBLY_HEARTBEAT_MIN_INTERVAL_S = 2.0
PARENT_RECOVERY_EXIT_CODE = 75
PARENT_RECOVERY_STAGE = "parent_process_recovery_requested"
SUPPORTED_PREFLIGHT_BOARDS = (
    ("muse-s", "Muse S", "Accepted primary native macOS BLE path."),
    ("muse-s-athena", "Muse S Athena", "Diagnostic alternate for newer Athena firmware paths."),
    ("muse-s-bled", "Muse S BLED", "BLED112 dongle path; not native macOS BLE."),
    ("synthetic-headband", "Synthetic headband", "Generated Muse-shaped EEG through the normal recorder path."),
    ("synthetic", "Synthetic", "No-hardware test board."),
)


@dataclass(frozen=True)
class RecorderConfig:
    session_id: str
    output_dir: Path
    label: str = "sleep"
    board: str = "muse-s"
    run_until_stopped: bool = True
    safety_cap_s: float | None = None
    minutes: float | None = None
    serial_number: str | None = None
    mac_address: str | None = None
    preset: str | None = None
    timeout_s: float = 15.0
    low_latency: str = "false"
    include_other_eeg: bool = False
    synthetic: bool = False
    checkpoint_interval_s: float = DEFAULT_CHECKPOINT_INTERVAL_S
    checkpoint_window_s: float | None = None


def board_id_for(kind: str) -> int:
    if kind == "synthetic":
        return int(BoardIds.SYNTHETIC_BOARD.value)
    if kind == "synthetic-headband":
        return int(BoardIds.MUSE_S_BOARD.value)
    if kind == "muse-s-athena":
        item = getattr(BoardIds, "MUSE_S_ATHENA_BOARD", None) or getattr(BoardIds, "MUSE_S_ANTHENA_BOARD", None)
        if item is None:
            raise RuntimeError("BrainFlow does not expose the Muse S Athena/Anthena board; need BrainFlow 5.22.0+.")
        return int(item.value)
    if kind == "muse-s":
        return int(BoardIds.MUSE_S_BOARD.value)
    if kind == "muse-s-bled":
        item = getattr(BoardIds, "MUSE_S_BLED_BOARD", None)
        if item is None:
            raise RuntimeError("BrainFlow does not expose the Muse S BLED board.")
        return int(item.value)
    raise ValueError(f"Unsupported board: {kind}")


def preset_for(board: str, preset: str | None) -> str:
    if preset:
        return preset
    if board == "muse-s-athena":
        return "p1041"
    if board in {"muse-s", "muse-s-bled"}:
        return "p61"
    if board == "synthetic-headband":
        return "p61"
    return ""


def build_params(config: RecorderConfig) -> BrainFlowInputParams:
    params = BrainFlowInputParams()
    if config.serial_number:
        params.serial_number = config.serial_number
    if config.mac_address:
        params.mac_address = config.mac_address
    if config.timeout_s > 0:
        params.timeout = int(config.timeout_s)
    preset = preset_for(config.board, config.preset)
    if config.board == "muse-s-athena":
        params.other_info = f"preset={preset};low_latency={config.low_latency}"
    elif config.board in {"muse-s", "muse-s-bled"}:
        params.other_info = f"preset={preset}"
    return params


def safe_get_channels(method_name: str, board_id: int, preset: BrainFlowPresets) -> list[int]:
    def as_list(value: object) -> list[int]:
        if value is None:
            return []
        if isinstance(value, int):
            return [value]
        if not isinstance(value, Iterable) or isinstance(value, (str, bytes)):
            return []
        channels: list[int] = []
        for item in value:
            try:
                channels.append(int(cast(Any, item)))
            except (TypeError, ValueError):
                continue
        return channels

    method = getattr(BoardShim, method_name, None)
    if method is None:
        return []
    try:
        return as_list(method(board_id, preset))
    except TypeError:
        try:
            return as_list(method(board_id))
        except Exception:
            return []
    except Exception:
        return []


def safe_sampling_rate(board_id: int, preset: BrainFlowPresets = BrainFlowPresets.DEFAULT_PRESET) -> int | None:
    try:
        return int(BoardShim.get_sampling_rate(board_id, preset))
    except TypeError:
        try:
            return int(BoardShim.get_sampling_rate(board_id))
        except Exception:
            return None
    except Exception:
        return None


def channel_map(board_id: int) -> dict[str, Any]:
    if board_id == int(BoardIds.SYNTHETIC_BOARD.value):
        return {
            "default": {
                "sampling_rate_hz": 256,
                "eeg_channels": [1, 2, 3, 4],
                "other_channels": [],
                "accel_channels": [],
                "gyro_channels": [],
                "ppg_channels": [],
                "optical_channels": [],
                "battery_channel": [],
                "timestamp_channel": [9],
            },
            "auxiliary": {
                "sampling_rate_hz": None,
                "eeg_channels": [],
                "other_channels": [],
                "accel_channels": [],
                "gyro_channels": [],
                "ppg_channels": [],
                "optical_channels": [],
                "battery_channel": [],
                "timestamp_channel": [],
            },
            "ancillary": {
                "sampling_rate_hz": None,
                "eeg_channels": [],
                "other_channels": [],
                "accel_channels": [],
                "gyro_channels": [],
                "ppg_channels": [],
                "optical_channels": [],
                "battery_channel": [],
                "timestamp_channel": [],
            },
        }
    presets = {
        "default": BrainFlowPresets.DEFAULT_PRESET,
        "auxiliary": BrainFlowPresets.AUXILIARY_PRESET,
        "ancillary": BrainFlowPresets.ANCILLARY_PRESET,
    }
    return {
        name: {
            "sampling_rate_hz": safe_sampling_rate(board_id, preset),
            "eeg_channels": safe_get_channels("get_eeg_channels", board_id, preset),
            "other_channels": safe_get_channels("get_other_channels", board_id, preset),
            "accel_channels": safe_get_channels("get_accel_channels", board_id, preset),
            "gyro_channels": safe_get_channels("get_gyro_channels", board_id, preset),
            "ppg_channels": safe_get_channels("get_ppg_channels", board_id, preset),
            "optical_channels": safe_get_channels("get_optical_channels", board_id, preset),
            "battery_channel": safe_get_channels("get_battery_channel", board_id, preset),
            "timestamp_channel": safe_get_channels("get_timestamp_channel", board_id, preset),
        }
        for name, preset in presets.items()
    }


def _board_descr_channel_map(board_id: int) -> dict[str, Any]:
    if board_id == int(BoardIds.SYNTHETIC_BOARD.value):
        return channel_map(board_id)

    presets = {
        "default": BrainFlowPresets.DEFAULT_PRESET,
        "auxiliary": BrainFlowPresets.AUXILIARY_PRESET,
        "ancillary": BrainFlowPresets.ANCILLARY_PRESET,
    }
    return {name: _board_descr_preset_map(board_id, preset) for name, preset in presets.items()}


def _board_descr_preset_map(board_id: int, preset: BrainFlowPresets) -> dict[str, Any]:
    try:
        descr = BoardShim.get_board_descr(board_id, preset)
    except Exception:
        descr = {}

    def channel_list(key: str) -> list[int]:
        value = descr.get(key)
        if value is None:
            return []
        if isinstance(value, int):
            return [value]
        return list(value)

    return {
        "sampling_rate_hz": descr.get("sampling_rate"),
        "eeg_channels": channel_list("eeg_channels"),
        "other_channels": channel_list("other_channels"),
        "accel_channels": channel_list("accel_channels"),
        "gyro_channels": channel_list("gyro_channels"),
        "ppg_channels": channel_list("ppg_channels"),
        "optical_channels": channel_list("optical_channels"),
        "battery_channel": channel_list("battery_channel"),
        "timestamp_channel": channel_list("timestamp_channel"),
    }


def brainflow_version() -> str | None:
    try:
        return str(BoardShim.get_version())
    except Exception:
        return None


def build_preflight_report() -> dict[str, Any]:
    boards: list[dict[str, Any]] = []
    for board, label, note in SUPPORTED_PREFLIGHT_BOARDS:
        try:
            board_id = board_id_for(board)
            descriptor_map = synthetic_headband_channel_map() if board == "synthetic-headband" else _board_descr_channel_map(board_id)
            default_descriptor = descriptor_map.get("default", {})
            eeg_channels = default_descriptor.get("eeg_channels") or []
            descriptor_usable = bool(default_descriptor.get("sampling_rate_hz")) and bool(eeg_channels)
            category = {
                "muse-s": "primary",
                "muse-s-athena": "diagnostic",
                "muse-s-bled": "dongle-dependent",
                "synthetic-headband": "synthetic",
                "synthetic": "synthetic",
            }[board]
            connection_kind = "native_bluetooth" if board in {"muse-s", "muse-s-athena"} else "bled112_dongle" if board == "muse-s-bled" else "synthetic"
            boards.append(
                {
                    "board": board,
                    "label": label,
                    "board_id": board_id,
                    "default_preset": preset_for(board, None),
                    # Preserve the original meaning: BrainFlow exposes this board ID.
                    # Descriptor usability is a stricter, separately named fact.
                    "available": True,
                    "static_usable": descriptor_usable,
                    "support_category": category,
                    "connection_kind": connection_kind,
                    "sampling_rate_hz": default_descriptor.get("sampling_rate_hz"),
                    "eeg_channel_count": len(eeg_channels),
                    "channel_map": descriptor_map,
                    "eeg_channel_names": CHANNEL_NAMES_4,
                    "note": note,
                }
            )
        except Exception as exc:
            boards.append(
                {
                    "board": board,
                    "label": label,
                    "board_id": None,
                    "default_preset": preset_for(board, None),
                    "available": False,
                    "static_usable": False,
                    "support_category": "unknown",
                    "connection_kind": "unknown",
                    "sampling_rate_hz": None,
                    "eeg_channel_count": 0,
                    "channel_map": {},
                    "eeg_channel_names": CHANNEL_NAMES_4,
                    "note": f"{note} Unavailable: {exc}",
                }
            )

    system = platform.system()
    mac_version = platform.mac_ver()[0] if system == "Darwin" else ""
    bluetooth = _static_bluetooth_readiness(system)
    aisleep = aisleep_environment_status()
    return {
        "brainflow": {
            "version": brainflow_version(),
        },
        "platform": {
            "python": sys.version.split()[0],
            "system": system,
            "release": platform.release(),
            "machine": platform.machine(),
            "platform": platform.platform(),
            "macos": mac_version or None,
        },
        "defaults": {
            "board": "muse-s",
            "preset": "p61",
            "timeout_s": 15.0,
        },
        "boards": boards,
        "bluetooth": bluetooth,
        "aisleep": {key: aisleep.get(key) for key in ("ready", "status", "summary")},
    }


class SyntheticHeadbandBoard:
    """BrainFlow-shaped generated headband for product-path soak tests."""

    def __init__(self) -> None:
        self._prepared = False
        self._streaming = False
        self._started_monotonic = 0.0
        self._drained_until_s = {
            int(BrainFlowPresets.DEFAULT_PRESET.value): 0.0,
            int(BrainFlowPresets.AUXILIARY_PRESET.value): 0.0,
            int(BrainFlowPresets.ANCILLARY_PRESET.value): 0.0,
        }

    def prepare_session(self) -> None:
        self._prepared = True

    def start_stream(self, num_samples: int | None = None) -> None:
        del num_samples
        if not self._prepared:
            raise RuntimeError("Synthetic headband session is not prepared.")
        self._streaming = True
        self._started_monotonic = time.monotonic()
        self._drained_until_s = {key: 0.0 for key in self._drained_until_s}

    def is_prepared(self) -> bool:
        return self._prepared

    def stop_stream(self) -> None:
        self._streaming = False

    def release_session(self) -> None:
        self._streaming = False
        self._prepared = False

    def get_board_data(self, preset: BrainFlowPresets) -> np.ndarray:
        preset_value = int(preset.value)
        elapsed = self._elapsed_s()
        start_s = self._drained_until_s.get(preset_value, 0.0)
        if elapsed <= start_s:
            return np.empty((0, 0))
        self._drained_until_s[preset_value] = elapsed
        return self._chunk_for_preset(preset, start_s, elapsed)

    def get_current_board_data(self, num_samples: int, preset: BrainFlowPresets = BrainFlowPresets.DEFAULT_PRESET) -> np.ndarray:
        sfreq = _synthetic_headband_sfreq(preset)
        elapsed = self._elapsed_s()
        window_s = max(0.0, min(elapsed, num_samples / sfreq if sfreq else 0.0))
        if window_s <= 0:
            return np.empty((0, 0))
        return self._chunk_for_preset(preset, elapsed - window_s, elapsed)

    def _elapsed_s(self) -> float:
        if not self._streaming:
            return 0.0
        return max(0.0, time.monotonic() - self._started_monotonic)

    def _chunk_for_preset(self, preset: BrainFlowPresets, start_s: float, stop_s: float) -> np.ndarray:
        sfreq = _synthetic_headband_sfreq(preset)
        sample_count = max(0, int(round((stop_s - start_s) * sfreq)))
        if sample_count <= 0:
            return np.empty((0, 0))
        t = start_s + np.arange(sample_count) / sfreq
        if preset == BrainFlowPresets.DEFAULT_PRESET:
            data = np.zeros((10, sample_count), dtype=np.float64)
            data[1, :] = 35 * np.sin(2 * np.pi * 10.0 * t) + 8 * np.sin(2 * np.pi * 1.1 * t)
            data[2, :] = 26 * np.sin(2 * np.pi * 8.0 * t + 0.4) + 6 * np.sin(2 * np.pi * 0.9 * t)
            data[3, :] = 23 * np.sin(2 * np.pi * 6.0 * t + 0.2) + 5 * np.sin(2 * np.pi * 1.3 * t)
            data[4, :] = 20 * np.sin(2 * np.pi * 12.0 * t + 0.8) + 4 * np.sin(2 * np.pi * 0.7 * t)
            data[9, :] = t
            return data
        if preset == BrainFlowPresets.AUXILIARY_PRESET:
            data = np.zeros((9, sample_count), dtype=np.float64)
            data[1, :] = 0.02 * np.sin(2 * np.pi * 0.10 * t)
            data[2, :] = 0.02 * np.cos(2 * np.pi * 0.08 * t)
            data[3, :] = 1.0 + 0.01 * np.sin(2 * np.pi * 0.05 * t)
            data[4, :] = 0.01 * np.sin(2 * np.pi * 0.12 * t)
            data[5, :] = 0.01 * np.cos(2 * np.pi * 0.11 * t)
            data[6, :] = 0.01 * np.sin(2 * np.pi * 0.09 * t)
            data[7, :] = t
            return data
        data = np.zeros((6, sample_count), dtype=np.float64)
        data[1, :] = 50000 + 100 * np.sin(2 * np.pi * 1.0 * t)
        data[2, :] = 48000 + 80 * np.cos(2 * np.pi * 1.2 * t)
        data[3, :] = 47000 + 60 * np.sin(2 * np.pi * 0.8 * t)
        data[4, :] = t
        return data


def synthetic_headband_channel_map() -> dict[str, Any]:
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


def _synthetic_headband_sfreq(preset: BrainFlowPresets) -> int:
    if preset == BrainFlowPresets.AUXILIARY_PRESET:
        return 52
    if preset == BrainFlowPresets.ANCILLARY_PRESET:
        return 64
    return 256


def _static_bluetooth_readiness(system: str) -> dict[str, Any]:
    launcher = Path(__file__).resolve().parents[1] / "dist" / "Muse Sleep Lab Center.app"
    if system != "Darwin":
        return {
            "status": "unsupported_platform",
            "launcher_context": "unsupported",
            "ready": False,
            "note": (
                "Static preflight cannot prepare native Muse Bluetooth capture on this platform. "
                "It does not scan or connect to Muse hardware."
            ),
        }
    if os.environ.get("MUSE_SLEEP_LAB_LAUNCHED_BY_APP") == "1":
        return {
            "status": "launcher_active",
            "launcher_context": "active",
            "ready": True,
            "note": (
                "The backend reports active launcher context. This static check does not scan or connect to Muse hardware; "
                "headset connection and live samples are checked only after Start."
            ),
        }
    launcher_available = launcher.exists()
    return {
        "status": "launcher_available_inactive" if launcher_available else "launcher_missing",
        "launcher_context": "available_inactive" if launcher_available else "missing",
        "ready": False,
        "note": (
            ("The launcher is available but did not launch this backend. Open it before native Muse Bluetooth recordings; "
             if launcher_available else "The launcher is missing. Build and open it before native Muse Bluetooth recordings; ")
            + "this preflight does not scan or connect to hardware."
        ),
    }


def clean_label(label: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in ("-", "_") else "-" for ch in label.strip())
    return cleaned.strip("-") or "sleep"


def stream_buffer_samples(board_id: int) -> int:
    sfreq = safe_sampling_rate(board_id) or 256
    return int(max(sfreq * 60, sfreq * MAX_STREAM_BUFFER_S))


def recording_safety_cap_s(config: RecorderConfig) -> float | None:
    if config.safety_cap_s is not None:
        return _bounded_safety_cap_s(config.safety_cap_s)
    if config.minutes is not None:
        return _bounded_safety_cap_s(float(config.minutes) * 60.0)
    return None


def _bounded_safety_cap_s(value: float) -> float:
    return min(MAX_SAFETY_CAP_S, max(MIN_SAFETY_CAP_S, float(value)))


def _recording_progress(elapsed: float, safety_cap_s: float | None) -> float:
    if safety_cap_s is None or safety_cap_s <= 0:
        return 0.5
    return min(0.95, elapsed / safety_cap_s)


def recording_progress_summary(
    session_dir: Path,
    *,
    phase: str,
    stream_started: bool | None = None,
    connected: bool | None = None,
    latest_sample_count: int | None = None,
    first_sample_elapsed_s: float | None = None,
    last_sample_elapsed_s: float | None = None,
) -> dict[str, Any]:
    default_rows: list[dict[str, Any]] = []
    segment_index = session_dir / SEGMENT_DIR / SEGMENT_INDEX_FILE
    try:
        lines = segment_index.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict) or row.get("stream_kind") != "default":
            continue
        default_rows.append(row)

    segment_sample_count = 0
    last_segment_sample_count: int | None = None
    last_segment_index: int | None = None
    first_sample_time: float | None = None
    last_sample_time: float | None = None
    first_elapsed = first_sample_elapsed_s
    last_elapsed = last_sample_elapsed_s
    for row in default_rows:
        sample_count = _as_int(row.get("sample_count")) or 0
        segment_sample_count += sample_count
        row_segment_index = _as_int(row.get("segment_index"))
        if row_segment_index is not None and (last_segment_index is None or row_segment_index >= last_segment_index):
            last_segment_index = row_segment_index
            last_segment_sample_count = sample_count
        row_first_time = _as_float_or_none(row.get("first_timestamp"))
        row_last_time = _as_float_or_none(row.get("last_timestamp"))
        row_first_elapsed = _as_float_or_none(row.get("elapsed_start_s"))
        row_last_elapsed = _as_float_or_none(row.get("elapsed_end_s"))
        if row_first_time is not None and (first_sample_time is None or row_first_time < first_sample_time):
            first_sample_time = row_first_time
        if row_last_time is not None and (last_sample_time is None or row_last_time > last_sample_time):
            last_sample_time = row_last_time
        if row_first_elapsed is not None and (first_elapsed is None or row_first_elapsed < first_elapsed):
            first_elapsed = row_first_elapsed
        if row_last_elapsed is not None and (last_elapsed is None or row_last_elapsed > last_elapsed):
            last_elapsed = row_last_elapsed

    latest_count = latest_sample_count if latest_sample_count is not None else None
    if segment_sample_count:
        latest_count = max(segment_sample_count, int(latest_count or 0))
    has_default_segments = bool(default_rows)
    has_eeg_samples = bool(latest_count and latest_count > 0)
    evidence_source = "segment_index" if has_default_segments else ("live_event" if latest_count else "recorder_state")
    summary: dict[str, Any] = {
        "phase": phase,
        "stream_started": stream_started,
        "connected": connected,
        "has_default_segments": has_default_segments,
        "has_eeg_samples": has_eeg_samples,
        "latest_sample_count": latest_count or 0,
        "sample_count": latest_count or 0,
        "default_segment_count": len(default_rows),
        "segment_sample_count": segment_sample_count,
        "last_segment_sample_count": last_segment_sample_count,
        "last_segment_index": last_segment_index,
        "first_sample_time": first_sample_time,
        "last_sample_time": last_sample_time,
        "first_sample_elapsed_s": _rounded_or_none(first_elapsed),
        "last_sample_elapsed_s": _rounded_or_none(last_elapsed),
        "evidence_source": evidence_source,
    }
    return summary


def recording_job_result(
    session_dir: Path,
    *,
    phase: str,
    files: dict[str, str] | None = None,
    data_summary: dict[str, Any] | None = None,
    capture_summary: dict[str, Any] | None = None,
    segment_integrity: dict[str, Any] | None = None,
    stream_started: bool | None = None,
    connected: bool | None = None,
    latest_sample_count: int | None = None,
    first_sample_elapsed_s: float | None = None,
    last_sample_elapsed_s: float | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "recording_progress": recording_progress_summary(
            session_dir,
            phase=phase,
            stream_started=stream_started,
            connected=connected,
            latest_sample_count=latest_sample_count,
            first_sample_elapsed_s=first_sample_elapsed_s,
            last_sample_elapsed_s=last_sample_elapsed_s,
        )
    }
    if files is not None:
        result["files"] = files
    if data_summary is not None:
        result["data_summary"] = data_summary
    if capture_summary is not None:
        result["capture_summary"] = capture_summary
    if segment_integrity is not None:
        result["segment_integrity"] = segment_integrity
    result["sample_count"] = result["recording_progress"]["latest_sample_count"]
    return result


def assembly_heartbeat(
    session_dir: Path,
    metadata: dict[str, Any],
    stage: str,
    *,
    force: bool = False,
    **fields: Any,
) -> None:
    now = utc_now_iso()
    assembly = metadata.get("assembly")
    if not isinstance(assembly, dict):
        assembly = {"started_at": now}
    assembly = cast(dict[str, Any], assembly)
    last_written = _as_float_or_none(assembly.get("last_heartbeat_monotonic_s"))
    current_monotonic = time.monotonic()
    if not force and last_written is not None and current_monotonic - last_written < ASSEMBLY_HEARTBEAT_MIN_INTERVAL_S:
        assembly.update({"stage": stage, **fields})
        metadata["assembly"] = assembly
        return
    assembly.update(
        {
            "stage": stage,
            "last_heartbeat_at": now,
            "last_heartbeat_monotonic_s": round(current_monotonic, 3),
            **fields,
        }
    )
    metadata["assembly"] = assembly
    _write_metadata(session_dir, metadata)


def complete_assembly_heartbeat(session_dir: Path, metadata: dict[str, Any], *, status: str) -> None:
    assembly = metadata.get("assembly")
    if not isinstance(assembly, dict):
        assembly = {}
    assembly = cast(dict[str, Any], assembly)
    assembly.update({"stage": "complete", "completed_at": utc_now_iso(), "status": status})
    metadata["assembly"] = assembly
    _write_metadata(session_dir, metadata)


def _rounded_or_none(value: float | None) -> float | None:
    return round(float(value), 3) if value is not None else None


def _safety_cap_reached(start_monotonic: float, safety_cap_s: float | None) -> bool:
    return safety_cap_s is not None and time.monotonic() - start_monotonic >= safety_cap_s


def eeg_capture_summary(eeg_data: np.ndarray, board_id: int, metadata: dict[str, Any]) -> dict[str, Any]:
    sample_count = int(eeg_data.shape[1]) if eeg_data.size else 0
    return eeg_capture_summary_from_counts(sample_count, board_id, metadata, timestamp_duration_s=_timestamp_duration_s_for_eeg(eeg_data, board_id, metadata))


def eeg_capture_summary_from_counts(
    sample_count: int,
    board_id: int,
    metadata: dict[str, Any],
    *,
    timestamp_duration_s: float | None = None,
) -> dict[str, Any]:
    channel_info_obj = metadata.get("channel_map")
    channel_info = cast(dict[str, Any], channel_info_obj) if isinstance(channel_info_obj, dict) else channel_map(board_id)
    default_info_obj = channel_info.get("default")
    default_info = cast(dict[str, Any], default_info_obj) if isinstance(default_info_obj, dict) else {}
    sfreq = _as_positive_float(default_info.get("sampling_rate_hz")) or float(safe_sampling_rate(board_id) or 0)
    sample_duration_s = sample_count / sfreq if sfreq > 0 else None
    duration_candidates = [value for value in [sample_duration_s, timestamp_duration_s] if value is not None and value >= 0]
    capture_duration_s = min(duration_candidates) if duration_candidates else 0.0
    expected_duration_s = _as_positive_float(metadata.get("actual_duration_s")) or _as_positive_float(metadata.get("requested_duration_s"))
    coverage_fraction = capture_duration_s / expected_duration_s if expected_duration_s and expected_duration_s > 0 else None
    return {
        "sample_count": sample_count,
        "sampling_rate_hz": sfreq or None,
        "sample_duration_s": round(sample_duration_s, 3) if sample_duration_s is not None else None,
        "timestamp_duration_s": round(timestamp_duration_s, 3) if timestamp_duration_s is not None else None,
        "eeg_capture_duration_s": round(capture_duration_s, 3),
        "expected_duration_s": round(expected_duration_s, 3) if expected_duration_s is not None else None,
        "coverage_fraction": round(coverage_fraction, 4) if coverage_fraction is not None else None,
    }


def _timestamp_duration_s_for_eeg(eeg_data: np.ndarray, board_id: int, metadata: dict[str, Any]) -> float | None:
    channel_info_obj = metadata.get("channel_map")
    channel_info = cast(dict[str, Any], channel_info_obj) if isinstance(channel_info_obj, dict) else channel_map(board_id)
    default_info_obj = channel_info.get("default")
    default_info = cast(dict[str, Any], default_info_obj) if isinstance(default_info_obj, dict) else {}
    return _timestamp_duration_s(eeg_data, default_info)


def eeg_coverage_error(capture_summary: dict[str, Any]) -> str | None:
    expected_duration_s = _as_positive_float(capture_summary.get("expected_duration_s"))
    if expected_duration_s is None or expected_duration_s < MIN_FINAL_EEG_COVERAGE_EXPECTED_S:
        return None
    captured_duration_s = _as_positive_float(capture_summary.get("eeg_capture_duration_s")) or 0.0
    coverage_fraction = captured_duration_s / expected_duration_s if expected_duration_s > 0 else 0.0
    if coverage_fraction >= MIN_FINAL_EEG_COVERAGE_FRACTION:
        return None
    return (
        f"EEG stream covered only {captured_duration_s:.1f}s of {expected_duration_s:.1f}s; "
        "recording likely froze before completion."
    )


def eeg_stream_integrity_error(metadata: dict[str, Any]) -> str | None:
    errors_obj = metadata.get("errors")
    errors = cast(list[dict[str, Any]], errors_obj) if isinstance(errors_obj, list) else []
    for item in errors:
        stage = str(item.get("stage") or "")
        if stage in {"stream_stall", "stream_recovery_unverified"}:
            return "EEG stream stalled during recording; saved partial data but capture was not continuous."
        if stage.startswith(("durable_drain:", "write_segment:", "segment_index:")):
            return "Durable capture reported a drain, segment-write, or index failure; recording integrity is unverified."
    return None


def finalize_partial_recording_from_segments(
    config: RecorderConfig,
    store: LabStore,
    session_dir: Path,
    *,
    error: str,
) -> dict[str, Any]:
    metadata = _read_metadata_file(session_dir)
    metadata.setdefault("schema_version", 1)
    metadata.setdefault("session_id", config.session_id)
    metadata.setdefault("board", config.board)
    board_id = int(metadata.get("board_id") or board_id_for(config.board))
    metadata["board_id"] = board_id
    metadata.setdefault("preset", preset_for(config.board, config.preset))
    metadata.setdefault("channel_map", channel_map(board_id))
    metadata.setdefault("files", {})
    errors = metadata.get("errors")
    if not isinstance(errors, list):
        errors = []
    metadata["errors"] = errors
    if not any(item.get("stage") == "parent_partial_finalize" and item.get("error") == error for item in errors if isinstance(item, dict)):
        errors.append({"at": utc_now_iso(), "stage": "parent_partial_finalize", "error": error})

    session = store.get_session(config.session_id)
    actual_duration_s = _duration_from_session(session)
    if actual_duration_s is None:
        actual_duration_s = _max_segment_elapsed_s(session_dir)
    if actual_duration_s is not None:
        metadata["actual_duration_s"] = round(actual_duration_s, 3)

    assembly_heartbeat(session_dir, metadata, "reconcile_catalog", force=True)
    try:
        store.reconcile_session_catalog(config.session_id)
    except Exception as exc:
        metadata["errors"].append({"at": utc_now_iso(), "stage": "pre_assembly_reconcile", "error": str(exc)})
    _cleanup_partial_finalization_temps(session_dir, metadata)
    reconcile_segment_integrity(session_dir, metadata)
    paths = _complete_segment_paths(session_dir, metadata)
    files = _as_file_map(metadata.get("files"))
    segment_summaries: dict[str, dict[str, int]] = {}
    eeg_data = np.empty((0, 0))
    imu_data = np.empty((0, 0))
    ancillary_data = np.empty((0, 0))

    default_paths = paths["default"]
    if default_paths:
        summary = assemble_brainflow_csv(
            default_paths,
            session_dir / "brainflow_eeg.csv.gz",
            metadata,
            "parent_default_segments",
            board_id=board_id,
            stream_name="default",
            heartbeat=lambda stage, fields: assembly_heartbeat(session_dir, metadata, stage, **fields),
        )
        if summary["sample_count"] > 0:
            segment_summaries["default"] = summary
            files["brainflow_eeg_csv"] = "brainflow_eeg.csv.gz"
            _add_artifact_once(store, config.session_id, Artifact("brainflow_eeg_csv", str(session_dir / "brainflow_eeg.csv.gz"), summary))
            eeg_data = read_brainflow_csv(session_dir / "brainflow_eeg.csv.gz", metadata, "parent_default_final")
        metadata["durable_source"] = "default_segments"
    auxiliary_paths = paths["auxiliary"]
    if auxiliary_paths:
        summary = assemble_brainflow_csv(
            auxiliary_paths,
            session_dir / "brainflow_imu.csv.gz",
            metadata,
            "parent_auxiliary_segments",
            board_id=board_id,
            stream_name="auxiliary",
            heartbeat=lambda stage, fields: assembly_heartbeat(session_dir, metadata, stage, **fields),
        )
        if summary["sample_count"] > 0:
            segment_summaries["auxiliary"] = summary
            files["brainflow_imu_csv"] = "brainflow_imu.csv.gz"
            _add_artifact_once(store, config.session_id, Artifact("brainflow_imu_csv", str(session_dir / "brainflow_imu.csv.gz"), summary))
            imu_data = read_brainflow_csv(session_dir / "brainflow_imu.csv.gz", metadata, "parent_auxiliary_final")
    ancillary_paths = paths["ancillary"]
    if ancillary_paths:
        summary = assemble_brainflow_csv(
            ancillary_paths,
            session_dir / "brainflow_ancillary.csv.gz",
            metadata,
            "parent_ancillary_segments",
            board_id=board_id,
            stream_name="ancillary",
            heartbeat=lambda stage, fields: assembly_heartbeat(session_dir, metadata, stage, **fields),
        )
        if summary["sample_count"] > 0:
            segment_summaries["ancillary"] = summary
            files["brainflow_ancillary_csv"] = "brainflow_ancillary.csv.gz"
            _add_artifact_once(store, config.session_id, Artifact("brainflow_ancillary_csv", str(session_dir / "brainflow_ancillary.csv.gz"), summary))
            ancillary_data = read_brainflow_csv(session_dir / "brainflow_ancillary.csv.gz", metadata, "parent_ancillary_final")

    metadata["data_summary"] = {
        "default": segment_summaries.get("default") or _data_summary(eeg_data),
        "auxiliary": segment_summaries.get("auxiliary") or _data_summary(imu_data),
        "ancillary": segment_summaries.get("ancillary") or _data_summary(ancillary_data),
        "checkpoint_segments": len(default_paths),
        "auxiliary_segments": len(auxiliary_paths),
        "ancillary_segments": len(ancillary_paths),
    }
    segment_index = session_dir / SEGMENT_DIR / SEGMENT_INDEX_FILE
    if segment_index.exists():
        metadata["segment_index"] = str(segment_index.relative_to(session_dir))
    if "default" in segment_summaries:
        metadata["capture_summary"] = eeg_capture_summary_from_counts(segment_summaries["default"]["sample_count"], board_id, metadata)
    else:
        metadata["capture_summary"] = eeg_capture_summary(eeg_data, board_id, metadata)

    assembly_heartbeat(session_dir, metadata, "derived_artifacts", force=True)
    files = _write_recording_artifacts(
        config,
        store,
        session_dir,
        metadata,
        board_id,
        eeg_data,
        imu_data,
        ancillary_data,
        files=files,
        write_csv=False,
    )
    metadata["files"] = files
    metadata["stopped_at_iso"] = str((session or {}).get("stopped_at") or utc_now_iso())
    complete_assembly_heartbeat(session_dir, metadata, status="partial_failed")
    _write_metadata(session_dir, metadata)
    # Reassembling a legacy part replaces its plain CSVs with compressed ones;
    # drop catalog rows that still name the replaced files. A failure here
    # would leave the catalog naming missing files, so it propagates.
    store.reconcile_session_catalog(config.session_id)
    return {
        "files": files,
        "data_summary": metadata["data_summary"],
        "capture_summary": metadata["capture_summary"],
        "segment_integrity": metadata.get("segment_integrity", {}),
        "segment_counts": {
            "default": len(default_paths),
            "auxiliary": len(auxiliary_paths),
            "ancillary": len(ancillary_paths),
        },
    }


def assemble_session_artifacts_from_segments(
    store: LabStore,
    session_id: str,
    *,
    reason: str = "Explicit post-capture artifact assembly from durable segments.",
    allow_active: bool = False,
) -> dict[str, Any]:
    session = store.get_session(session_id)
    if session is None:
        raise KeyError(f"Unknown session: {session_id}")
    status = str(session.get("status") or "").lower()
    if status in ACTIVE_SESSION_STATES and not allow_active:
        raise RuntimeError(f"Session {session_id} is still {status}; stop recording before assembling artifacts.")
    session_dir = Path(str(session.get("output_dir") or store.base_dir / session_id))
    segment_index = session_dir / SEGMENT_DIR / SEGMENT_INDEX_FILE
    if segment_index.is_symlink():
        raise RuntimeError(f"Session {session_id} has no durable segment index to assemble.")
    if not segment_index.is_file() and not _complete_segment_paths(session_dir)["default"]:
        raise RuntimeError(f"Session {session_id} has no durable EEG segments to assemble.")
    metadata = _read_metadata_file(session_dir)
    board = str(session.get("board") or metadata.get("board") or "muse-s")
    config = RecorderConfig(
        session_id=session_id,
        label=str(session.get("label") or metadata.get("label") or "sleep"),
        board=board,
        output_dir=store.base_dir,
        run_until_stopped=False,
        safety_cap_s=float(session.get("requested_duration_s") or metadata.get("requested_duration_s") or 0.0) or None,
        preset=str(session.get("preset") or metadata.get("preset")) if (session.get("preset") or metadata.get("preset")) else None,
        include_other_eeg=bool(metadata.get("include_other_eeg")),
        synthetic=board == "synthetic",
    )
    result = finalize_partial_recording_from_segments(config, store, session_dir, error=reason)
    files = result.get("files")
    data_summary = result.get("data_summary")
    default_summary = data_summary.get("default") if isinstance(data_summary, dict) else None
    eeg_relative = files.get("brainflow_eeg_csv") if isinstance(files, dict) else None
    eeg_path = session_dir / "brainflow_eeg.csv.gz"
    sample_count = _as_int(default_summary.get("sample_count")) if isinstance(default_summary, dict) else None
    row_count = _as_int(default_summary.get("row_count")) if isinstance(default_summary, dict) else None
    if (
        eeg_relative != "brainflow_eeg.csv.gz"
        or eeg_path.is_symlink()
        or not eeg_path.is_file()
        or sample_count is None
        or sample_count < 2
        or row_count is None
        or row_count < 2
    ):
        raise RuntimeError(
            f"Session {session_id} artifact assembly did not produce a usable EEG CSV from durable segments."
        )
    result["session_status"] = status
    result["segment_index"] = str(segment_index)
    return result


def write_brainflow_csv(data: np.ndarray, out_file: Path) -> bool:
    if data.size == 0 or data.shape[1] == 0:
        return False
    out_file.parent.mkdir(parents=True, exist_ok=True)
    DataFilter.write_file(data, str(out_file), "w")
    return True


def write_brainflow_csv_atomic(data: np.ndarray, out_file: Path) -> bool:
    if data.size == 0 or data.shape[1] == 0:
        return False
    out_file.parent.mkdir(parents=True, exist_ok=True)
    if out_file.parent.is_symlink():
        raise RuntimeError(f"BrainFlow CSV parent cannot be a symbolic link: {out_file.parent}")
    if out_file.is_symlink():
        raise RuntimeError(f"BrainFlow CSV target cannot be a symbolic link: {out_file}")
    if out_file.exists():
        raise FileExistsError(f"Refusing to overwrite an existing BrainFlow CSV: {out_file}")

    legacy_tmp = out_file.with_name(f".{out_file.name}.tmp")
    if legacy_tmp.is_symlink():
        raise RuntimeError(f"BrainFlow CSV temporary target cannot be a symbolic link: {legacy_tmp}")

    descriptor, tmp_name = tempfile.mkstemp(
        dir=out_file.parent,
        prefix=f".{out_file.name}.",
        suffix=".tmp",
    )
    tmp_file = Path(tmp_name)
    original_stat = os.fstat(descriptor)
    os.close(descriptor)
    published = False
    try:
        DataFilter.write_file(data, str(tmp_file), "w")
        read_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(tmp_file, read_flags)
        try:
            current_stat = os.fstat(descriptor)
            if (
                not stat.S_ISREG(current_stat.st_mode)
                or current_stat.st_dev != original_stat.st_dev
                or current_stat.st_ino != original_stat.st_ino
            ):
                raise RuntimeError(f"BrainFlow CSV temporary file changed during publication: {tmp_file}")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(tmp_file, out_file)
        published = True
        try:
            _fsync_directory(out_file.parent)
        except Exception as exc:
            try:
                published_stat = out_file.lstat()
                if published_stat.st_dev != original_stat.st_dev or published_stat.st_ino != original_stat.st_ino:
                    raise RuntimeError("published target changed before rollback")
                out_file.unlink()
                _fsync_directory(out_file.parent)
            except Exception as cleanup_exc:
                raise RuntimeError(
                    f"BrainFlow CSV directory sync failed and rollback was incomplete: {cleanup_exc}"
                ) from exc
            raise
        return True
    finally:
        if not published and (tmp_file.exists() or tmp_file.is_symlink()):
            tmp_file.unlink()


def _fsync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def resolve_eeg_names(count: int) -> list[str]:
    names = CHANNEL_NAMES_4[: min(count, len(CHANNEL_NAMES_4))]
    extra_count = count - len(names)
    if extra_count > 0:
        names.extend(OTHER_EEG_NAMES[:extra_count])
    while len(names) < count:
        names.append(f"EEG_{len(names) + 1}")
    return names


def eeg_rows_for_export(eeg_data: np.ndarray, board_id: int, include_other: bool) -> tuple[list[int], list[str], int | None]:
    default = BrainFlowPresets.DEFAULT_PRESET
    if board_id == int(BoardIds.SYNTHETIC_BOARD.value):
        eeg_rows = [1, 2, 3, 4]
        other_rows: list[int] = []
        sfreq = 256
    else:
        eeg_rows = safe_get_channels("get_eeg_channels", board_id, default)
        other_rows = safe_get_channels("get_other_channels", board_id, default) if include_other else []
        sfreq = safe_sampling_rate(board_id, default)
    rows = [row for row in eeg_rows + other_rows if 0 <= row < eeg_data.shape[0]]
    return rows, resolve_eeg_names(len(rows)), sfreq


def export_eeg_edf(
    eeg_data: np.ndarray,
    board_id: int,
    started_at_iso: str,
    out_file: Path,
    include_other: bool,
) -> dict[str, Any]:
    rows, names, sfreq = eeg_rows_for_export(eeg_data, board_id, include_other)
    if not rows:
        raise RuntimeError("BrainFlow reported no EEG channels to export.")
    if not sfreq:
        raise RuntimeError("Could not determine EEG sampling rate.")

    eeg_uv = eeg_data[rows, :]
    raw = mne.io.RawArray(
        eeg_uv * 1e-6,
        mne.create_info(names, sfreq=sfreq, ch_types=["eeg"] * len(names)),
        verbose=False,
    )
    raw.set_meas_date(ensure_utc_datetime(started_at_iso))
    raw.export(out_file, fmt="edf", overwrite=True, verbose=False)
    return {"edf_file": str(out_file), "exported_rows": rows, "edf_channel_names": names, "sfreq_hz": sfreq}


def record_session(
    config: RecorderConfig,
    store: LabStore,
    stop_event: Event | None = None,
    on_live: LiveCallback | None = None,
) -> dict[str, Any]:
    stop_event = stop_event or Event()
    safety_cap_s = recording_safety_cap_s(config)
    duration_metadata_s = round(safety_cap_s, 3) if safety_cap_s is not None else None
    session_dir = config.output_dir / config.session_id
    board_id = board_id_for("synthetic" if config.synthetic else config.board)
    preset = preset_for(config.board, config.preset)
    metadata_channel_map = synthetic_headband_channel_map() if config.board == "synthetic-headband" else channel_map(board_id)
    started = utc_now()
    store.create_session(
        session_id=config.session_id,
        label=config.label,
        board="synthetic" if config.synthetic else config.board,
        board_id=board_id,
        preset=preset,
        output_dir=session_dir,
        requested_duration_s=duration_metadata_s,
        started_at=started.isoformat(),
        status="recording",
    )
    store.write_latest_session(session_dir)
    store.upsert_job(
        job_id=f"{config.session_id}:record",
        session_id=config.session_id,
        kind="recording",
        lane="acquisition",
        title="Recording",
        status="running",
        progress=0,
        message="Preparing BrainFlow session",
        result=recording_job_result(session_dir, phase="preparing", stream_started=False),
    )

    metadata: dict[str, Any] = {
        "schema_version": 1,
        "session_id": config.session_id,
        "started_at_iso": started.isoformat(),
        "requested_duration_s": duration_metadata_s,
        "run_until_stopped": config.run_until_stopped,
        "safety_cap_s": duration_metadata_s,
        "board": "synthetic" if config.synthetic else config.board,
        "board_id": board_id,
        "preset": preset,
        "serial_number": config.serial_number,
        "mac_address": config.mac_address,
        "timeout_s": config.timeout_s,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "channel_map": metadata_channel_map,
        "files": {},
        "errors": [],
    }
    _write_metadata(session_dir, metadata)
    store.add_artifact(config.session_id, Artifact("metadata", str(session_dir / "metadata.json")))

    if config.synthetic:
        return _record_synthetic(config, store, session_dir, metadata, stop_event, on_live)

    if config.board != "synthetic-headband":
        BoardShim.enable_dev_board_logger()
    params = build_params(config)
    metadata["other_info"] = params.other_info
    board = _create_recording_board(config.board, board_id, params)
    eeg_data = np.empty((0, 0))
    imu_data = np.empty((0, 0))
    ancillary_data = np.empty((0, 0))
    checkpoint_segment_paths: list[Path] = []
    auxiliary_segment_paths: list[Path] = []
    ancillary_segment_paths: list[Path] = []
    start_monotonic = time.monotonic()
    stream_started = False
    final_status = "finished"
    error: str | None = None
    checkpoint_index = 0
    auxiliary_index = 0
    ancillary_index = 0
    durable_default_samples = 0
    last_default_sample_elapsed: float | None = None
    last_default_timestamp: float | None = None
    recovery_count = 0
    parent_recovery_requested = False

    try:
        board.prepare_session()
        board.start_stream(num_samples=stream_buffer_samples(board_id))
        stream_started = True
        store.upsert_job(
            job_id=f"{config.session_id}:record",
            session_id=config.session_id,
            kind="recording",
            lane="acquisition",
            title="Recording",
            status="running",
            progress=0.05,
            message="Stream started",
            result=recording_job_result(session_dir, phase="stream_started", stream_started=True, connected=True),
        )
        last_live = 0.0
        last_drain = 0.0
        initial_drain_attempted = False
        pending_recovery: dict[str, Any] | None = None
        drain_interval_s = _durable_drain_interval(config.checkpoint_interval_s)
        while not stop_event.is_set() and not _safety_cap_reached(start_monotonic, safety_cap_s):
            elapsed = time.monotonic() - start_monotonic
            if elapsed - last_live >= LIVE_UPDATE_INTERVAL_S:
                last_live = elapsed
                _publish_live_snapshot(
                    board,
                    board_id,
                    session_id=config.session_id,
                    duration_s=safety_cap_s,
                    elapsed=elapsed,
                    store=store,
                    on_live=on_live,
                    metadata=metadata,
                    durable_sample_count=durable_default_samples,
                )
            # Retry promptly until the first default EEG segment is durable;
            # an empty startup drain can precede healthy live callbacks.
            effective_drain_interval_s = min(drain_interval_s, 1.0) if durable_default_samples == 0 else drain_interval_s
            if _checkpoint_due(elapsed, last_drain, effective_drain_interval_s) or (not initial_drain_attempted and elapsed >= 2.0):
                drained = _drain_and_write_segments(
                    board=board,
                    board_id=board_id,
                    session_dir=session_dir,
                    session_id=config.session_id,
                    duration_s=int(round(safety_cap_s or 0)),
                    elapsed=elapsed,
                    store=store,
                    metadata=metadata,
                    default_index=checkpoint_index,
                    auxiliary_index=auxiliary_index,
                    ancillary_index=ancillary_index,
                )
                checkpoint_index = drained["default_index"]
                auxiliary_index = drained["auxiliary_index"]
                ancillary_index = drained["ancillary_index"]
                default_sample_count = int(drained["default_sample_count"])
                durable_default_samples += default_sample_count
                checkpoint_segment_paths.extend(drained["default_paths"])
                auxiliary_segment_paths.extend(drained["auxiliary_paths"])
                ancillary_segment_paths.extend(drained["ancillary_paths"])
                default_last_timestamp = _as_positive_float(drained.get("default_last_timestamp"))
                timestamp_advanced = (
                    default_last_timestamp is not None
                    and (last_default_timestamp is None or default_last_timestamp > last_default_timestamp + 0.5)
                )
                if default_sample_count > 0 and (timestamp_advanced or default_last_timestamp is None):
                    last_default_sample_elapsed = elapsed
                if timestamp_advanced:
                    last_default_timestamp = default_last_timestamp
                store.upsert_job(
                    job_id=f"{config.session_id}:record",
                    session_id=config.session_id,
                    kind="recording",
                    lane="acquisition",
                    title="Recording",
                    status="running",
                    progress=_recording_progress(elapsed, safety_cap_s),
                    message=f"Recording {int(elapsed)}s, {durable_default_samples} durable EEG samples",
                    result=recording_job_result(
                        session_dir,
                        phase="recording",
                        stream_started=True,
                        connected=True,
                        latest_sample_count=durable_default_samples,
                        last_sample_elapsed_s=last_default_sample_elapsed,
                    ),
                )
                if pending_recovery is not None:
                    recovery_record = cast(dict[str, Any], pending_recovery["record"])
                    if durable_default_samples > int(pending_recovery["sample_count"]):
                        recovery_record["status"] = "verified"
                        recovery_record["verified_at"] = utc_now_iso()
                        recovery_record["verified_elapsed_s"] = round(elapsed, 3)
                        recovery_record["verified_sample_count"] = durable_default_samples
                        pending_recovery = None
                    else:
                        recovery_elapsed_s = elapsed - float(pending_recovery["started_elapsed_s"])
                        if recovery_elapsed_s < STREAM_RECOVERY_VERIFY_TIMEOUT_S:
                            initial_drain_attempted = True
                            last_drain = elapsed
                            continue
                        recovery_error = (
                            "BrainFlow stream restart did not resume durable EEG samples within "
                            f"{STREAM_RECOVERY_VERIFY_TIMEOUT_S:.0f}s."
                        )
                        recovery_record["status"] = "unverified"
                        recovery_record["unverified_at"] = utc_now_iso()
                        recovery_record["unverified_elapsed_s"] = round(elapsed, 3)
                        metadata["errors"].append(
                            {"at": utc_now_iso(), "stage": "stream_recovery_unverified", "error": recovery_error}
                        )
                        store.upsert_job(
                            job_id=f"{config.session_id}:record",
                            session_id=config.session_id,
                            kind="recording",
                            lane="acquisition",
                            title="Recording",
                            status="running",
                            progress=_recording_progress(elapsed, safety_cap_s),
                            message="BrainFlow stream restart did not resume EEG samples; retrying recovery",
                            error=recovery_error,
                        )
                        pending_recovery = None
                stall_error = _stream_stall_error(
                    elapsed=elapsed,
                    durable_default_samples=durable_default_samples,
                    last_default_sample_elapsed=last_default_sample_elapsed,
                )
                if stall_error:
                    metadata["errors"].append({"at": utc_now_iso(), "stage": "stream_stall", "error": stall_error})
                    if _uses_parent_process_recovery(config):
                        parent_recovery_requested = True
                        final_status = "failed"
                        error = stall_error
                        stopped_at = utc_now_iso()
                        metadata["actual_duration_s"] = round(time.monotonic() - start_monotonic, 3)
                        metadata["stopped_at_iso"] = stopped_at
                        metadata["stopped_early"] = False
                        metadata["errors"].append({"at": stopped_at, "stage": PARENT_RECOVERY_STAGE, "error": stall_error})
                        _write_metadata(session_dir, metadata)
                        store.update_session(
                            config.session_id,
                            status="failed",
                            actual_duration_s=metadata["actual_duration_s"],
                            stopped_at=stopped_at,
                            stopped_early=0,
                            error=stall_error,
                        )
                        store.upsert_job(
                            job_id=f"{config.session_id}:record",
                            session_id=config.session_id,
                            kind="recording",
                            lane="acquisition",
                            title="Recording",
                            status="failed",
                            progress=_recording_progress(elapsed, safety_cap_s),
                            message="EEG stream stalled; requesting fresh recorder process",
                            error=stall_error,
                            result=recording_job_result(
                                session_dir,
                                phase="failed",
                                stream_started=True,
                                connected=True,
                                latest_sample_count=durable_default_samples,
                                last_sample_elapsed_s=last_default_sample_elapsed,
                            ),
                        )
                        raise SystemExit(PARENT_RECOVERY_EXIT_CODE)
                    store.upsert_job(
                        job_id=f"{config.session_id}:record",
                        session_id=config.session_id,
                        kind="recording",
                        lane="acquisition",
                        title="Recording",
                        status="running",
                        progress=_recording_progress(elapsed, safety_cap_s),
                        message="EEG stream stalled; restarting BrainFlow stream",
                        error=stall_error,
                        result=recording_job_result(
                            session_dir,
                            phase="stream_recovery",
                            stream_started=True,
                            connected=True,
                            latest_sample_count=durable_default_samples,
                            last_sample_elapsed_s=last_default_sample_elapsed,
                        ),
                    )
                    try:
                        board = _restart_board_stream(
                            board=board,
                            board_kind=config.board,
                            board_id=board_id,
                            params=params,
                            metadata=metadata,
                        )
                        recovery_count += 1
                        recovery_record = {
                            "at": utc_now_iso(),
                            "elapsed_s": round(elapsed, 3),
                            "reason": stall_error,
                            "status": "pending_verification",
                        }
                        metadata.setdefault("stream_recoveries", []).append(recovery_record)
                        pending_recovery = {
                            "started_elapsed_s": elapsed,
                            "sample_count": durable_default_samples,
                            "record": recovery_record,
                        }
                        initial_drain_attempted = True
                        last_drain = elapsed
                        store.upsert_job(
                            job_id=f"{config.session_id}:record",
                            session_id=config.session_id,
                            kind="recording",
                            lane="acquisition",
                            title="Recording",
                            status="running",
                            progress=_recording_progress(elapsed, safety_cap_s),
                            message=f"BrainFlow stream restarted after EEG stall ({recovery_count}); waiting for EEG samples",
                        )
                        continue
                    except Exception as exc:
                        metadata["errors"].append({"at": utc_now_iso(), "stage": "stream_recovery", "error": str(exc)})
                        store.upsert_job(
                            job_id=f"{config.session_id}:record",
                            session_id=config.session_id,
                            kind="recording",
                            lane="acquisition",
                            title="Recording",
                            status="running",
                            progress=_recording_progress(elapsed, safety_cap_s),
                            message="EEG stream recovery failed; retrying without ending capture",
                            error=str(exc),
                        )
                        time.sleep(STREAM_RECOVERY_RETRY_SLEEP_S)
                        continue
                initial_drain_attempted = True
                last_drain = elapsed
            time.sleep(0.2)
        metadata["stopped_early"] = stop_event.is_set()
        metadata["actual_duration_s"] = round(time.monotonic() - start_monotonic, 3)
    except Exception as exc:
        final_status = "failed"
        error = str(exc)
        metadata["errors"].append({"at": utc_now_iso(), "stage": "recording", "error": error})
        metadata["actual_duration_s"] = round(time.monotonic() - start_monotonic, 3)
    finally:
        if not parent_recovery_requested and board.is_prepared():
            if stream_started:
                try:
                    board.stop_stream()
                except Exception as exc:
                    metadata["errors"].append({"at": utc_now_iso(), "stage": "stop_stream", "error": str(exc)})
            drained = _drain_and_write_segments(
                board=board,
                board_id=board_id,
                session_dir=session_dir,
                session_id=config.session_id,
                duration_s=int(round(safety_cap_s or 0)),
                elapsed=max(0.0, time.monotonic() - start_monotonic),
                store=store,
                metadata=metadata,
                default_index=checkpoint_index,
                auxiliary_index=auxiliary_index,
                ancillary_index=ancillary_index,
            )
            durable_default_samples += int(drained["default_sample_count"])
            checkpoint_segment_paths.extend(drained["default_paths"])
            auxiliary_segment_paths.extend(drained["auxiliary_paths"])
            ancillary_segment_paths.extend(drained["ancillary_paths"])
            try:
                board.release_session()
            except Exception as exc:
                metadata["errors"].append({"at": utc_now_iso(), "stage": "release_session", "error": str(exc)})

    try:
        store.update_session(config.session_id, status=SESSION_STATE_ASSEMBLING)
    except Exception as exc:
        metadata["errors"].append({"at": utc_now_iso(), "stage": "mark_assembling", "error": str(exc)})
    store.upsert_job(
        job_id=f"{config.session_id}:record",
        session_id=config.session_id,
        kind="recording",
        lane="acquisition",
        title="Recording",
        status="running",
        progress=0.99,
        message="Assembling durable recording artifacts",
        result=recording_job_result(
            session_dir,
            phase=SESSION_STATE_ASSEMBLING,
            stream_started=stream_started,
            connected=stream_started,
            latest_sample_count=durable_default_samples,
            last_sample_elapsed_s=last_default_sample_elapsed,
        ),
    )
    if on_live:
        on_live({"type": "recording_status", "session_id": config.session_id, "status": SESSION_STATE_ASSEMBLING})
    assembly_heartbeat(session_dir, metadata, "reconcile_catalog", force=True)
    try:
        store.reconcile_session_catalog(config.session_id)
    except Exception as exc:
        metadata["errors"].append({"at": utc_now_iso(), "stage": "pre_assembly_reconcile", "error": str(exc)})
    reconcile_segment_integrity(session_dir, metadata)
    indexed_paths = _complete_segment_paths(session_dir, metadata)
    checkpoint_segment_paths = indexed_paths["default"]
    auxiliary_segment_paths = indexed_paths["auxiliary"]
    ancillary_segment_paths = indexed_paths["ancillary"]

    files: dict[str, str] = {}
    segment_summaries: dict[str, dict[str, int]] = {}
    if checkpoint_segment_paths:
        summary = assemble_brainflow_csv(
            checkpoint_segment_paths,
            session_dir / "brainflow_eeg.csv.gz",
            metadata,
            "default_segments",
            board_id=board_id,
            stream_name="default",
            heartbeat=lambda stage, fields: assembly_heartbeat(session_dir, metadata, stage, **fields),
        )
        if summary["sample_count"] > 0:
            segment_summaries["default"] = summary
            files["brainflow_eeg_csv"] = "brainflow_eeg.csv.gz"
            _add_artifact_once(store, config.session_id, Artifact("brainflow_eeg_csv", str(session_dir / "brainflow_eeg.csv.gz"), summary))
            eeg_data = read_brainflow_csv(session_dir / "brainflow_eeg.csv.gz", metadata, "default_final")
        metadata["durable_source"] = "default_segments"
    if auxiliary_segment_paths:
        summary = assemble_brainflow_csv(
            auxiliary_segment_paths,
            session_dir / "brainflow_imu.csv.gz",
            metadata,
            "auxiliary_segments",
            board_id=board_id,
            stream_name="auxiliary",
            heartbeat=lambda stage, fields: assembly_heartbeat(session_dir, metadata, stage, **fields),
        )
        if summary["sample_count"] > 0:
            segment_summaries["auxiliary"] = summary
            files["brainflow_imu_csv"] = "brainflow_imu.csv.gz"
            _add_artifact_once(store, config.session_id, Artifact("brainflow_imu_csv", str(session_dir / "brainflow_imu.csv.gz"), summary))
            imu_data = read_brainflow_csv(session_dir / "brainflow_imu.csv.gz", metadata, "auxiliary_final")
    if ancillary_segment_paths:
        summary = assemble_brainflow_csv(
            ancillary_segment_paths,
            session_dir / "brainflow_ancillary.csv.gz",
            metadata,
            "ancillary_segments",
            board_id=board_id,
            stream_name="ancillary",
            heartbeat=lambda stage, fields: assembly_heartbeat(session_dir, metadata, stage, **fields),
        )
        if summary["sample_count"] > 0:
            segment_summaries["ancillary"] = summary
            files["brainflow_ancillary_csv"] = "brainflow_ancillary.csv.gz"
            _add_artifact_once(store, config.session_id, Artifact("brainflow_ancillary_csv", str(session_dir / "brainflow_ancillary.csv.gz"), summary))
            ancillary_data = read_brainflow_csv(session_dir / "brainflow_ancillary.csv.gz", metadata, "ancillary_final")
    metadata["data_summary"] = {
        "default": segment_summaries.get("default") or _data_summary(eeg_data),
        "auxiliary": segment_summaries.get("auxiliary") or _data_summary(imu_data),
        "ancillary": segment_summaries.get("ancillary") or _data_summary(ancillary_data),
        "checkpoint_segments": len(checkpoint_segment_paths),
        "auxiliary_segments": len(auxiliary_segment_paths),
        "ancillary_segments": len(ancillary_segment_paths),
    }
    segment_index = session_dir / SEGMENT_DIR / SEGMENT_INDEX_FILE
    if segment_index.exists():
        metadata["segment_index"] = str(segment_index.relative_to(session_dir))
    if "default" in segment_summaries:
        metadata["capture_summary"] = eeg_capture_summary_from_counts(segment_summaries["default"]["sample_count"], board_id, metadata)
    else:
        metadata["capture_summary"] = eeg_capture_summary(eeg_data, board_id, metadata)
    assembly_heartbeat(session_dir, metadata, "derived_artifacts", force=True)
    files = _write_recording_artifacts(
        config,
        store,
        session_dir,
        metadata,
        board_id,
        eeg_data,
        imu_data,
        ancillary_data,
        files=files,
        write_csv=not bool(checkpoint_segment_paths or auxiliary_segment_paths or ancillary_segment_paths),
    )
    if final_status != "failed" and "brainflow_eeg_csv" not in files:
        final_status = "failed"
        error = "No EEG samples were captured from the Muse stream."
        metadata["errors"].append({"at": utc_now_iso(), "stage": "finalize", "error": error})
    coverage_error = eeg_coverage_error(metadata["capture_summary"])
    if final_status != "failed" and coverage_error:
        final_status = "failed"
        error = coverage_error
        metadata["errors"].append({"at": utc_now_iso(), "stage": "finalize", "error": error})
    integrity_error = eeg_stream_integrity_error(metadata)
    if final_status != "failed" and integrity_error:
        final_status = "failed"
        error = integrity_error
        metadata["errors"].append({"at": utc_now_iso(), "stage": "finalize", "error": error})
    segment_error = segment_integrity_error(metadata)
    if final_status != "failed" and segment_error:
        final_status = "failed"
        error = segment_error
        metadata["errors"].append({"at": utc_now_iso(), "stage": "finalize", "error": error})
    stopped_at = utc_now_iso()
    metadata["stopped_at_iso"] = stopped_at
    metadata["files"] = files
    complete_assembly_heartbeat(session_dir, metadata, status=final_status)
    _write_metadata(session_dir, metadata)
    store.update_session(
        config.session_id,
        status=final_status,
        actual_duration_s=metadata.get("actual_duration_s"),
        stopped_at=stopped_at,
        stopped_early=1 if metadata.get("stopped_early") else 0,
        error=error,
    )
    store.upsert_job(
        job_id=f"{config.session_id}:record",
        session_id=config.session_id,
        kind="recording",
        lane="acquisition",
        title="Recording",
        status="done" if final_status != "failed" else "failed",
        progress=1.0,
        message="Recording saved" if final_status != "failed" else "Recording saved partial data after failure",
        result=recording_job_result(
            session_dir,
            phase=final_status,
            files=files,
            data_summary=metadata.get("data_summary") if isinstance(metadata.get("data_summary"), dict) else None,
            capture_summary=metadata.get("capture_summary") if isinstance(metadata.get("capture_summary"), dict) else None,
            segment_integrity=metadata.get("segment_integrity") if isinstance(metadata.get("segment_integrity"), dict) else None,
            stream_started=stream_started,
            connected=stream_started,
            latest_sample_count=durable_default_samples,
            last_sample_elapsed_s=last_default_sample_elapsed,
        ),
        error=error,
    )
    if on_live:
        on_live({"type": "recording_status", "session_id": config.session_id, "status": final_status, "error": error})
    return {"session_id": config.session_id, "session_dir": str(session_dir), "files": files, "status": final_status, "error": error}


def _record_synthetic(
    config: RecorderConfig,
    store: LabStore,
    session_dir: Path,
    metadata: dict[str, Any],
    stop_event: Event,
    on_live: LiveCallback | None,
) -> dict[str, Any]:
    sfreq = 256
    board_id = int(BoardIds.SYNTHETIC_BOARD.value)
    safety_cap_s = recording_safety_cap_s(config)
    start_monotonic = time.monotonic()
    recent_eeg = np.empty((4, 0), dtype=np.float64)
    total_sample_count = 0
    durable_sample_count = 0
    segment_index = 0
    checkpoint_index = 0
    last_checkpoint = 0.0
    checkpoint_window_samples = _checkpoint_window_samples(
        sfreq,
        config.checkpoint_interval_s,
        config.checkpoint_window_s,
    )
    while not stop_event.is_set() and not _safety_cap_reached(start_monotonic, safety_cap_s):
        elapsed = time.monotonic() - start_monotonic
        t = np.arange(sfreq) / sfreq + elapsed
        chunk = np.vstack(
            [
                35 * np.sin(2 * np.pi * 10 * t) + 4 * np.random.randn(t.size),
                25 * np.sin(2 * np.pi * 8 * t + 0.4) + 5 * np.random.randn(t.size),
                22 * np.sin(2 * np.pi * 6 * t + 0.2) + 6 * np.random.randn(t.size),
                18 * np.sin(2 * np.pi * 12 * t + 0.8) + 5 * np.random.randn(t.size),
            ]
        )
        chunk_start_sample = total_sample_count
        total_sample_count += int(chunk.shape[1])
        recent_eeg = np.concatenate([recent_eeg, chunk], axis=1)[:, -checkpoint_window_samples:]
        checkpoint_elapsed = elapsed + (chunk.shape[1] / sfreq)
        if safety_cap_s is not None:
            checkpoint_elapsed = min(float(safety_cap_s), checkpoint_elapsed)
        segment_index += 1
        segment_data = _brainflow_like_synthetic(chunk, sfreq, start_sample=chunk_start_sample)
        segment_path = _write_durable_segment(
            segment_data,
            session_dir=session_dir,
            stream_name="default",
            segment_index=segment_index,
            duration_s=int(round(safety_cap_s or 0)),
            elapsed=checkpoint_elapsed,
            board_id=board_id,
            preset=BrainFlowPresets.DEFAULT_PRESET,
            session_id=config.session_id,
            metadata=metadata,
            source="synthetic_stream",
        )
        if segment_path is not None:
            durable_sample_count += int(segment_data.shape[1])
        if _checkpoint_due(checkpoint_elapsed, last_checkpoint, config.checkpoint_interval_s):
            checkpoint_index += 1
            checkpoint_start_sample = max(0, total_sample_count - int(recent_eeg.shape[1]))
            checkpoint_data = _brainflow_like_synthetic(recent_eeg, sfreq, start_sample=checkpoint_start_sample)
            _write_checkpoint_segment(
                checkpoint_data,
                session_dir=session_dir,
                session_id=config.session_id,
                store=store,
                segment_index=checkpoint_index,
                elapsed=checkpoint_elapsed,
                duration_s=int(round(safety_cap_s or 0)),
                sfreq=sfreq,
                board_id=board_id,
                source="synthetic",
            )
            last_checkpoint = checkpoint_elapsed
        if on_live:
            on_live(
                _live_event(
                    config.session_id,
                    elapsed,
                    safety_cap_s,
                    durable_sample_count,
                    MUSE_CHANNELS,
                    chunk,
                    sfreq,
                )
            )
        store.upsert_job(
            job_id=f"{config.session_id}:record",
            session_id=config.session_id,
            kind="recording",
            lane="acquisition",
            title="Recording",
            status="running",
            progress=_recording_progress(elapsed, safety_cap_s),
            message="Synthetic stream running",
            result=recording_job_result(
                session_dir,
                phase="recording",
                stream_started=True,
                connected=True,
                latest_sample_count=durable_sample_count,
                last_sample_elapsed_s=elapsed,
            ),
        )
        time.sleep(1)

    metadata["actual_duration_s"] = round(time.monotonic() - start_monotonic, 3)
    metadata["stopped_early"] = stop_event.is_set()
    reconcile_segment_integrity(session_dir, metadata)
    durable_paths = _complete_segment_paths(session_dir, metadata)["default"]
    eeg_data = np.empty((0, 0))
    files: dict[str, str] = {}
    default_summary = {"row_count": 0, "sample_count": 0}
    if durable_paths:
        default_summary = assemble_brainflow_csv(
            durable_paths,
            session_dir / "brainflow_eeg.csv.gz",
            metadata,
            "synthetic_default_segments",
            board_id=board_id,
            stream_name="default",
        )
        if default_summary["sample_count"] > 0:
            files["brainflow_eeg_csv"] = "brainflow_eeg.csv.gz"
            _add_artifact_once(
                store,
                config.session_id,
                Artifact("brainflow_eeg_csv", str(session_dir / "brainflow_eeg.csv.gz"), default_summary),
            )
            eeg_data = read_brainflow_csv(session_dir / "brainflow_eeg.csv.gz", metadata, "synthetic_default_final")
            metadata["durable_source"] = "default_segments"
    metadata["data_summary"] = {
        "default": default_summary if default_summary["sample_count"] > 0 else _data_summary(eeg_data),
        "auxiliary": _data_summary(np.empty((0, 0))),
        "ancillary": _data_summary(np.empty((0, 0))),
        "checkpoint_segments": len(durable_paths),
        "auxiliary_segments": 0,
        "ancillary_segments": 0,
    }
    segment_index_file = session_dir / SEGMENT_DIR / SEGMENT_INDEX_FILE
    if segment_index_file.is_file():
        metadata["segment_index"] = str(segment_index_file.relative_to(session_dir))
    metadata["capture_summary"] = (
        eeg_capture_summary_from_counts(default_summary["sample_count"], board_id, metadata)
        if default_summary["sample_count"] > 0
        else eeg_capture_summary(eeg_data, board_id, metadata)
    )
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
    final_status = "finished"
    error: str | None = None
    if "brainflow_eeg_csv" not in files:
        final_status = "failed"
        error = "No EEG samples were captured from the synthetic stream."
        metadata["errors"].append({"at": utc_now_iso(), "stage": "finalize", "error": error})
    segment_error = segment_integrity_error(metadata)
    if final_status != "failed" and segment_error:
        final_status = "failed"
        error = segment_error
        metadata["errors"].append({"at": utc_now_iso(), "stage": "finalize", "error": error})
    stopped_at = utc_now_iso()
    metadata["stopped_at_iso"] = stopped_at
    metadata["files"] = files
    _write_metadata(session_dir, metadata)
    store.update_session(
        config.session_id,
        status=final_status,
        actual_duration_s=metadata["actual_duration_s"],
        stopped_at=stopped_at,
        stopped_early=1 if metadata["stopped_early"] else 0,
        error=error,
    )
    store.upsert_job(
        job_id=f"{config.session_id}:record",
        session_id=config.session_id,
        kind="recording",
        lane="acquisition",
        title="Recording",
        status="done" if final_status != "failed" else "failed",
        progress=1.0,
        message="Synthetic recording saved" if final_status != "failed" else "Synthetic recording saved partial data after failure",
        result=recording_job_result(
            session_dir,
            phase=final_status,
            files=files,
            data_summary=metadata.get("data_summary") if isinstance(metadata.get("data_summary"), dict) else None,
            capture_summary=metadata.get("capture_summary") if isinstance(metadata.get("capture_summary"), dict) else None,
            stream_started=True,
            connected=True,
            latest_sample_count=default_summary["sample_count"],
            last_sample_elapsed_s=metadata["actual_duration_s"],
        ),
        error=error,
    )
    return {"session_id": config.session_id, "session_dir": str(session_dir), "files": files, "status": final_status, "error": error}


def _brainflow_like_synthetic(eeg_uv: np.ndarray, sfreq: int, *, start_sample: int = 0) -> np.ndarray:
    if eeg_uv.size == 0:
        return eeg_uv
    rows = max(11, eeg_uv.shape[0] + 2)
    data = np.zeros((rows, eeg_uv.shape[1]))
    data[1 : 1 + eeg_uv.shape[0], :] = eeg_uv
    data[9, :] = (np.arange(eeg_uv.shape[1]) + start_sample) / sfreq
    return data


def _checkpoint_due(elapsed: float, last_checkpoint: float, interval_s: float) -> bool:
    return interval_s > 0 and elapsed - last_checkpoint >= interval_s


def checkpoint_segment_path(session_dir: Path, segment_index: int) -> Path:
    return session_dir / CHECKPOINT_DIR / f"brainflow_eeg_checkpoint_{segment_index:06d}.csv"


def _checkpoint_window_samples(sfreq: int, checkpoint_interval_s: float, checkpoint_window_s: float | None) -> int:
    window_s = (
        checkpoint_window_s
        if checkpoint_window_s is not None
        else checkpoint_interval_s + DEFAULT_CHECKPOINT_OVERLAP_S
    )
    window_s = max(1.0, window_s)
    return int(sfreq * window_s)


def _write_checkpoint_segment(
    data: np.ndarray,
    *,
    session_dir: Path,
    session_id: str,
    store: LabStore,
    segment_index: int,
    elapsed: float,
    duration_s: int,
    sfreq: int,
    board_id: int,
    source: str,
) -> Path | None:
    if data.size == 0 or data.shape[1] == 0:
        return None
    checkpoint = checkpoint_segment_path(session_dir, segment_index)
    if not write_brainflow_csv(data, checkpoint):
        return None
    sample_count = int(data.shape[1])
    window_s = sample_count / sfreq if sfreq else 0
    artifact_metadata = {
        "board_id": board_id,
        "created_at": utc_now_iso(),
        "duration_s": duration_s,
        "elapsed_end_s": round(elapsed, 3),
        "elapsed_start_s": round(max(0.0, elapsed - window_s), 3),
        "format": "brainflow_csv",
        "preset": "default",
        "relative_path": str(checkpoint.relative_to(session_dir)),
        "row_count": int(data.shape[0]),
        "sample_count": sample_count,
        "sample_rate_hz": sfreq,
        "segment_index": segment_index,
        "source": source,
        "window_s": round(window_s, 3),
    }
    store.add_artifact(session_id, Artifact(CHECKPOINT_ARTIFACT_KIND, str(checkpoint), artifact_metadata))
    return checkpoint


def _durable_drain_interval(checkpoint_interval_s: float) -> float:
    if checkpoint_interval_s <= 0:
        return MAX_DURABLE_DRAIN_INTERVAL_S
    return max(1.0, min(float(checkpoint_interval_s), MAX_DURABLE_DRAIN_INTERVAL_S))


def _stream_stall_error(
    *,
    elapsed: float,
    durable_default_samples: int,
    last_default_sample_elapsed: float | None,
    timeout_s: float = STREAM_STALL_TIMEOUT_S,
) -> str | None:
    if elapsed < timeout_s:
        return None
    if durable_default_samples <= 0:
        return f"EEG stream produced no durable samples within {timeout_s:.0f}s of stream start."
    if last_default_sample_elapsed is None:
        return None
    stalled_for_s = elapsed - last_default_sample_elapsed
    if stalled_for_s < timeout_s:
        return None
    return (
        f"EEG stream stalled for {stalled_for_s:.1f}s after capturing {durable_default_samples} samples; "
        "capture recovery is required."
    )


def _restart_board_stream(
    *,
    board: Any,
    board_kind: str,
    board_id: int,
    params: BrainFlowInputParams,
    metadata: dict[str, Any],
) -> Any:
    _stop_and_release_board(board, metadata, stage_prefix="stream_recovery_old_board")
    restarted = _create_recording_board(board_kind, board_id, params)
    try:
        restarted.prepare_session()
        restarted.start_stream(num_samples=stream_buffer_samples(board_id))
    except Exception:
        _stop_and_release_board(restarted, metadata, stage_prefix="stream_recovery_failed_board")
        raise
    return restarted


def _uses_parent_process_recovery(config: RecorderConfig) -> bool:
    return not config.synthetic and config.board != "synthetic-headband"


def _create_recording_board(board_kind: str, board_id: int, params: BrainFlowInputParams) -> Any:
    if board_kind == "synthetic-headband":
        return SyntheticHeadbandBoard()
    return BoardShim(board_id, params)


def _stop_and_release_board(board: Any, metadata: dict[str, Any], *, stage_prefix: str) -> None:
    try:
        prepared = board.is_prepared()
    except Exception as exc:
        metadata["errors"].append({"at": utc_now_iso(), "stage": f"{stage_prefix}:is_prepared", "error": str(exc)})
        prepared = True
    if not prepared:
        return
    try:
        board.stop_stream()
    except Exception as exc:
        metadata["errors"].append({"at": utc_now_iso(), "stage": f"{stage_prefix}:stop_stream", "error": str(exc)})
    try:
        board.release_session()
    except Exception as exc:
        metadata["errors"].append({"at": utc_now_iso(), "stage": f"{stage_prefix}:release_session", "error": str(exc)})


def _drain_and_write_segments(
    *,
    board: BoardDataDrainer,
    board_id: int,
    session_dir: Path,
    session_id: str,
    duration_s: int,
    elapsed: float,
    store: LabStore,
    metadata: dict[str, Any],
    default_index: int,
    auxiliary_index: int,
    ancillary_index: int,
) -> dict[str, Any]:
    del store
    drained: dict[str, Any] = {
        "default_index": default_index,
        "auxiliary_index": auxiliary_index,
        "ancillary_index": ancillary_index,
        "default_paths": [],
        "auxiliary_paths": [],
        "ancillary_paths": [],
        "default_sample_count": 0,
        "auxiliary_sample_count": 0,
        "ancillary_sample_count": 0,
        "default_last_timestamp": None,
    }
    specs = [
        ("default", BrainFlowPresets.DEFAULT_PRESET, default_index, "default_paths", "default_index", "default_sample_count"),
        ("auxiliary", BrainFlowPresets.AUXILIARY_PRESET, auxiliary_index, "auxiliary_paths", "auxiliary_index", "auxiliary_sample_count"),
        ("ancillary", BrainFlowPresets.ANCILLARY_PRESET, ancillary_index, "ancillary_paths", "ancillary_index", "ancillary_sample_count"),
    ]
    for stream_name, preset, current_index, path_key, index_key, sample_key in specs:
        try:
            data = _safe_board_data(board, preset, metadata, f"{stream_name}_durable_drain")
            if data.size == 0 or data.shape[1] == 0:
                continue
            next_index = int(current_index) + 1
            path = _write_durable_segment(
                data,
                session_dir=session_dir,
                stream_name=stream_name,
                segment_index=next_index,
                duration_s=duration_s,
                elapsed=elapsed,
                board_id=board_id,
                preset=preset,
                session_id=session_id,
                metadata=metadata,
            )
            if path is None:
                continue
            drained[index_key] = next_index
            drained[path_key].append(path)
            drained[sample_key] = int(drained[sample_key]) + int(data.shape[1])
            if stream_name == "default":
                timestamp_row = _timestamp_row_for_preset(board_id, preset, data.shape[0], metadata)
                drained["default_last_timestamp"] = _timestamp_span(data, timestamp_row)[1]
        except Exception as exc:
            metadata["errors"].append({"at": utc_now_iso(), "stage": f"durable_drain:{stream_name}", "error": str(exc)})
    return drained


def durable_segment_path(session_dir: Path, stream_name: str, segment_index: int) -> Path:
    return session_dir / SEGMENT_DIR / stream_name / f"brainflow_{stream_name}_segment_{segment_index:06d}.csv"


def _write_durable_segment(
    data: np.ndarray,
    *,
    session_dir: Path,
    stream_name: str,
    segment_index: int,
    duration_s: int,
    elapsed: float,
    board_id: int,
    preset: BrainFlowPresets,
    session_id: str,
    metadata: dict[str, Any],
    source: str = "get_board_data_drain",
) -> Path | None:
    if data.size == 0 or data.shape[1] == 0:
        return None
    segment = durable_segment_path(session_dir, stream_name, segment_index)
    try:
        _ensure_safe_segment_parent(session_dir, stream_name)
        _ensure_safe_segment_index(session_dir)
        wrote = write_brainflow_csv_atomic(data, segment)
    except Exception as exc:
        metadata["errors"].append({"at": utc_now_iso(), "stage": f"write_segment:{stream_name}", "error": str(exc)})
        return None
    if not wrote:
        return None
    sfreq = _sampling_rate_for_preset(board_id, preset, metadata)
    timestamp_row = _timestamp_row_for_preset(board_id, preset, data.shape[0], metadata)
    timestamp_span = _timestamp_span(data, timestamp_row)
    sample_count = int(data.shape[1])
    window_s = sample_count / sfreq if sfreq else None
    index_row = {
        "schema_version": SEGMENT_SCHEMA_VERSION,
        "session_id": session_id,
        "stream_kind": stream_name,
        "preset": int(preset.value),
        "preset_name": preset.name,
        "brainflow_preset": int(preset.value),
        "brainflow_preset_name": preset.name,
        "acquisition_preset": metadata.get("preset"),
        "board_id": board_id,
        "channel_map_version": CHANNEL_MAP_VERSION,
        "segment_index": segment_index,
        "relative_path": str(segment.relative_to(session_dir)),
        "complete": True,
        "created_at": utc_now_iso(),
        "elapsed_end_s": round(elapsed, 3),
        "elapsed_start_s": round(max(0.0, elapsed - (window_s or 0.0)), 3),
        "requested_duration_s": duration_s,
        "format": "brainflow_csv",
        "source": source,
        "row_count": int(data.shape[0]),
        "sample_count": sample_count,
        "sample_rate_hz": sfreq,
        "window_s": round(window_s, 3) if window_s is not None else None,
        "timestamp_row": timestamp_row,
        "timestamp_index": timestamp_row,
        "first_timestamp": timestamp_span[0],
        "last_timestamp": timestamp_span[1],
        "first_brainflow_timestamp": timestamp_span[0],
        "last_brainflow_timestamp": timestamp_span[1],
    }
    try:
        _append_segment_index(session_dir, index_row)
    except Exception as exc:
        metadata["errors"].append({"at": utc_now_iso(), "stage": f"segment_index:{stream_name}", "error": str(exc)})
    return segment


def _append_segment_index(session_dir: Path, row: dict[str, Any]) -> None:
    index_file = _ensure_safe_segment_index(session_dir)
    payload = (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    with SEGMENT_INDEX_WRITE_LOCK:
        descriptor = os.open(index_file, flags, 0o600)
        try:
            opened_stat = os.fstat(descriptor)
            if not stat.S_ISREG(opened_stat.st_mode):
                raise RuntimeError(f"Durable segment index must be a regular file: {index_file}")
            written = os.write(descriptor, payload)
            if written != len(payload):
                raise OSError(f"Short durable segment index write: {written} of {len(payload)} bytes")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        _fsync_directory(index_file.parent)


def _ensure_safe_segment_index(session_dir: Path) -> Path:
    if session_dir.is_symlink():
        raise RuntimeError("The session directory cannot be a symbolic link.")
    segment_root = session_dir / SEGMENT_DIR
    if segment_root.is_symlink():
        raise RuntimeError(f"Durable segment directory cannot be a symbolic link: {segment_root}")
    segment_root.mkdir(mode=0o700, exist_ok=True)
    if segment_root.is_symlink():
        raise RuntimeError(f"Durable segment directory became a symbolic link: {segment_root}")
    index_file = segment_root / SEGMENT_INDEX_FILE
    if index_file.is_symlink():
        raise RuntimeError(f"Durable segment index cannot be a symbolic link: {index_file}")
    if index_file.exists() and not index_file.is_file():
        raise RuntimeError(f"Durable segment index must be a regular file: {index_file}")
    return index_file


def _ensure_safe_segment_parent(session_dir: Path, stream_name: str) -> None:
    if stream_name not in {"default", "auxiliary", "ancillary"}:
        raise RuntimeError(f"Unsupported durable stream: {stream_name}")
    if session_dir.is_symlink():
        raise RuntimeError("The session directory cannot be a symbolic link.")
    current = session_dir
    for part in (SEGMENT_DIR, stream_name):
        current = current / part
        if current.is_symlink():
            raise RuntimeError(f"Durable segment directory cannot be a symbolic link: {current}")
        current.mkdir(mode=0o700, exist_ok=True)
        if current.is_symlink():
            raise RuntimeError(f"Durable segment directory became a symbolic link: {current}")


def reconcile_segment_integrity(session_dir: Path, metadata: dict[str, Any]) -> dict[str, Any]:
    """Compare durable segment files with their index and timestamp metadata."""

    segment_root = session_dir / SEGMENT_DIR
    index_file = segment_root / SEGMENT_INDEX_FILE
    indexed_rows: list[dict[str, Any]] = []
    indexed_paths: set[str] = set()
    invalid_index_rows = 0
    invalid_segment_rows: list[dict[str, Any]] = []
    duplicate_segment_paths: set[str] = set()
    if index_file.is_symlink():
        lines = []
        invalid_index_rows = 1
        invalid_segment_rows.append(
            {"relative_path": str(Path(SEGMENT_DIR) / SEGMENT_INDEX_FILE), "reason": "symlinked segment index is not allowed"}
        )
    else:
        try:
            lines = index_file.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
    expected_session_id = str(metadata.get("session_id") or session_dir.name)
    expected_board_id = _as_int(metadata.get("board_id"))
    session_root = session_dir.resolve()
    for line_number, line in enumerate(lines, start=1):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            invalid_index_rows += 1
            continue
        if not isinstance(row, dict) or row.get("complete") is not True:
            continue
        relative_path = row.get("relative_path")
        if expected_board_id is None:
            invalid_index_rows += 1
            invalid_segment_rows.append(
                {"relative_path": str(relative_path or ""), "reason": "capture metadata has no board identity"}
            )
            continue
        try:
            stream_name, _segment_index, path = validate_complete_segment_row(
                session_dir,
                row,
                expected_session_id=expected_session_id,
                expected_board_id=expected_board_id,
                line_number=line_number,
            )
        except RuntimeError as exc:
            invalid_index_rows += 1
            invalid_segment_rows.append({"relative_path": str(relative_path or ""), "reason": str(exc)})
            continue
        normalized_path = path.relative_to(session_dir.resolve()).as_posix()
        if normalized_path in indexed_paths:
            duplicate_segment_paths.add(normalized_path)
            continue
        indexed_paths.add(normalized_path)
        if not path.is_file():
            invalid_segment_rows.append({"relative_path": normalized_path, "reason": "indexed complete segment is missing"})
            continue
        try:
            if path.stat().st_size == 0:
                raise ValueError("indexed complete segment is zero-byte")
            data = DataFilter.read_file(str(path))
            if data.size == 0 or data.ndim != 2 or data.shape[0] == 0 or data.shape[1] == 0:
                raise ValueError("indexed complete segment is empty")
        except Exception as exc:
            invalid_segment_rows.append({"relative_path": normalized_path, "reason": str(exc)})
            continue
        indexed_rows.append({**row, "_normalized_path": normalized_path})

    filesystem_paths: set[str] = set()
    for stream_name in ("default", "auxiliary", "ancillary"):
        stream_dir = segment_root / stream_name
        if segment_root.is_symlink() or stream_dir.is_symlink() or not stream_dir.is_dir():
            continue
        for path in stream_dir.glob(f"brainflow_{stream_name}_segment_*.csv"):
            if path.is_file() and not path.is_symlink():
                try:
                    resolved = path.resolve()
                    if _is_relative_to(resolved, session_root):
                        filesystem_paths.add(resolved.relative_to(session_root).as_posix())
                except (OSError, RuntimeError, ValueError):
                    continue

    orphan_paths = sorted(filesystem_paths - indexed_paths)
    missing_paths = sorted(
        relative_path
        for relative_path in indexed_paths
        if not (session_dir / relative_path).is_file()
    )
    timestamp_gaps = 0
    timestamp_overlaps = 0
    non_monotonic = 0
    gap_seconds = 0.0
    rows_by_stream: dict[str, list[dict[str, Any]]] = {"default": [], "auxiliary": [], "ancillary": []}
    for row in indexed_rows:
        rows_by_stream[str(row["stream_kind"])].append(row)
    for stream_name, rows in rows_by_stream.items():
        rows.sort(
            key=lambda row: (
                _as_float_or_none(row.get("first_timestamp"))
                if _as_float_or_none(row.get("first_timestamp")) is not None
                else float("inf"),
                _as_int(row.get("segment_index")) if _as_int(row.get("segment_index")) is not None else 0,
            )
        )
        previous_last: float | None = None
        for row in rows:
            first = _as_float_or_none(row.get("first_timestamp"))
            last = _as_float_or_none(row.get("last_timestamp"))
            if first is None or last is None:
                continue
            if last < first:
                non_monotonic += 1
            if previous_last is not None:
                delta = first - previous_last
                sample_rate = _as_positive_float(row.get("sample_rate_hz")) or 1.0
                tolerance = max(1.5 / sample_rate, 0.01)
                if delta > tolerance:
                    timestamp_gaps += 1
                    gap_seconds += delta
                elif delta < -tolerance:
                    timestamp_overlaps += 1
            previous_last = max(previous_last or last, last)

    metrics: dict[str, Any] = {
        "status": "ok"
        if not (orphan_paths or missing_paths or invalid_index_rows or invalid_segment_rows or duplicate_segment_paths or timestamp_gaps or timestamp_overlaps or non_monotonic)
        else "failed",
        "indexed_segment_count": len(indexed_paths),
        "filesystem_segment_count": len(filesystem_paths),
        "orphan_segment_count": len(orphan_paths),
        "orphan_segment_paths": orphan_paths[:20],
        "missing_segment_count": len(missing_paths),
        "missing_segment_paths": missing_paths[:20],
        "invalid_index_row_count": invalid_index_rows,
        "invalid_segment_count": len(invalid_segment_rows),
        "invalid_segment_rows": invalid_segment_rows[:20],
        "duplicate_segment_count": len(duplicate_segment_paths),
        "duplicate_segment_paths": sorted(duplicate_segment_paths)[:20],
        "timestamp_gap_count": timestamp_gaps,
        "timestamp_gap_seconds": round(gap_seconds, 3),
        "timestamp_overlap_count": timestamp_overlaps,
        "non_monotonic_segment_count": non_monotonic,
    }
    metadata["segment_integrity"] = metrics
    if metrics["status"] != "ok":
        existing = metadata.get("errors")
        errors = existing if isinstance(existing, list) else []
        if not any(isinstance(item, dict) and item.get("stage") == "segment_integrity" for item in errors):
            errors.append(
                {
                    "at": utc_now_iso(),
                    "stage": "segment_integrity",
                    "error": "Durable segment files and index/timestamp evidence are inconsistent.",
                    "details": metrics,
                }
            )
        metadata["errors"] = errors
    return metrics


def segment_integrity_error(metadata: dict[str, Any]) -> str | None:
    integrity = metadata.get("segment_integrity")
    if not isinstance(integrity, dict) or integrity.get("status") == "ok":
        return None
    return (
        "Durable segment integrity failed: "
        f"{integrity.get('orphan_segment_count', 0)} orphan, "
        f"{integrity.get('missing_segment_count', 0)} missing, "
        f"{integrity.get('invalid_segment_count', 0)} invalid, "
        f"{integrity.get('duplicate_segment_count', 0)} duplicate, "
        f"{integrity.get('timestamp_gap_count', 0)} timestamp gaps."
    )


def _concatenate_segment_files(paths: list[Path], metadata: dict[str, Any], label: str) -> np.ndarray:
    segments: list[np.ndarray] = []
    for path in paths:
        try:
            data = DataFilter.read_file(str(path))
        except Exception as exc:
            metadata["errors"].append({"at": utc_now_iso(), "stage": f"read_segment:{label}", "path": str(path), "error": str(exc)})
            continue
        if data.size and data.shape[1]:
            segments.append(data)
    return _concatenate_board_segments(segments)


def _read_metadata_file(session_dir: Path) -> dict[str, Any]:
    try:
        data = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return cast(dict[str, Any], data) if isinstance(data, dict) else {}


def _as_file_map(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(key): str(item) for key, item in value.items() if isinstance(item, str)}


def _add_artifact_once(store: LabStore, session_id: str, artifact: Artifact) -> None:
    session = store.get_session(session_id)
    artifact_path = store.stored_path(artifact.path)
    if session is not None:
        for existing in session.get("artifacts", []):
            if not isinstance(existing, dict):
                continue
            if existing.get("kind") == artifact.kind and store.stored_path(str(existing.get("path"))) == artifact_path:
                return
    store.add_artifact(session_id, artifact)


def _cleanup_partial_finalization_temps(session_dir: Path, metadata: dict[str, Any]) -> None:
    for name in (
        ".brainflow_eeg.csv.gz.tmp",
        ".brainflow_imu.csv.gz.tmp",
        ".brainflow_ancillary.csv.gz.tmp",
        ".brainflow_eeg.csv.gz.gztmp",
        ".brainflow_imu.csv.gz.gztmp",
        ".brainflow_ancillary.csv.gz.gztmp",
    ):
        path = session_dir / name
        try:
            if path.exists():
                path.unlink()
        except OSError as exc:
            metadata["errors"].append({"at": utc_now_iso(), "stage": "cleanup_partial_tmp", "path": str(path), "error": str(exc)})


def _complete_segment_paths(
    session_dir: Path,
    metadata: dict[str, Any] | None = None,
) -> dict[str, list[Path]]:
    grouped: dict[str, list[tuple[float, int, Path]]] = {"default": [], "auxiliary": [], "ancillary": []}
    seen_paths: dict[str, set[Path]] = {"default": set(), "auxiliary": set(), "ancillary": set()}
    referenced_paths: dict[str, set[Path]] = {"default": set(), "auxiliary": set(), "ancillary": set()}
    seen_indices: dict[str, set[int]] = {"default": set(), "auxiliary": set(), "ancillary": set()}
    claimed_indices: dict[str, set[int]] = {"default": set(), "auxiliary": set(), "ancillary": set()}
    orphan_streams: set[str] = set()
    index_file = session_dir / SEGMENT_DIR / SEGMENT_INDEX_FILE
    if index_file.is_symlink():
        return {stream: [] for stream in grouped}
    else:
        try:
            lines = index_file.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
    capture_metadata = metadata if metadata is not None else _read_metadata_file(session_dir)
    expected_session_id = str(capture_metadata.get("session_id") or session_dir.name)
    expected_board_id = _as_int(capture_metadata.get("board_id"))
    session_root = session_dir.resolve()
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        stream_name = str(row.get("stream_kind") or "")
        relative_path = row.get("relative_path")
        segment_index = _as_int(row.get("segment_index"))
        if stream_name not in grouped or not isinstance(relative_path, str) or segment_index is None or segment_index < 1:
            continue
        claimed_indices[stream_name].add(segment_index)
        if row.get("complete") is not True:
            continue
        if expected_board_id is None:
            continue
        try:
            validated_stream, segment_index, path = validate_complete_segment_row(
                session_dir,
                row,
                expected_session_id=expected_session_id,
                expected_board_id=expected_board_id,
            )
        except RuntimeError:
            continue
        referenced_paths[validated_stream].add(path)
        first_timestamp = _as_positive_float(row.get("first_brainflow_timestamp"))
        if first_timestamp is None:
            first_timestamp = _as_positive_float(row.get("first_timestamp"))
        sort_timestamp = first_timestamp if first_timestamp is not None else float(segment_index)
        if path in seen_paths[stream_name]:
            continue
        seen_paths[stream_name].add(path)
        seen_indices[stream_name].add(segment_index)
        grouped[stream_name].append((sort_timestamp, segment_index, path))

    # A segment is published before its JSONL row is fsynced. If that append
    # fails, preserve the captured samples by discovering only exact filenames
    # produced by durable_segment_path(). Reconciliation still marks these as
    # orphans, so the session remains visibly untrusted instead of silently
    # claiming complete integrity.
    for stream_name in grouped:
        stream_dir = session_dir / SEGMENT_DIR / stream_name
        if (
            (session_dir / SEGMENT_DIR).is_symlink()
            or stream_dir.is_symlink()
            or not stream_dir.is_dir()
        ):
            continue
        prefix = f"brainflow_{stream_name}_segment_"
        for raw_path in stream_dir.glob(f"{prefix}*.csv"):
            suffix = raw_path.name.removeprefix(prefix).removesuffix(".csv")
            if len(suffix) != 6 or not suffix.isdigit() or raw_path.is_symlink():
                continue
            try:
                path = raw_path.resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            segment_index = int(suffix)
            if (
                not _is_relative_to(path, session_root)
                or not path.is_file()
                or path in referenced_paths[stream_name]
                or path in seen_paths[stream_name]
                or segment_index in seen_indices[stream_name]
                or segment_index in claimed_indices[stream_name]
            ):
                continue
            seen_paths[stream_name].add(path)
            seen_indices[stream_name].add(segment_index)
            orphan_streams.add(stream_name)
            grouped[stream_name].append((float(segment_index), segment_index, path))
    return {
        key: [
            path
            for _, _, path in sorted(
                items,
                key=(lambda item: (item[1], item[0])) if key in orphan_streams else (lambda item: (item[0], item[1])),
            )
        ]
        for key, items in grouped.items()
    }


def _max_segment_elapsed_s(session_dir: Path) -> float | None:
    index_file = session_dir / SEGMENT_DIR / SEGMENT_INDEX_FILE
    max_elapsed: float | None = None
    try:
        lines = index_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        elapsed = _as_positive_float(row.get("elapsed_end_s"))
        if elapsed is not None:
            max_elapsed = elapsed if max_elapsed is None else max(max_elapsed, elapsed)
    return max_elapsed


def _duration_from_session(session: dict[str, Any] | None) -> float | None:
    if not session:
        return None
    actual_duration = _as_positive_float(session.get("actual_duration_s"))
    if actual_duration is not None:
        return actual_duration
    started_value = session.get("started_at")
    stopped_value = session.get("stopped_at")
    if not isinstance(started_value, str) or not isinstance(stopped_value, str):
        return None
    try:
        started = ensure_utc_datetime(started_value)
        stopped = ensure_utc_datetime(stopped_value)
    except ValueError:
        return None
    return max(0.0, (stopped - started).total_seconds())


def _as_int(value: object) -> int | None:
    try:
        return int(cast(Any, value))
    except (TypeError, ValueError):
        return None


def _as_float_or_none(value: object) -> float | None:
    try:
        return float(cast(Any, value))
    except (TypeError, ValueError):
        return None


def _is_relative_to(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
    except ValueError:
        return False
    return True


def _publish_live_snapshot(
    board: BoardShim,
    board_id: int,
    session_id: str,
    duration_s: float | None,
    elapsed: float,
    store: LabStore,
    on_live: LiveCallback | None,
    metadata: dict[str, Any],
    durable_sample_count: int | None = None,
) -> None:
    sfreq = safe_sampling_rate(board_id) or 256
    window_samples = int(min(max(sfreq * 10, sfreq), sfreq * 30))
    try:
        current = board.get_current_board_data(window_samples, preset=BrainFlowPresets.DEFAULT_PRESET)
    except Exception as exc:
        metadata["errors"].append({"at": utc_now_iso(), "stage": "live_snapshot", "error": str(exc)})
        return
    if current.size == 0:
        return
    eeg_rows = safe_get_channels("get_eeg_channels", board_id, BrainFlowPresets.DEFAULT_PRESET)
    rows = [row for row in eeg_rows if 0 <= row < current.shape[0]]
    eeg_uv = current[rows, :] if rows else np.empty((0, 0))
    channels = resolve_eeg_names(len(rows))
    sample_count = durable_sample_count if durable_sample_count is not None else int(current.shape[1])
    event = _live_event(session_id, elapsed, duration_s, sample_count, channels, eeg_uv, sfreq)
    store.upsert_job(
        job_id=f"{session_id}:record",
        session_id=session_id,
        kind="recording",
        lane="acquisition",
        title="Recording",
        status="running",
        progress=_recording_progress(elapsed, duration_s),
        message=f"Recording {int(elapsed)}s",
        result=recording_job_result(
            store.base_dir / session_id,
            phase="recording",
            stream_started=True,
            connected=True,
            latest_sample_count=sample_count,
            last_sample_elapsed_s=elapsed,
        ),
    )
    if on_live:
        on_live(event)


def _downsample_for_live(eeg_uv: np.ndarray, points: int = 160) -> list[list[float]]:
    if eeg_uv.size == 0:
        return []
    step = max(1, eeg_uv.shape[1] // points)
    clipped = eeg_uv[:, ::step][:, -points:]
    return [[round(float(value), 3) for value in row] for row in clipped]


def _live_event(
    session_id: str,
    elapsed: float,
    duration_s: float | None,
    sample_count: int,
    channels: list[str],
    eeg_uv: np.ndarray,
    sfreq: float,
) -> dict[str, Any]:
    rows = _downsample_for_live(eeg_uv)
    samples_by_channel = {channel: rows[idx] for idx, channel in enumerate(channels) if idx < len(rows)}
    quality_rows = summarize_quality(eeg_uv, channels)
    contact_quality = {row["channel"]: row for row in quality_rows}
    return {
        "type": "live",
        "session_id": session_id,
        "elapsed_s": round(elapsed, 2),
        "remaining_s": max(0, round(duration_s - elapsed, 2)) if duration_s is not None else None,
        "sample_count": sample_count,
        "sample_rate": sfreq,
        "channel_order": channels,
        "channels": channels,
        "quality": quality_rows,
        "contact_quality": contact_quality,
        "band_power": rolling_band_power(eeg_uv[0], sfreq) if eeg_uv.size else {},
        "eeg": samples_by_channel,
        "eeg_rows": rows,
        "samples": samples_by_channel,
    }


def _safe_board_data(board: BoardDataDrainer, preset: BrainFlowPresets, metadata: dict[str, Any], label: str) -> np.ndarray:
    try:
        return board.get_board_data(preset=preset)
    except Exception as exc:
        metadata["errors"].append({"at": utc_now_iso(), "stage": f"get_board_data:{label}", "error": str(exc)})
        return np.empty((0, 0))


def _append_board_data(existing: np.ndarray, tail: np.ndarray) -> np.ndarray:
    if tail.size == 0 or tail.shape[1] == 0:
        return existing
    if existing.size == 0 or existing.shape[1] == 0:
        return tail
    if existing.shape[0] != tail.shape[0]:
        return existing
    return np.concatenate([existing, tail], axis=1)


def _concatenate_board_segments(segments: list[np.ndarray]) -> np.ndarray:
    nonempty = [segment for segment in segments if segment.size and segment.shape[1]]
    if not nonempty:
        return np.empty((0, 0))
    row_count = nonempty[0].shape[0]
    aligned = [segment for segment in nonempty if segment.shape[0] == row_count]
    if not aligned:
        return np.empty((0, 0))
    return np.concatenate(aligned, axis=1)


def _merge_board_data_by_timestamp(
    final_data: np.ndarray,
    checkpoint_segments: list[np.ndarray],
    board_id: int,
    metadata: dict[str, Any],
) -> np.ndarray:
    segments = [segment for segment in [*checkpoint_segments, final_data] if segment.size and segment.shape[1]]
    if not segments:
        return final_data
    row_count = final_data.shape[0] if final_data.size and final_data.shape[1] else segments[0].shape[0]
    aligned = [segment for segment in segments if segment.shape[0] == row_count]
    if not aligned:
        return final_data
    timestamp_row = _timestamp_row(board_id, metadata, row_count)
    if timestamp_row is None:
        return final_data
    combined = np.concatenate(aligned, axis=1)
    timestamps = combined[timestamp_row, :]
    finite_mask = np.isfinite(timestamps)
    if np.count_nonzero(finite_mask) < 2:
        return final_data
    finite_indices = np.flatnonzero(finite_mask)
    finite_timestamps = timestamps[finite_mask]
    _, first_unique_positions = np.unique(finite_timestamps, return_index=True)
    ordered_unique_indices = finite_indices[first_unique_positions[np.argsort(finite_timestamps[first_unique_positions])]]
    if ordered_unique_indices.size <= (final_data.shape[1] if final_data.size else 0):
        return final_data
    return combined[:, ordered_unique_indices]


def _board_data_duration_s(data: np.ndarray, board_id: int, metadata: dict[str, Any]) -> float:
    if data.size == 0 or data.shape[1] == 0:
        return 0.0
    summary = eeg_capture_summary(data, board_id, metadata)
    return _as_positive_float(summary.get("eeg_capture_duration_s")) or 0.0


def _timestamp_row(board_id: int, metadata: dict[str, Any], row_count: int) -> int | None:
    return _timestamp_row_for_stream(board_id, "default", row_count, metadata)


def _timestamp_row_for_preset(board_id: int, preset: BrainFlowPresets, row_count: int, metadata: dict[str, Any]) -> int | None:
    stream_name = {
        BrainFlowPresets.DEFAULT_PRESET: "default",
        BrainFlowPresets.AUXILIARY_PRESET: "auxiliary",
        BrainFlowPresets.ANCILLARY_PRESET: "ancillary",
    }.get(preset, "default")
    return _timestamp_row_for_stream(board_id, stream_name, row_count, metadata)


def _sampling_rate_for_preset(board_id: int, preset: BrainFlowPresets, metadata: dict[str, Any]) -> int | None:
    stream_name = {
        BrainFlowPresets.DEFAULT_PRESET: "default",
        BrainFlowPresets.AUXILIARY_PRESET: "auxiliary",
        BrainFlowPresets.ANCILLARY_PRESET: "ancillary",
    }.get(preset, "default")
    channel_info_obj = metadata.get("channel_map")
    channel_info = cast(dict[str, Any], channel_info_obj) if isinstance(channel_info_obj, dict) else channel_map(board_id)
    stream_info_obj = channel_info.get(stream_name)
    stream_info = cast(dict[str, Any], stream_info_obj) if isinstance(stream_info_obj, dict) else {}
    metadata_sfreq = _as_positive_float(stream_info.get("sampling_rate_hz"))
    if metadata_sfreq is not None:
        return int(metadata_sfreq)
    if "sampling_rate_hz" in stream_info:
        return None
    return safe_sampling_rate(board_id, preset)


def _timestamp_row_for_stream(board_id: int, stream_name: str, row_count: int, metadata: dict[str, Any]) -> int | None:
    channel_info_obj = metadata.get("channel_map")
    channel_info = cast(dict[str, Any], channel_info_obj) if isinstance(channel_info_obj, dict) else channel_map(board_id)
    stream_info_obj = channel_info.get(stream_name)
    stream_info = cast(dict[str, Any], stream_info_obj) if isinstance(stream_info_obj, dict) else {}
    timestamp_channels = stream_info.get("timestamp_channel")
    return _timestamp_row_from_channels(timestamp_channels, row_count)


def _timestamp_row_from_channels(timestamp_channels: object, row_count: int) -> int | None:
    if not isinstance(timestamp_channels, list) or not timestamp_channels:
        return None
    row = timestamp_channels[0]
    if not isinstance(row, int) or row < 0 or row >= row_count:
        return None
    return row


def _timestamp_span(data: np.ndarray, timestamp_row: int | None) -> tuple[float | None, float | None]:
    if timestamp_row is None or data.size == 0 or timestamp_row >= data.shape[0]:
        return None, None
    timestamps = data[timestamp_row, :]
    finite = timestamps[np.isfinite(timestamps)]
    if finite.size == 0:
        return None, None
    return float(np.nanmin(finite)), float(np.nanmax(finite))


def _timestamp_duration_s(data: np.ndarray, default_info: dict[str, Any]) -> float | None:
    if data.size == 0 or data.shape[1] < 2:
        return None
    timestamp_channels = default_info.get("timestamp_channel")
    if not isinstance(timestamp_channels, list) or not timestamp_channels:
        return None
    row = timestamp_channels[0]
    if not isinstance(row, int) or row < 0 or row >= data.shape[0]:
        return None
    timestamps = data[row, :]
    finite = timestamps[np.isfinite(timestamps)]
    if finite.size < 2:
        return None
    duration_s = float(np.nanmax(finite) - np.nanmin(finite))
    return duration_s if duration_s > 0 else 0.0


def _as_positive_float(value: object) -> float | None:
    if not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _data_summary(data: np.ndarray) -> dict[str, int]:
    if data.size == 0:
        return {"row_count": 0, "sample_count": 0}
    return {"row_count": int(data.shape[0]), "sample_count": int(data.shape[1])}


def _write_recording_artifacts(
    config: RecorderConfig,
    store: LabStore,
    session_dir: Path,
    metadata: dict[str, Any],
    board_id: int,
    eeg_data: np.ndarray,
    imu_data: np.ndarray,
    ancillary_data: np.ndarray,
    *,
    files: dict[str, str] | None = None,
    write_csv: bool = True,
) -> dict[str, str]:
    files = dict(files or {})
    if write_csv and write_compressed_brainflow_csv(eeg_data, session_dir / "brainflow_eeg.csv.gz"):
        files["brainflow_eeg_csv"] = "brainflow_eeg.csv.gz"
        _add_artifact_once(store, config.session_id, Artifact("brainflow_eeg_csv", str(session_dir / "brainflow_eeg.csv.gz"), _data_summary(eeg_data)))
    if write_csv and write_compressed_brainflow_csv(imu_data, session_dir / "brainflow_imu.csv.gz"):
        files["brainflow_imu_csv"] = "brainflow_imu.csv.gz"
        _add_artifact_once(store, config.session_id, Artifact("brainflow_imu_csv", str(session_dir / "brainflow_imu.csv.gz"), _data_summary(imu_data)))
    if write_csv and write_compressed_brainflow_csv(ancillary_data, session_dir / "brainflow_ancillary.csv.gz"):
        files["brainflow_ancillary_csv"] = "brainflow_ancillary.csv.gz"
        _add_artifact_once(
            store,
            config.session_id,
            Artifact("brainflow_ancillary_csv", str(session_dir / "brainflow_ancillary.csv.gz"), _data_summary(ancillary_data)),
        )

    try:
        quality_file = _write_signal_quality_artifact(config, store, session_dir, metadata, board_id, eeg_data)
        if quality_file:
            files[SIGNAL_QUALITY_ARTIFACT_KIND] = quality_file
    except Exception as exc:
        metadata["errors"].append({"at": utc_now_iso(), "stage": "signal_quality", "error": str(exc)})

    if eeg_data.size and eeg_data.shape[1]:
        edf_file = session_dir / "eeg.edf"
        edf_temporary = session_dir / ".eeg.tmp.edf"
        try:
            if edf_file.is_symlink():
                raise RuntimeError("Refusing to replace a symbolic-link EDF artifact.")
            edf_temporary.unlink(missing_ok=True)
            edf_info = export_eeg_edf(
                eeg_data=eeg_data,
                board_id=board_id,
                started_at_iso=metadata["started_at_iso"],
                out_file=edf_temporary,
                include_other=config.include_other_eeg,
            )
            publish_edf_atomically(edf_temporary, edf_file)
            files["eeg_edf"] = "eeg.edf"
            metadata["edf"] = edf_info
            _add_artifact_once(store, config.session_id, Artifact("eeg_edf", str(edf_file), edf_info))
        except Exception as exc:
            files.pop("eeg_edf", None)
            metadata.pop("edf", None)
            try:
                edf_temporary.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                metadata["errors"].append(
                    {"at": utc_now_iso(), "stage": "cleanup_eeg_edf", "error": str(cleanup_exc)}
                )
            metadata["errors"].append({"at": utc_now_iso(), "stage": "export_eeg_edf", "error": str(exc)})
    return files


def _write_signal_quality_artifact(
    config: RecorderConfig,
    store: LabStore,
    session_dir: Path,
    metadata: dict[str, Any],
    board_id: int,
    eeg_data: np.ndarray,
) -> str | None:
    if not eeg_data.size or not eeg_data.shape[1]:
        return None
    rows, channel_names, sfreq = eeg_rows_for_export(eeg_data, board_id, config.include_other_eeg)
    if not rows:
        return None
    signal_quality = build_signal_quality_summary(
        eeg_data[rows, :],
        channel_names,
        session_id=config.session_id,
        sample_rate_hz=sfreq,
        source={
            "brainflow_rows": rows,
            "artifact": "brainflow_eeg.csv.gz",
            "include_other_eeg": config.include_other_eeg,
        },
    )
    out_file = session_dir / "signal_quality.json"
    if out_file.is_symlink():
        raise RuntimeError("Refusing to replace a symbolic-link signal-quality artifact.")
    write_json_atomically(out_file, signal_quality)
    metadata["signal_quality"] = {
        "file": "signal_quality.json",
        "quality": signal_quality["overall"]["quality"],
        "score": signal_quality["overall"]["score"],
        "channel_count": signal_quality["overall"]["channel_count"],
    }
    _add_artifact_once(
        store,
        config.session_id,
        Artifact(
            SIGNAL_QUALITY_ARTIFACT_KIND,
            str(out_file),
            {
                "quality": signal_quality["overall"]["quality"],
                "score": signal_quality["overall"]["score"],
                "channels": channel_names,
                "sample_rate_hz": sfreq,
            },
        ),
    )
    return "signal_quality.json"


def _write_metadata(session_dir: Path, metadata: dict[str, Any]) -> None:
    write_session_metadata(session_dir, metadata)
