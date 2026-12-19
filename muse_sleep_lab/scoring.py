"""Sleep scoring adapters for Muse Sleep Lab."""

from __future__ import annotations

import warnings
from typing import Any

import numpy as np
from sklearn.exceptions import InconsistentVersionWarning
import mne
import yasa

from .stages import ARTIFACT_STAGE

warnings.filterwarnings("ignore", category=InconsistentVersionWarning)

SCORER_NAME = "yasa_baseline"

# Muse records AF7/AF8/TP9/TP10 against a nearby Fpz reference. YASA was
# trained on central EEG referenced to the contralateral mastoid, so a frontal
# electrode re-referenced to the opposite ear is the closest Muse derivation.
MUSE_CROSS_HEAD_DERIVATIONS = (("AF8", "TP9"), ("AF7", "TP10"))
# Epochs whose channel swings this far from its median, or barely moves, are
# saturation, lost contact, or gross movement rather than scorable EEG.
ARTIFACT_EXCURSION_UV = 400.0
FLATLINE_STD_UV = 1.0
# Cross-head derivations need the temporal electrode on the skin; fall back to
# a single frontal channel when the best derivation is mostly unusable.
MAX_DERIVATION_ARTIFACT_FRACTION = 0.5
# The horizontal-EOG proxy only helps when the second frontal electrode is clean.
MAX_EOG_ARTIFACT_FRACTION = 0.1
EPOCH_S = 30


def artifact_epochs(signal_uv: np.ndarray, sf: float) -> np.ndarray:
    """Flag 30-second epochs that are saturated, flat, or grossly disturbed."""

    epoch_samples = int(round(EPOCH_S * sf))
    count = signal_uv.size // epoch_samples
    if count == 0:
        return np.zeros(0, dtype=bool)
    epochs = signal_uv[: count * epoch_samples].reshape(count, epoch_samples)
    centered = epochs - np.median(epochs, axis=1, keepdims=True)
    finite = np.isfinite(centered).all(axis=1)
    excursion = np.nanmax(np.abs(centered), axis=1) > ARTIFACT_EXCURSION_UV
    flat = np.nanstd(centered, axis=1) < FLATLINE_STD_UV
    return ~finite | excursion | flat


def stage_continuous_muse_eeg(channels_uv: dict[str, np.ndarray], sf: float, *, eeg: str = "auto") -> dict[str, Any]:
    """Stage one continuous Muse recording with YASA.

    ``channels_uv`` maps Muse channel names to equal-length signals in
    microvolts. YASA derives time-of-night and robust-scaled rolling features
    from its whole input, so callers must pass the full concatenated night
    rather than individual recorder parts.

    With ``eeg="auto"`` the least-artifacted cross-head derivation (AF8-TP9 or
    AF7-TP10) is used, plus the bipolar AF8-AF7 frontal pair as a rough
    horizontal-EOG proxy when it is clean; otherwise the cleanest frontal
    channel is used against the Muse reference. An explicit channel name is
    scored alone. Epochs where any scored input is saturated, flat, or grossly
    disturbed are labeled ART instead of a sleep stage; they still feed YASA's
    rolling features for neighboring epochs. The artifact thresholds are
    practical guards, not validated criteria.
    """

    bad = {name: artifact_epochs(np.asarray(values, dtype=float), sf) for name, values in channels_uv.items()}
    epoch_count = min((flags.size for flags in bad.values()), default=0)
    bad = {name: flags[:epoch_count] for name, flags in bad.items()}
    fractions = {name: round(float(flags.mean()), 4) if flags.size else None for name, flags in bad.items()}

    eog: tuple[str, str] | None = None
    if eeg and eeg.lower() != "auto":
        if eeg not in channels_uv:
            raise ValueError(f"Channel {eeg!r} not found. Available channels: {', '.join(channels_uv)}")
        derivation: tuple[str, str | None] = (eeg, None)
        basis = "explicit caller selection against the Muse reference"
    else:
        candidates = [pair for pair in MUSE_CROSS_HEAD_DERIVATIONS if pair[0] in bad and pair[1] in bad]
        scored = sorted(candidates, key=lambda pair: float((bad[pair[0]] | bad[pair[1]]).mean()) if epoch_count else 1.0)
        best = scored[0] if scored else None
        if best is not None and epoch_count and float((bad[best[0]] | bad[best[1]]).mean()) <= MAX_DERIVATION_ARTIFACT_FRACTION:
            derivation = best
            basis = "auto: least-artifacted frontal-to-contralateral-temporal derivation"
            other = "AF7" if best[0] == "AF8" else "AF8"
            if other in bad and epoch_count and float(bad[other].mean()) <= MAX_EOG_ARTIFACT_FRACTION:
                eog = (best[0], other)
        else:
            frontal = [name for name in ("AF8", "AF7") if name in bad]
            if not frontal:
                raise ValueError("No Muse frontal EEG channel (AF7 or AF8) is available for staging.")
            chosen = min(frontal, key=lambda name: float(bad[name].mean()) if epoch_count else 1.0)
            derivation = (chosen, None)
            basis = "auto fallback: temporal contact unusable, cleanest frontal channel against the Muse reference"

    def derive(pair: tuple[str, str | None]) -> np.ndarray:
        values = np.asarray(channels_uv[pair[0]], dtype=float)
        return values - np.asarray(channels_uv[pair[1]], dtype=float) if pair[1] else values

    eeg_label = "-".join(name for name in derivation if name)
    used = [name for name in (*derivation, *(eog or ())) if name]
    artifact_mask = np.zeros(epoch_count, dtype=bool)
    for name in used:
        artifact_mask |= bad[name]
    description = {
        "eeg_derivation": eeg_label,
        "eog_derivation": "-".join(eog) if eog else None,
        "reference": "contralateral temporal electrode" if derivation[1] else "Muse device reference (Fpz)",
        "selection_basis": basis,
        "channel_artifact_epoch_fraction": fractions,
        "artifact_epoch_count": int(artifact_mask.sum()),
        "artifact_rule": f"any scored input exceeds {ARTIFACT_EXCURSION_UV:.0f} uV from its epoch median or has std below {FLATLINE_STD_UV:.0f} uV",
    }
    if epoch_count == 0:
        return {"status": "not_applicable", "input": description, "rows": [], "scorer": SCORER_NAME, "scorer_version": getattr(yasa, "__version__", "unknown")}

    names = ["EEG"] + (["EOG"] if eog else [])
    stacked = np.vstack([derive(derivation)] + ([derive(eog)] if eog else [])) * 1e-6
    raw = mne.io.RawArray(stacked, mne.create_info(names, sf, ["eeg"] * len(names)), verbose=False)
    prediction = yasa.SleepStaging(raw, eeg_name="EEG", eog_name="EOG" if eog else None).predict()
    hypno = prediction.hypno.astype(str).to_numpy()
    confidence = prediction.proba.max(axis=1).to_numpy()
    rows: list[dict[str, Any]] = []
    for index, stage in enumerate(hypno):
        is_artifact = index < artifact_mask.size and bool(artifact_mask[index])
        rows.append({
            "onset_s": float(index * EPOCH_S),
            "duration_s": float(EPOCH_S),
            "stage": ARTIFACT_STAGE if is_artifact else str(stage),
            "confidence": None if is_artifact else float(confidence[index]),
        })
    return {
        "status": "done",
        "scorer": SCORER_NAME,
        "scorer_version": getattr(yasa, "__version__", "unknown"),
        "input": description,
        "rows": rows,
    }
