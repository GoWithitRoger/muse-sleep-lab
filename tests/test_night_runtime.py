import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from muse_sleep_lab.server import LabRuntime, LiveHub
from muse_sleep_lab.storage import LabStore


class NightRuntimeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = LabStore(temp.name)
        self.store.create_session(session_id="night", label="sleep", board="muse-s",
                                  board_id=39, preset="p61", output_dir=Path(temp.name) / "night",
                                  requested_duration_s=None, started_at="2026-09-09T03:00:00+00:00", status="failed")
        self.runtime = LabRuntime(self.store, LiveHub())

    def test_failed_part_can_queue_night_analysis_and_duplicate_is_deduplicated(self):
        with patch.object(self.runtime, "_start_tracked_job_thread") as start:
            result = self.runtime.analyze_night("night", {})
            self.assertEqual(result["status"], "queued")
            self.assertEqual(start.call_args.args[1][1], "auto")
            self.runtime._active_job_ids.add(result["job_id"])
            self.assertEqual(self.runtime.analyze_night("night", {})["status"], "running")
            self.assertEqual(start.call_count, 1)

    def test_pending_reconnect_cannot_be_analyzed_as_finished_night(self):
        self.runtime._retry_events["night"] = threading.Event()
        with self.assertRaisesRegex(ValueError, "End the night"):
            self.runtime.analyze_night("night", {})

    def test_analysis_exception_is_saved_as_failed_job(self):
        with patch("muse_sleep_lab.night_analysis.run_night_analysis", side_effect=ValueError("invalid capture")):
            self.runtime._night_analysis_worker("night", "auto", "night:night-analysis")
        job = next(job for job in self.store.list_jobs() if job["id"] == "night:night-analysis")
        self.assertEqual(job["status"], "failed")
        self.assertIn("invalid capture", job["error"])
