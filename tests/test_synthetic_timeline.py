import json
import sys
import tempfile
import unittest
from pathlib import Path
import importlib.util


SCRIPT = Path(__file__).parents[1] / "scripts" / "synthetic_full_night.py"
SPEC = importlib.util.spec_from_file_location("synthetic_full_night", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules["synthetic_full_night"] = MODULE
SPEC.loader.exec_module(MODULE)


class SyntheticTimelineTests(unittest.TestCase):
    def test_fast_generation_uses_modeled_wall_clock_duration(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            result = MODULE.run_synthetic_full_night(
                output_dir=Path(raw_dir),
                session_id="timeline-smoke",
                scenario="clean-adult-night",
                duration_s=120,
                drain_interval_s=30,
                export_edf=False,
            )
            self.assertEqual(result.status, "finished")
            metadata = json.loads((result.session_dir / "metadata.json").read_text())
            self.assertEqual(metadata["actual_duration_s"], 120.0)
            self.assertIn("generation_completed_at_iso", metadata["synthetic"])
            started = MODULE.datetime.fromisoformat(metadata["started_at_iso"].replace("Z", "+00:00"))
            stopped = MODULE.datetime.fromisoformat(metadata["stopped_at_iso"].replace("Z", "+00:00"))
            self.assertAlmostEqual((stopped - started).total_seconds(), 120.0, places=2)

            store = MODULE.LabStore(Path(raw_dir))
            session = store.get_session("timeline-smoke")
            self.assertIsNotNone(session)
            self.assertLessEqual(float(session["actual_duration_s"]), 120.0)
            night = store.list_sessions_with_logical_nights()["nights"][0]
            self.assertLessEqual(float(night["coverage_fraction"]), 1.0)


if __name__ == "__main__":
    unittest.main()
