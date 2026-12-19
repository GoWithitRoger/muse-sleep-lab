"""Signal quality heuristics for Muse-style EEG channels."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from .timeutils import utc_now_iso

MUSE_CHANNELS = ["TP9", "AF7", "AF8", "TP10"]


@dataclass(frozen=True)
class ChannelQuality:
    channel: str
    quality: str
    score: float
    rms_uv: float
    peak_to_peak_uv: float
    flatline_fraction: float
    saturated_fraction: float
    drift_uv: float

    def as_dict(self) -> dict[str, Any]:
        rms = round(self.rms_uv, 3)
        peak_to_peak = round(self.peak_to_peak_uv, 3)
        flatline = round(self.flatline_fraction, 4)
        saturation = round(self.saturated_fraction, 4)
        drift = round(self.drift_uv, 3)
        return {
            "channel": self.channel,
            "quality": self.quality,
            "score": round(self.score, 3),
            "rms": rms,
            "rms_uv": rms,
            "peak_to_peak": peak_to_peak,
            "peak_to_peak_uv": peak_to_peak,
            "flatline": flatline,
            "flatline_fraction": flatline,
            "saturation": saturation,
            "saturation_fraction": saturation,
            "saturated_fraction": saturation,
            "drift": drift,
            "drift_uv": drift,
        }


def summarize_quality(eeg_uv: np.ndarray, channel_names: list[str] | None = None) -> list[dict[str, Any]]:
    if eeg_uv.size == 0:
        return []
    if eeg_uv.ndim == 1:
        eeg_uv = eeg_uv.reshape(1, -1)
    names = channel_names or MUSE_CHANNELS[: eeg_uv.shape[0]]
    results: list[dict[str, Any]] = []
    for idx in range(min(eeg_uv.shape[0], len(names))):
        results.append(score_channel(eeg_uv[idx], names[idx]).as_dict())
    return results


def build_signal_quality_summary(
    eeg_uv: np.ndarray,
    channel_names: list[str] | None = None,
    *,
    session_id: str | None = None,
    sample_rate_hz: float | None = None,
    source: dict[str, Any] | None = None,
) -> dict[str, Any]:
    data = np.asarray(eeg_uv, dtype=float)
    channels = summarize_quality(data, channel_names)
    scores = [float(row["score"]) for row in channels]
    overall_score = round(float(np.nanmean(scores)), 3) if scores else 0.0
    return {
        "schema_version": 1,
        "session_id": session_id,
        "generated_at": utc_now_iso(),
        "sample_rate_hz": sample_rate_hz,
        "sample_count": int(data.shape[1]) if data.ndim == 2 else int(data.size),
        "overall": {
            "quality": quality_label(overall_score),
            "score": overall_score,
            "channel_count": len(channels),
        },
        "channels": channels,
        "source": source or {},
    }


def quality_label(score: float) -> str:
    if score >= 0.75:
        return "good"
    if score >= 0.45:
        return "fair"
    if score >= 0.2:
        return "poor"
    return "no_signal"


def score_channel(samples_uv: np.ndarray, channel: str) -> ChannelQuality:
    samples = np.asarray(samples_uv, dtype=float)
    samples = samples[np.isfinite(samples)]
    if samples.size < 8:
        return ChannelQuality(channel, "no_signal", 0.0, 0.0, 0.0, 1.0, 0.0, 0.0)

    centered = samples - np.nanmedian(samples)
    rms = float(np.sqrt(np.nanmean(centered**2)))
    ptp = float(np.nanpercentile(samples, 99) - np.nanpercentile(samples, 1))
    diffs = np.abs(np.diff(samples))
    flatline_fraction = float(np.mean(diffs < 0.01)) if diffs.size else 1.0
    saturated_fraction = float(np.mean(np.abs(samples) > 750.0))
    drift = float(abs(np.nanmedian(samples[-max(1, samples.size // 5) :]) - np.nanmedian(samples[: max(1, samples.size // 5)])))

    penalties = 0.0
    if rms < 0.2 or ptp < 1.0:
        penalties += 0.55
    if rms > 150 or ptp > 1000:
        penalties += 0.4
    penalties += min(0.35, flatline_fraction * 0.45)
    penalties += min(0.35, saturated_fraction * 2.5)
    if drift > 250:
        penalties += 0.2

    score = max(0.0, min(1.0, 1.0 - penalties))
    return ChannelQuality(channel, quality_label(score), score, rms, ptp, flatline_fraction, saturated_fraction, drift)


def rolling_band_power(eeg_uv: np.ndarray, sfreq: float) -> dict[str, float]:
    samples = np.asarray(eeg_uv, dtype=float)
    samples = samples[np.isfinite(samples)]
    if samples.size < max(8, int(sfreq)):
        return {"delta": 0.0, "theta": 0.0, "alpha": 0.0, "beta": 0.0}
    centered = samples - np.nanmean(samples)
    freqs = np.fft.rfftfreq(centered.size, d=1.0 / sfreq)
    power = np.abs(np.fft.rfft(centered)) ** 2

    def band(lo: float, hi: float) -> float:
        mask = (freqs >= lo) & (freqs < hi)
        if not np.any(mask):
            return 0.0
        return float(np.nanmean(power[mask]))

    raw = {
        "delta": band(0.5, 4.0),
        "theta": band(4.0, 8.0),
        "alpha": band(8.0, 13.0),
        "beta": band(13.0, 30.0),
    }
    total = sum(raw.values()) or 1.0
    return {key: round(value / total, 4) for key, value in raw.items()}
