"""BrainFlow-shaped board wrapper for synthetic sleep scenarios."""

from __future__ import annotations

import numpy as np
from brainflow import BrainFlowPresets

from .hypnogram import ScenarioTruth
from .signals import generate_ancillary_chunk, generate_auxiliary_chunk, generate_default_chunk


class ScenarioMuseBoard:
    """Deterministic Muse-shaped generator implementing BrainFlow get_board_data."""

    def __init__(
        self,
        truth: ScenarioTruth,
        *,
        default_sfreq: int = 256,
        auxiliary_sfreq: int = 52,
        ancillary_sfreq: int = 64,
        chunk_s: float = 30.0,
        start_s: float = 0.0,
    ) -> None:
        self.truth = truth
        self.default_sfreq = default_sfreq
        self.auxiliary_sfreq = auxiliary_sfreq
        self.ancillary_sfreq = ancillary_sfreq
        self.chunk_s = chunk_s
        self._cursors_s = {
            int(BrainFlowPresets.DEFAULT_PRESET.value): start_s,
            int(BrainFlowPresets.AUXILIARY_PRESET.value): start_s,
            int(BrainFlowPresets.ANCILLARY_PRESET.value): start_s,
        }

    def get_board_data(self, preset: BrainFlowPresets) -> np.ndarray:
        preset_value = int(preset.value)
        cursor_s = self._cursors_s.get(preset_value, 0.0)
        duration_s = max(0.0, min(self.chunk_s, self.truth.duration_s - cursor_s))
        if duration_s <= 0:
            return np.empty((0, 0))
        self._cursors_s[preset_value] = cursor_s + duration_s
        if preset == BrainFlowPresets.DEFAULT_PRESET:
            data = generate_default_chunk(self.truth, cursor_s, duration_s, self.default_sfreq)
            return _apply_transport_events(data, self.truth, timestamp_row=9)
        if preset == BrainFlowPresets.AUXILIARY_PRESET:
            data = generate_auxiliary_chunk(self.truth, cursor_s, duration_s, self.auxiliary_sfreq)
            return _apply_transport_events(data, self.truth, timestamp_row=7)
        if preset == BrainFlowPresets.ANCILLARY_PRESET:
            data = generate_ancillary_chunk(self.truth, cursor_s, duration_s, self.ancillary_sfreq)
            return _apply_transport_events(data, self.truth, timestamp_row=4)
        return np.empty((0, 0))


def synthetic_muse_channel_map() -> dict[str, dict[str, object]]:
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


def _apply_transport_events(data: np.ndarray, truth: ScenarioTruth, *, timestamp_row: int) -> np.ndarray:
    if data.size == 0 or data.shape[1] == 0 or timestamp_row >= data.shape[0]:
        return data
    timestamps = data[timestamp_row, :]
    if timestamps.size == 0:
        return data
    start_s = float(np.nanmin(timestamps))
    end_s = float(np.nanmax(timestamps)) + 1e-9
    for event in truth.events_for_interval(start_s, end_s):
        if event.kind == "transport_gap":
            keep = (timestamps < event.start_s) | (timestamps >= event.end_s)
            data = data[:, keep]
            if data.shape[1] == 0:
                return data
            timestamps = data[timestamp_row, :]
        elif event.kind == "repeated_timestamp":
            mask = (timestamps >= event.start_s) & (timestamps < event.end_s)
            data[timestamp_row, mask] = event.start_s
    return data
