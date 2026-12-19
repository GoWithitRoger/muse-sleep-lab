import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from scripts.prepare_aisleep_night import prepare


class AISleepNightInputTests(unittest.TestCase):
    def test_timestamp_and_quality_gaps_are_omitted_and_mapped(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "snapshot"
            source.mkdir()
            (source / "metadata.json").write_text(json.dumps({"channel_map": {"default": {"sampling_rate_hz": 100, "eeg_channels": [0, 1, 2, 3], "timestamp_channel": [4]}}}))
            analysis = root / "night.json"
            analysis.write_text(json.dumps({"night_id": "night", "night_started_at": "1970-01-01T00:00:00+00:00", "parts": [{"session_id": "part", "analysis_session_dir": str(source)}]}))
            data = np.random.default_rng(0).normal(0, 10, (5, 62 * 3000))
            data[2, 20 * 3000:21 * 3000] = 1.0  # flat epoch: lost contact
            data[4] = np.arange(data.shape[1]) / 100
            data[4, 10 * 3000 + 100:] += 1
            with patch("scripts.prepare_aisleep_night.read_brainflow_file", return_value=data), patch("scripts.prepare_aisleep_night.mne.io.RawArray") as raw:
                summary = prepare(analysis, root / "input", "AF8")
            mapping = json.loads((root / "input" / "epoch_map.json").read_text())
            self.assertEqual(summary["epochs"], 60)
            self.assertEqual([row["source_epoch"] for row in mapping["omitted_epochs"]], [10, 20])
            self.assertTrue(next(row for row in mapping["epochs"] if row["source_epoch"] == 11)["discontinuity_before"])
            self.assertEqual(raw.call_args.args[0].shape, (1, 60 * 3000))
