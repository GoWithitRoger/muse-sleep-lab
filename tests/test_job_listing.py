"""Job listing: what the Lab Center polls every few seconds."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from threading import Thread
from urllib.request import Request, urlopen

from muse_sleep_lab.server import LabHTTPServer, LabRuntime, LiveHub, _night_job_result
from muse_sleep_lab.storage import LabStore


class JobListingTests(unittest.TestCase):
    def test_disputed_night_reaches_the_jobs_api(self) -> None:
        # The Lab Center's "Sleep staging unreliable" banner reads this field;
        # it was previously buried in an unprojected result and never shown.
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            store.create_session(
                session_id="night", label="night", board="muse-s", board_id=None, preset=None,
                output_dir=store.base_dir / "night", requested_duration_s=60.0, started_at="2026-10-29T23:00:00+00:00", status="finished",
            )
            store.upsert_job(
                job_id="night:night-analysis", session_id="night", kind="analysis", lane="analysis",
                title="Full-night analysis", status="done", progress=1,
                result={"night_id": "night", "stage_validation": {"status": "user_disputed", "reason": "overestimates waking"}},
            )
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime, local_token="t")
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                request = Request(f"http://127.0.0.1:{server.server_address[1]}/api/jobs", headers={"X-Muse-Sleep-Lab-Token": "t"})
                with urlopen(request, timeout=10) as response:
                    jobs = json.loads(response.read().decode("utf-8"))["jobs"]
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        self.assertEqual(jobs[0]["stageValidation"]["status"], "user_disputed")

    def test_night_job_keeps_pointers_not_the_analysis(self) -> None:
        # Storing the full night result made every poll decode megabytes.
        result = {
            "night_id": "night",
            "status": "partial",
            "outputs": {"night_analysis_json": "night/night_analysis.json"},
            "hypnogram": [{"onset_s": index * 30.0, "stage": "N2"} for index in range(960)],
            "parts": [{"session_id": f"p{index}"} for index in range(50)],
            "summary": {"hypnogram_epoch_count": 960, "captured_duration_s": 28800.0, "scored_duration_s": 27000.0},
            "whole_night_scoring": {"status": "done", "input": {"eeg_derivation": "AF8-TP9"}},
            "stage_validation": {"status": "user_disputed"},
        }
        compact = _night_job_result(result)

        self.assertNotIn("hypnogram", compact)
        self.assertNotIn("parts", compact)
        self.assertEqual(compact["whole_night_status"], "done")
        self.assertEqual(compact["stage_validation"], {"status": "user_disputed"})
        self.assertLess(len(json.dumps(compact)), 1000)


if __name__ == "__main__":
    unittest.main()
