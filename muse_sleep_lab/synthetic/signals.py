"""Signal synthesis for Muse-shaped sleep scenarios."""

from __future__ import annotations

import hashlib

import numpy as np

from .hypnogram import ScenarioTruth
from .profiles import SyntheticEvent

EEG_CHANNELS = ("TP9", "AF7", "AF8", "TP10")
EEG_ROWS = (1, 2, 3, 4)


def stable_seed(seed: int, *parts: object) -> int:
    digest = hashlib.sha256("|".join([str(seed), *(str(part) for part in parts)]).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "little", signed=False) % (2**32)


def generate_default_chunk(truth: ScenarioTruth, start_s: float, duration_s: float, sfreq: int = 256) -> np.ndarray:
    sample_count = max(0, int(round(duration_s * sfreq)))
    if sample_count <= 0:
        return np.empty((0, 0))
    t = start_s + np.arange(sample_count, dtype=np.float64) / sfreq
    stages = truth.stage_names_for_times(t)
    rng = np.random.default_rng(stable_seed(truth.seed, truth.profile.name, "default", round(start_s, 3), sample_count))
    eeg = np.vstack([_channel_eeg(channel, t, stages, rng, index) for index, channel in enumerate(EEG_CHANNELS)])
    for event in truth.events_for_interval(float(t[0]), float(t[-1]) + (1.0 / sfreq)):
        _apply_eeg_event(eeg, event, t, rng)
    data = np.zeros((10, sample_count), dtype=np.float64)
    for row_index, channel_data in zip(EEG_ROWS, eeg, strict=True):
        data[row_index, :] = channel_data
    data[9, :] = t
    return data


def generate_auxiliary_chunk(truth: ScenarioTruth, start_s: float, duration_s: float, sfreq: int = 52) -> np.ndarray:
    sample_count = max(0, int(round(duration_s * sfreq)))
    if sample_count <= 0:
        return np.empty((0, 0))
    t = start_s + np.arange(sample_count, dtype=np.float64) / sfreq
    rng = np.random.default_rng(stable_seed(truth.seed, truth.profile.name, "auxiliary", round(start_s, 3), sample_count))
    data = np.zeros((9, sample_count), dtype=np.float64)
    respiratory = 0.012 * np.sin(2.0 * np.pi * 0.24 * t)
    data[1, :] = 0.015 * np.sin(2.0 * np.pi * 0.08 * t) + respiratory + rng.normal(0.0, 0.002, sample_count)
    data[2, :] = 0.013 * np.cos(2.0 * np.pi * 0.06 * t + 0.3) + rng.normal(0.0, 0.002, sample_count)
    data[3, :] = 1.0 + 0.01 * np.sin(2.0 * np.pi * 0.03 * t) + rng.normal(0.0, 0.0015, sample_count)
    data[4, :] = 0.004 * np.sin(2.0 * np.pi * 0.10 * t + 0.2) + rng.normal(0.0, 0.001, sample_count)
    data[5, :] = 0.004 * np.cos(2.0 * np.pi * 0.11 * t + 0.7) + rng.normal(0.0, 0.001, sample_count)
    data[6, :] = 0.003 * np.sin(2.0 * np.pi * 0.09 * t + 1.1) + rng.normal(0.0, 0.001, sample_count)
    for event in truth.events_for_interval(float(t[0]), float(t[-1]) + (1.0 / sfreq)):
        _apply_motion_event(data, event, t, rng)
    data[7, :] = t
    return data


def generate_ancillary_chunk(truth: ScenarioTruth, start_s: float, duration_s: float, sfreq: int = 64) -> np.ndarray:
    sample_count = max(0, int(round(duration_s * sfreq)))
    if sample_count <= 0:
        return np.empty((0, 0))
    t = start_s + np.arange(sample_count, dtype=np.float64) / sfreq
    stages = truth.stage_names_for_times(t)
    rng = np.random.default_rng(stable_seed(truth.seed, truth.profile.name, "ancillary", round(start_s, 3), sample_count))
    heart_rate_hz = _heart_rate_hz(stages)
    phase = 2.0 * np.pi * np.cumsum(heart_rate_hz) / sfreq
    pulse = np.maximum(0.0, np.sin(phase)) ** 2
    slow = np.sin(2.0 * np.pi * 0.025 * t)
    data = np.zeros((6, sample_count), dtype=np.float64)
    data[1, :] = 50000 + 1150 * pulse + 260 * slow + rng.normal(0.0, 45.0, sample_count)
    data[2, :] = 48200 + 950 * pulse + 210 * slow + rng.normal(0.0, 42.0, sample_count)
    data[3, :] = 46900 + 760 * pulse + 150 * slow + rng.normal(0.0, 40.0, sample_count)
    for event in truth.events_for_interval(float(t[0]), float(t[-1]) + (1.0 / sfreq)):
        _apply_ppg_event(data, event, t)
    data[4, :] = t
    return data


