#!/usr/bin/env python3
"""Run the isolated AISleep spike against a verified Muse EDF snapshot.

This is an experiment bridge, not a Muse Sleep Lab dependency.  When called
from another interpreter it re-executes itself with the AISleep checkout's
Python 3.10 environment.  The child imports ``aisleep_code`` only after
adding the explicitly supplied checkout to ``sys.path``.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import importlib.metadata
import json
import os
import subprocess
import sys
import warnings
from fractions import Fraction
from pathlib import Path
from typing import Any


EPOCH_S = 30
AISLEEP_SAMPLE_RATE_HZ = 100
AISLEEP_EPOCH_SAMPLES = AISLEEP_SAMPLE_RATE_HZ * EPOCH_S
STAGE_NAMES = {0: "Wake", 1: "N1", 2: "N2", 3: "N3", 4: "REM"}


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    spike_dir = args.spike_dir.expanduser().resolve()
    isolated_python = spike_dir / ".venv310" / "bin" / "python"
    if not args.child:
        if not isolated_python.is_file():
            print(f"AISleep isolated Python is missing: {isolated_python}", file=sys.stderr)
            return 2
        env = os.environ.copy()
        env["AISLEEP_EXPERIMENT_CHILD"] = "1"
        env["PYTHONHASHSEED"] = str(args.seed)
        command = [str(isolated_python), str(Path(__file__).resolve()), *sys.argv[1:], "--child"]
        completed = subprocess.run(command, env=env, text=True)
        return int(completed.returncode)
    try:
        result = run_experiment(args, spike_dir=spike_dir)
    except Exception as exc:  # CLI boundary: preserve a concise failure for batch callers.
        print(f"AISleep experiment failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["status"] == "done" else 1


def run_experiment(args: argparse.Namespace, *, spike_dir: Path) -> dict[str, Any]:
    snapshot_dir = args.snapshot_dir.expanduser().resolve()
    output_dir = args.output_dir.expanduser().resolve()
    _validate_paths(snapshot_dir, output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("MPLCONFIGDIR", str(output_dir / ".mplconfig"))
    os.environ.setdefault("NUMBA_CACHE_DIR", str(output_dir / ".numba-cache"))
    os.environ.setdefault("OUTDATED_IGNORE", "1")
    os.environ.setdefault("PYTHONHASHSEED", str(args.seed))

    # The isolated environment is intentionally the only place where these
    # packages are imported.  The main Muse environment never imports AISleep.
    import numpy as np
    from scipy import signal
    import mne

    np.random.seed(args.seed)
    spike_dir_str = str(spike_dir)
    if spike_dir_str not in sys.path:
        sys.path.insert(0, spike_dir_str)
    from aisleep_code.data_processor import DatasetCreate  # type: ignore

    metadata = _read_json(snapshot_dir / "metadata.json")
    verified = _verified_capture(metadata)
    edf_path = snapshot_dir / "eeg.edf"
    raw = mne.io.read_raw_edf(edf_path, preload=True, verbose=False)
    source_sfreq = float(raw.info["sfreq"])
    if abs(source_sfreq - verified["sampling_rate_hz"]) > 1e-6:
        raise ValueError(
            f"metadata sampling rate {verified['sampling_rate_hz']} does not match EDF {source_sfreq}"
        )
    if verified["sample_count"] > raw.n_times:
        raise ValueError(
            f"verified sample count {verified['sample_count']} exceeds EDF samples {raw.n_times}; refusing padding"
        )

    channels = list(dict.fromkeys(args.channels))
    missing = [channel for channel in channels if channel not in raw.ch_names]
    if missing:
        raise ValueError(f"Missing channel(s): {', '.join(missing)}; available: {', '.join(raw.ch_names)}")

    channel_results: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    for channel in channels:
        try:
            channel_result = _run_channel(
                raw,
                channel,
                verified=verified,
                output_dir=output_dir,
                DatasetCreate=DatasetCreate,
                np=np,
                signal=signal,
                seed=args.seed,
            )
            channel_results.append(channel_result)
        except Exception as exc:
            failures.append({"channel": channel, "error": str(exc)})

    status = "done" if channel_results and not failures else "partial" if channel_results else "failed"
    numerical_status = "numerically_suspect" if any(
        item.get("numerical_status") == "numerically_suspect" for item in channel_results
    ) else "ok"
    provenance = {
        "spike_dir": str(spike_dir),
        "aisleep_commit": _git_commit(spike_dir),
        "aisleep_dirty": _git_dirty(spike_dir),
        "adapter_file": str(Path(__file__).resolve()),
        "adapter_sha256": _sha256(Path(__file__).resolve()),
        "python": sys.version,
        "packages": _package_versions(("mne", "numpy", "pandas", "scipy", "scikit-learn", "umap-learn", "yasa", "lspopt")),
        "seed": args.seed,
        "input_snapshot_dir": str(snapshot_dir),
        "source_edf": str(edf_path),
        "source_edf_sha256": _sha256(edf_path),
        "metadata_sha256": _sha256(snapshot_dir / "metadata.json"),
        "source_units": "microvolts via MNE get_data(units='uV')",
        "upstream_x_signal_units": "microvolts / 1e4; required by upstream sw_detect(*1e4) threshold path",
        "resampling": {"target_hz": AISLEEP_SAMPLE_RATE_HZ, "method": "scipy.signal.resample_poly"},
        "verified_capture": verified,
    }
    result = {
        "schema_version": 1,
        "analysis": "aisleep_experiment",
        "status": status,
        "numerical_status": numerical_status,
        "numerical_review_required": numerical_status == "numerically_suspect",
        "scorer": "aisleep_external",
        "epoch_s": EPOCH_S,
        "channels": channels,
        "provenance": provenance,
        "channel_results": channel_results,
        "failures": failures,
        "limitations": [
            "Research-only AISleep evidence; not clinical sleep staging or a PSG replacement.",
            "The upstream AISleep code is a single-channel 100 Hz algorithm; channels are run independently.",
            "No confidence values are fabricated or inferred because upstream AISleep emits labels only.",
            "Only complete 30-second epochs within the verified sample span are scored; EDF padding and trailing partial data are excluded.",
            "Long missing intervals are not interpolated. The upstream temporal filters may use neighboring scored epochs across a discontinuity; callers must preserve the external epoch map and mark such boundaries for review.",
            "No Muse signal-quality mask is applied by this adapter; quality review remains a separate comparison step.",
        ],
    }
    result_path = output_dir / "analysis_aisleep_experiment.json"
    result["outputs"] = {"analysis_json": str(result_path)}
    result_path.write_text(json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")
    return result


def _run_channel(raw: Any, channel: str, *, verified: dict[str, Any], output_dir: Path, DatasetCreate: Any, np: Any, signal: Any, seed: int) -> dict[str, Any]:
    source_data_uv = raw.get_data(picks=[channel], units="uV")[0, : verified["sample_count"]]
    if not np.isfinite(source_data_uv).all():
        raise ValueError("source channel contains NaN or infinite samples")
    ratio = Fraction(AISLEEP_SAMPLE_RATE_HZ / verified["sampling_rate_hz"]).limit_denominator(1000)
    resampled = signal.resample_poly(source_data_uv, ratio.numerator, ratio.denominator)
    target_samples = round(verified["sample_count"] * AISLEEP_SAMPLE_RATE_HZ / verified["sampling_rate_hz"])
    resampled = np.asarray(resampled[:target_samples], dtype=float)
    epoch_count = len(resampled) // AISLEEP_EPOCH_SAMPLES
    if epoch_count < 1:
        raise ValueError("verified capture contains no complete 30-second epoch")
    scored_samples = epoch_count * AISLEEP_EPOCH_SAMPLES
    epochs = resampled[:scored_samples].reshape(epoch_count, AISLEEP_EPOCH_SAMPLES)
    if not np.isfinite(epochs).all():
        raise ValueError("resampling produced NaN or infinite samples")

    model = DatasetCreate.__new__(DatasetCreate)
    model.no = -1
    model.show = False
    model.sample_rate = AISLEEP_SAMPLE_RATE_HZ
    model.nperseg = AISLEEP_EPOCH_SAMPLES
    # Minimal state normally populated by DatasetCreate.__init__. We bypass
    # that constructor because it reads AISleep's bundled Sleep-EDF paths.
    model.f = None
    model.t = None
    model.Sxx = None
    model.psd = None
    model.freqs = None
    model.psd_umap = None
    model.irasa = {}
    # Upstream find_n3_yasa_check_mean_dis multiplies x_signal by 1e4 before
    # calling YASA's microvolt slow-wave detector. Keep this explicit scale.
    model.x_signal = epochs / 1e4
    model.y = np.zeros(epoch_count, dtype=int)
    np.random.seed(seed)
    captured_warnings: list[dict[str, str]] = []
    with open(os.devnull, "w", encoding="utf-8") as sink, contextlib.redirect_stdout(sink):
        _run_stage(model.compute_sxx, "compute_sxx", captured_warnings)
        _run_stage(model.compute_psd, "compute_psd", captured_warnings)
        _run_stage(model.sleep_stage, "sleep_stage", captured_warnings)
    labels = np.asarray(model.label).astype(int)
    if labels.shape != (epoch_count,) or np.any(~np.isin(labels, list(STAGE_NAMES))):
        raise ValueError("AISleep produced an invalid label vector")

    diagnostics = _numerical_diagnostics(model, np=np, warnings=captured_warnings)

    csv_path = output_dir / f"aisleep_hypnogram_{channel}.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=["epoch", "onset", "duration", "channel", "stage", "quality_flag"])
        writer.writeheader()
        for epoch, label in enumerate(labels.tolist()):
            writer.writerow({"epoch": epoch, "onset": epoch * EPOCH_S, "duration": EPOCH_S, "channel": channel, "stage": STAGE_NAMES[label], "quality_flag": "not_assessed"})
    stage_counts: dict[str, int] = {}
    for label in labels.tolist():
        stage = STAGE_NAMES[label]
        stage_counts[stage] = stage_counts.get(stage, 0) + 1
    return {
        "channel": channel,
        "status": "done",
        "output_csv": str(csv_path),
        "output_csv_sha256": _sha256(csv_path),
        "source_units": "uV",
        "epoch_count": epoch_count,
        "verified_duration_s": verified["duration_s"],
        "scored_duration_s": epoch_count * EPOCH_S,
        "trimmed_trailing_duration_s": max(0.0, verified["duration_s"] - epoch_count * EPOCH_S),
        "stage_counts": stage_counts,
        "confidence": None,
        "numerical_status": diagnostics["status"],
        "numerical_diagnostics": diagnostics,
    }


def _run_stage(function: Any, stage: str, captured_warnings: list[dict[str, str]]) -> None:
    def record(warning: warnings.WarningMessage) -> None:
        item = {
            "stage": stage,
            "category": warning.category.__name__,
            "message": str(warning.message),
            "filename": warning.filename,
            "lineno": str(warning.lineno),
            "count": "1",
        }
        key = (item["stage"], item["category"], item["message"], item["filename"], item["lineno"])
        for existing in captured_warnings:
            existing_key = (existing.get("stage", ""), existing.get("category", ""), existing.get("message", ""), existing.get("filename", ""), existing.get("lineno", ""))
            if existing_key == key:
                existing["count"] = str(int(existing.get("count", "1")) + 1)
                return
        captured_warnings.append(item)

    with warnings.catch_warnings(record=True) as emitted:
        warnings.simplefilter("always")
        try:
            function()
        finally:
            for warning in emitted:
                record(warning)


def _numerical_diagnostics(model: Any, *, np: Any, warnings: list[dict[str, str]]) -> dict[str, Any]:
    slow_wave = np.asarray(getattr(model, "so_percent", np.asarray([], dtype=float)), dtype=float)
    n3_mask = np.asarray(getattr(model, "n3", np.asarray([], dtype=bool)))
    irasa = getattr(model, "irasa", {})
    irasa_arrays: dict[str, dict[str, Any]] = {}
    for name, value in irasa.items() if isinstance(irasa, dict) else ():
        array = np.asarray(value)
        if np.issubdtype(array.dtype, np.number):
            irasa_arrays[str(name)] = {
                "finite": bool(np.isfinite(array).all()),
                "size": int(array.size),
            }
    spectral_arrays: dict[str, dict[str, Any]] = {}
    for name in ("psd", "psd_umap", "Sxx", "Sxx_umap"):
        value = getattr(model, name, None)
        if value is None:
            continue
        array = np.asarray(value)
        numeric = np.issubdtype(array.dtype, np.number)
        spectral_arrays[name] = {
            "finite": bool(np.isfinite(array).all()) if numeric else None,
            "size": int(array.size),
            "zero_count": int(np.count_nonzero(array == 0)) if numeric else None,
            "negative_count": int(np.count_nonzero(array < 0)) if numeric else None,
        }
    flags: list[str] = []
    if slow_wave.size == 0:
        flags.append("n3_slow_wave_weights_unavailable")
    elif not np.isfinite(slow_wave).all():
        flags.append("n3_slow_wave_weights_nonfinite")
    elif float(np.sum(slow_wave)) <= 0.0:
        flags.append("n3_not_interpretable_zero_slow_wave_weight")
    elif int(np.count_nonzero(slow_wave > 0)) < 2:
        flags.append("n3_slow_wave_support_sparse")
    if n3_mask.size and not np.isfinite(n3_mask.astype(float)).all():
        flags.append("n3_mask_nonfinite")
    if any(not item["finite"] for item in irasa_arrays.values()):
        flags.append("irasa_nonfinite")
    if any(
        item.get("category") == "RuntimeWarning"
        and "divide by zero encountered in log" in item.get("message", "")
        and "_kde.py" in item.get("filename", "")
        for item in warnings
    ):
        flags.append("kde_density_underflow")
    return {
        "status": "numerically_suspect" if flags else "ok",
        "flags": flags,
        "warnings": warnings,
        "so_percent": {
            "finite": bool(slow_wave.size and np.isfinite(slow_wave).all()),
            "sum": float(np.sum(slow_wave)) if slow_wave.size else None,
            "nonzero_count": int(np.count_nonzero(slow_wave > 0)) if slow_wave.size else 0,
            "epoch_count": int(slow_wave.size),
        },
        "n3_mask": {
            "available": bool(n3_mask.size),
            "true_count": int(np.count_nonzero(n3_mask)) if n3_mask.size else 0,
            "false_count": int(n3_mask.size - np.count_nonzero(n3_mask)) if n3_mask.size else 0,
            "epoch_count": int(n3_mask.size),
        },
        "irasa_arrays": irasa_arrays,
        "spectral_arrays": spectral_arrays,
        "density_arrays": "not retained by the upstream implementation",
    }


def _verified_capture(metadata: dict[str, Any]) -> dict[str, Any]:
    capture = metadata.get("capture_summary")
    if not isinstance(capture, dict):
        raise ValueError("metadata.json lacks verified capture_summary; refusing EDF-duration fallback")
    count = _positive_int(capture.get("sample_count"))
    rate = _positive_float(capture.get("sampling_rate_hz"))
    if count is None or rate is None:
        raise ValueError("capture_summary requires positive sample_count and sampling_rate_hz")
    return {"sample_count": count, "sampling_rate_hz": rate, "duration_s": count / rate}


def _validate_paths(snapshot_dir: Path, output_dir: Path) -> None:
    edf = snapshot_dir / "eeg.edf"
    if not edf.is_file():
        raise FileNotFoundError(f"Missing snapshot EDF: {edf}")
    metadata = snapshot_dir / "metadata.json"
    if not metadata.is_file():
        raise FileNotFoundError(f"Missing snapshot metadata: {metadata}")
    if output_dir == snapshot_dir or output_dir.is_relative_to(snapshot_dir):
        raise ValueError("output-dir must be separate from the immutable snapshot directory")


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot_dir", type=Path, help="Verified analysis snapshot containing eeg.edf and metadata.json")
    parser.add_argument("--output-dir", required=True, type=Path, help="Separate derived output directory")
    parser.add_argument("--spike-dir", type=Path, default=Path.home() / "Projects" / "AISleep-spike")
    parser.add_argument("--channels", nargs="+", required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected JSON object: {path}")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _git_commit(path: Path) -> str | None:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()
    except Exception:
        return None


def _git_dirty(path: Path) -> bool | None:
    try:
        return bool(subprocess.check_output(["git", "status", "--short"], cwd=path, text=True).strip())
    except Exception:
        return None


def _package_versions(names: tuple[str, ...]) -> dict[str, str]:
    versions: dict[str, str] = {}
    for name in names:
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = "unavailable"
    return versions


def _positive_int(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _positive_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


if __name__ == "__main__":
    raise SystemExit(main())
