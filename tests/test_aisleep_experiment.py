from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

import numpy as np
from scipy import signal

from scripts.run_aisleep_experiment import _run_channel, _validate_paths, _verified_capture


class _FakeRaw:
    ch_names = ["AF8"]

    def __init__(self, values: np.ndarray) -> None:
        self.values = values

    def get_data(self, *, picks: list[str], units: str) -> np.ndarray:
        assert picks == ["AF8"]
        assert units == "uV"
        return self.values


class _FakeDataset:
    seen_input: np.ndarray | None = None

    def compute_sxx(self) -> None:
        return None

    def compute_psd(self) -> None:
        return None

    def sleep_stage(self) -> None:
        _FakeDataset.seen_input = self.x_signal.copy()
        self.label = np.arange(self.x_signal.shape[0], dtype=int) % 5


class AISleepExperimentTests(unittest.TestCase):
    def test_verified_capture_rejects_metadata_duration_fallback(self) -> None:
        with self.assertRaisesRegex(ValueError, "verified capture_summary"):
            _verified_capture({"actual_duration_s": 90})
        self.assertEqual(
            _verified_capture({"capture_summary": {"sample_count": 2560, "sampling_rate_hz": 256}}),
            {"sample_count": 2560, "sampling_rate_hz": 256.0, "duration_s": 10.0},
        )

    def test_channel_adapter_scales_upstream_input_and_excludes_partial_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "derived"
            output.mkdir()
            # 61 seconds at 256 Hz gives two complete 30-second epochs and a
            # one-second tail after resampling to 100 Hz.
            raw = _FakeRaw(np.ones((1, 61 * 256), dtype=float) * 25.0)
            result = _run_channel(
                raw,
                "AF8",
                verified={"sample_count": 61 * 256, "sampling_rate_hz": 256.0, "duration_s": 61.0},
                output_dir=output,
                DatasetCreate=_FakeDataset,
                np=np,
                signal=signal,
                seed=42,
            )
            self.assertEqual(result["epoch_count"], 2)
            self.assertEqual(result["scored_duration_s"], 60)
            self.assertEqual(result["trimmed_trailing_duration_s"], 1.0)
            self.assertIsNone(result["confidence"])
            self.assertAlmostEqual(float(np.median(_FakeDataset.seen_input)), 25.0 / 1e4, places=6)
            with Path(result["output_csv"]).open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["stage"], "Wake")
            self.assertNotIn("confidence", rows[0])

    def test_output_must_be_separate_from_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "snapshot"
            snapshot.mkdir()
            (snapshot / "eeg.edf").write_bytes(b"edf")
            (snapshot / "metadata.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "separate"):
                _validate_paths(snapshot, snapshot / "derived")


if __name__ == "__main__":
    unittest.main()