def _channel_eeg(channel: str, t: np.ndarray, stages: np.ndarray, rng: np.random.Generator, index: int) -> np.ndarray:
    phase = index * 0.45
    signal = np.zeros_like(t, dtype=np.float64)
    alpha = _stage_values(stages, {"W": 24.0, "N1": 10.0, "N2": 5.0, "N3": 2.0, "REM": 4.0})
    theta = _stage_values(stages, {"W": 6.0, "N1": 18.0, "N2": 16.0, "N3": 10.0, "REM": 13.0})
    delta = _stage_values(stages, {"W": 3.0, "N1": 8.0, "N2": 12.0, "N3": 44.0, "REM": 5.0})
    sigma = _stage_values(stages, {"W": 2.0, "N1": 4.0, "N2": 14.0, "N3": 7.0, "REM": 3.0})
    beta = _stage_values(stages, {"W": 9.0, "N1": 5.0, "N2": 4.0, "N3": 2.5, "REM": 7.5})
    frontal_gain = 1.12 if channel in {"AF7", "AF8"} else 0.92
    temporal_gain = 1.15 if channel in {"TP9", "TP10"} else 0.88
    left_gain = 1.05 if channel in {"TP9", "AF7"} else 0.98
    signal += temporal_gain * alpha * np.sin(2.0 * np.pi * (9.5 + index * 0.18) * t + phase)
    signal += theta * np.sin(2.0 * np.pi * (5.6 + index * 0.12) * t + phase * 0.7)
    signal += frontal_gain * delta * np.sin(2.0 * np.pi * (1.15 + index * 0.04) * t + phase * 0.4)
    signal += sigma * _spindle_envelope(t, stages, index) * np.sin(2.0 * np.pi * (13.2 + index * 0.2) * t)
    signal += beta * np.sin(2.0 * np.pi * (19.0 + index * 0.8) * t + phase)
    signal += _k_complex_wave(t, stages, index) * frontal_gain
    rem_mask = stages == "REM"
    signal[rem_mask] += frontal_gain * 9.0 * np.sin(2.0 * np.pi * 3.2 * t[rem_mask] + phase)
    noise_scale = _stage_values(stages, {"W": 7.0, "N1": 5.5, "N2": 4.3, "N3": 3.5, "REM": 5.8})
    signal += rng.normal(0.0, noise_scale, t.size)
    return signal * left_gain


def _stage_values(stages: np.ndarray, values: dict[str, float]) -> np.ndarray:
    out = np.zeros(stages.shape, dtype=np.float64)
    for stage, value in values.items():
        out[stages == stage] = value
    return out


def _spindle_envelope(t: np.ndarray, stages: np.ndarray, channel_index: int) -> np.ndarray:
    n2 = stages == "N2"
    centers = np.arange(90.0 + channel_index * 9.0, max(float(t[-1]) + 45.0, 120.0), 95.0)
    envelope = np.zeros_like(t)
    for center in centers:
        envelope += np.exp(-0.5 * ((t - center) / 1.2) ** 2)
    return envelope * n2.astype(float)


def _k_complex_wave(t: np.ndarray, stages: np.ndarray, channel_index: int) -> np.ndarray:
    n2 = stages == "N2"
    centers = np.arange(130.0 + channel_index * 17.0, max(float(t[-1]) + 60.0, 180.0), 210.0)
    wave = np.zeros_like(t)
    for center in centers:
        wave += -55.0 * np.exp(-0.5 * ((t - center) / 0.32) ** 2)
        wave += 32.0 * np.exp(-0.5 * ((t - center - 0.7) / 0.46) ** 2)
    return wave * n2.astype(float)


