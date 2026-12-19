"""Lightweight validation summaries for generated synthetic scenarios."""

from __future__ import annotations

from typing import Any

import numpy as np

from .hypnogram import ScenarioTruth


def summarize_generated_eeg(eeg_data: np.ndarray, truth: ScenarioTruth) -> dict[str, Any]:
    if eeg_data.size == 0 or eeg_data.shape[1] == 0:
        return {"sample_count": 0, "duration_s": 0.0, "channel_rms_uv": []}
    channel_rows = [row for row in [1, 2, 3, 4] if row < eeg_data.shape[0]]
    rms = [round(float(np.sqrt(np.mean(np.square(eeg_data[row, :])))), 3) for row in channel_rows]
    return {
        "sample_count": int(eeg_data.shape[1]),
        "duration_s": round(float(eeg_data.shape[1]) / 256.0, 3),
        "expected_duration_s": round(truth.duration_s, 3),
        "channel_rms_uv": rms,
        "stage_totals_s": truth.stage_totals_s(),
    }