def _heart_rate_hz(stages: np.ndarray) -> np.ndarray:
    bpm = _stage_values(stages, {"W": 72.0, "N1": 66.0, "N2": 61.0, "N3": 56.0, "REM": 69.0})
    return bpm / 60.0


def _event_mask(event: SyntheticEvent, t: np.ndarray) -> np.ndarray:
    return (t >= event.start_s) & (t < event.end_s)


def _event_envelope(event: SyntheticEvent, t: np.ndarray) -> np.ndarray:
    mask = _event_mask(event, t)
    envelope = np.zeros_like(t, dtype=np.float64)
    if not np.any(mask):
        return envelope
    local = (t[mask] - event.start_s) / max(event.duration_s, 1e-6)
    envelope[mask] = np.sin(np.pi * np.clip(local, 0.0, 1.0)) ** 2
    return envelope


def _apply_eeg_event(eeg: np.ndarray, event: SyntheticEvent, t: np.ndarray, rng: np.random.Generator) -> None:
    mask = _event_mask(event, t)
    if not np.any(mask):
        return
    channel_indexes = _channel_indexes(event.channels)
    envelope = _event_envelope(event, t)
    if event.kind in {"motion_burst", "posture_shift", "plm_burst", "rem_motion"}:
        burst = event.intensity * (70.0 * envelope * np.sin(2.0 * np.pi * 1.8 * t) + rng.normal(0.0, 22.0, t.size) * envelope)
        eeg[:, :] += burst
    elif event.kind in {"brief_arousal", "respiratory_arousal"}:
        eeg[:, :] += event.intensity * envelope * (18.0 * np.sin(2.0 * np.pi * 18.0 * t) + 10.0 * rng.normal(0.0, 1.0, t.size))
    elif event.kind == "contact_loss":
        for idx in channel_indexes:
            eeg[idx, mask] = rng.normal(0.0, 0.5, int(np.count_nonzero(mask)))
    elif event.kind == "high_impedance":
        for idx in channel_indexes:
            eeg[idx, :] += event.intensity * envelope * rng.normal(0.0, 85.0, t.size)
    elif event.kind == "channel_disagreement":
        for idx in channel_indexes:
            eeg[idx, :] += event.intensity * envelope * (35.0 * np.sin(2.0 * np.pi * 10.0 * t) + rng.normal(0.0, 14.0, t.size))


def _apply_motion_event(data: np.ndarray, event: SyntheticEvent, t: np.ndarray, rng: np.random.Generator) -> None:
    if event.kind not in {
        "motion_burst",
        "posture_shift",
        "plm_burst",
        "rem_motion",
        "brief_arousal",
        "respiratory_arousal",
    }:
        return
    envelope = _event_envelope(event, t)
    if not np.any(envelope):
        return
    magnitude = event.intensity * (0.08 if event.kind in {"plm_burst", "rem_motion"} else 0.05)
    data[1, :] += magnitude * envelope * np.sin(2.0 * np.pi * 2.2 * t)
    data[2, :] += magnitude * envelope * np.cos(2.0 * np.pi * 1.7 * t)
    data[3, :] += magnitude * envelope
    data[4:7, :] += event.intensity * envelope * rng.normal(0.0, 0.025, (3, t.size))


def _apply_ppg_event(data: np.ndarray, event: SyntheticEvent, t: np.ndarray) -> None:
    envelope = _event_envelope(event, t)
    if not np.any(envelope):
        return
    if event.kind == "respiratory_arousal":
        data[1:4, :] -= event.intensity * 900.0 * envelope
    elif event.kind in {"motion_burst", "posture_shift", "plm_burst", "rem_motion"}:
        data[1:4, :] += event.intensity * 650.0 * envelope * np.sin(2.0 * np.pi * 3.0 * t)
    elif event.kind == "contact_loss":
        data[1:4, :] *= 1.0 - 0.25 * envelope


def _channel_indexes(channels: tuple[str, ...]) -> tuple[int, ...]:
    if not channels:
        return tuple(range(len(EEG_CHANNELS)))
    indexes = [index for index, channel in enumerate(EEG_CHANNELS) if channel in channels]
    return tuple(indexes) or tuple(range(len(EEG_CHANNELS)))
