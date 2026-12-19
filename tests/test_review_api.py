import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import mne
import numpy as np

from muse_sleep_lab.server import LabHTTPServer, LabRuntime, LiveHub
from muse_sleep_lab.storage import LabStore

SFREQ = 256
CHANNELS = ["TP9", "AF7", "AF8", "TP10"]


def _write_part(store: LabStore, session_id: str) -> Path:
    """A finished part whose capture has a 30 s gap and whose snapshot EDF steps from 10 uV to 50 uV."""

    directory = store.base_dir / session_id
    store.create_session(session_id=session_id, label="fixture", board="synthetic", board_id=-1, preset=None,
                         output_dir=directory, requested_duration_s=150, started_at="2026-01-01T00:00:00+00:00",
                         status="finished")
    (directory / "segments").mkdir(parents=True, exist_ok=True)
    rows = [
        {"complete": True, "stream_kind": "default", "segment_index": 0, "first_brainflow_timestamp": 1000.0, "sample_rate_hz": SFREQ, "sample_count": 60 * SFREQ},
        {"complete": True, "stream_kind": "default", "segment_index": 1, "first_brainflow_timestamp": 1090.0, "sample_rate_hz": SFREQ, "sample_count": 60 * SFREQ},
    ]
    (directory / "segments" / "segment_index.jsonl").write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    snapshot = directory / "partial_analysis" / "run1"
    snapshot.mkdir(parents=True)
    rng = np.random.default_rng(1)
    level = np.concatenate([np.full(60 * SFREQ, 10.0), np.full(60 * SFREQ, 50.0)])
    data = (level + rng.normal(0, 1, (4, level.size))) * 1e-6
    raw = mne.io.RawArray(data, mne.create_info(CHANNELS, SFREQ, "eeg"), verbose=False)
    raw.export(str(snapshot / "eeg.edf"), fmt="edf", overwrite=True, verbose=False)
    return snapshot


def _write_analysis(store: LabStore, session_id: str, snapshot: Path, *, whole_night_status: str = "done") -> None:
    hypnogram = [
        {"part_session_id": session_id, "onset_s": 0.0, "duration_s": 30.0, "stage": "N2", "confidence": 0.9, "uncertain": False, "wall_spans": [{"onset_s": 0.0, "duration_s": 30.0}]},
        {"part_session_id": session_id, "onset_s": 30.0, "duration_s": 30.0, "stage": "N2", "confidence": 0.8, "uncertain": False, "wall_spans": [{"onset_s": 30.0, "duration_s": 30.0}]},
        {"part_session_id": session_id, "onset_s": 90.0, "duration_s": 30.0, "stage": "REM", "confidence": 0.3, "uncertain": False, "wall_spans": [{"onset_s": 90.0, "duration_s": 30.0}]},
        {"part_session_id": session_id, "onset_s": 120.0, "duration_s": 30.0, "stage": "ART", "confidence": None, "uncertain": False, "wall_spans": [{"onset_s": 120.0, "duration_s": 30.0}]},
    ]
    analysis = {
        "analysis": "night_analysis",
        "night_id": session_id,
        "part_session_ids": [session_id],
        "hypnogram": hypnogram,
        "whole_night_scoring": {"status": whole_night_status, "scorer": "yasa_baseline", "scorer_version": "test", "input": {"eeg_derivation": "AF8-TP9"}},
        "parts": [{
            "session_id": session_id,
            "status": "done",
            "source_session_dir": str(store.base_dir / session_id),
            "analysis_session_dir": str(snapshot),
            "part_offset_s": 0.0,
        }],
    }
    (store.base_dir / session_id / "night_analysis.json").write_text(json.dumps(analysis), encoding="utf-8")


class NightEpochReviewApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = LabStore(Path(self.tmp.name))
        hub = LiveHub()
        self.runtime = LabRuntime(self.store, hub)
        self.server = LabHTTPServer(("127.0.0.1", 0), self.store, hub, self.runtime, local_token="review-test-token")
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (self.runtime.stop_all_recorders(timeout_s=2), self.server.shutdown(), self.server.server_close(), thread.join(timeout=2)))
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/api/nights"
        self.headers = {"X-Muse-Sleep-Lab-Token": "review-test-token", "Content-Type": "application/json"}

    def _get(self, path: str):
        return urlopen(Request(self.base + path, headers=self.headers), timeout=10)

    def _error(self, path: str, **kwargs) -> tuple[int, str]:
        with self.assertRaises(HTTPError) as caught:
            urlopen(Request(self.base + path, headers=self.headers, **kwargs), timeout=10)
        return caught.exception.code, json.loads(caught.exception.read())["error"]

    def test_epoch_review_reads_trace_from_the_part_that_covers_the_epoch(self) -> None:
        snapshot = _write_part(self.store, "night-1")
        _write_analysis(self.store, "night-1", snapshot)
        with self.assertRaises(HTTPError) as unauthorized:
            urlopen(self.base + "/night-1/epoch-review", timeout=10)
        self.assertEqual(unauthorized.exception.code, 401)

        with self._get("/night-1/epoch-review?epoch=2&channel=AF7") as response:
            data = json.load(response)
        review = data["review"]
        self.assertEqual(review["epoch_count"], 4)
        self.assertEqual((review["epoch"]["stage"], review["epoch"]["onset_s"]), ("REM", 90.0))
        self.assertEqual(review["flagged_indices"], [2, 3])
        # Wall time 90 s sits after the 30 s gap, so the EDF offset is 60 s: the 50 uV half of the trace.
        self.assertEqual(review["waveform"]["status"], "ok")
        self.assertAlmostEqual(float(np.mean(review["waveform"]["samples"])), 50.0, delta=1.0)
        with self._get("/night-1/epoch-review?epoch=0&channel=AF7") as response:
            self.assertAlmostEqual(float(np.mean(json.load(response)["review"]["waveform"]["samples"])), 10.0, delta=1.0)
        self.assertNotIn(self.tmp.name, json.dumps(data))

        self.assertFalse(review["waveform"]["spans_capture_gap"])
        self.assertEqual(self._error("/night-1/epoch-review?epoch=4&channel=AF7")[0], 400)
        code, message = self._error("/night-1/epoch-review?epoch=0")
        self.assertEqual(code, 400)
        self.assertIn("required", message)
        self.assertEqual(self._error("/night-1/epoch-review?epoch=0&channel=Cz")[0], 400)

    def test_review_notes_are_kept_per_night_with_revisions(self) -> None:
        _write_analysis(self.store, "night-1", _write_part(self.store, "night-1"))
        payload = json.dumps({"epoch_index": 1, "revision": 0, "text": "restless"}).encode()
        with urlopen(Request(self.base + "/night-1/review-notes", data=payload, headers=self.headers), timeout=10) as response:
            self.assertEqual(json.load(response)["annotations"]["revision"], 1)
        self.assertEqual(self._error("/night-1/review-notes", data=payload)[0], 409)
        with self._get("/night-1/epoch-review?epoch=1&channel=AF7") as response:
            self.assertEqual(json.load(response)["annotations"]["entries"][0]["text"], "restless")

    def test_missing_or_failed_whole_night_staging_says_to_run_night_analysis(self) -> None:
        self.assertEqual(self._error("/unknown-night/epoch-review")[0], 404)
        snapshot = _write_part(self.store, "night-1")
        code, message = self._error("/night-1/epoch-review")
        self.assertEqual(code, 404)
        self.assertIn("Run night analysis", message)
        _write_analysis(self.store, "night-1", snapshot, whole_night_status="failed")
        code, message = self._error("/night-1/epoch-review?epoch=0&channel=AF7")
        self.assertEqual(code, 409)
        self.assertIn("re-run night analysis", message.lower())

    def test_epoch_across_a_capture_gap_shows_the_joined_scored_input_and_says_so(self) -> None:
        snapshot = _write_part(self.store, "night-1")
        _write_analysis(self.store, "night-1", snapshot)
        path = self.store.base_dir / "night-1" / "night_analysis.json"
        analysis = json.loads(path.read_text(encoding="utf-8"))
        # Wall 45-60 s and 90-105 s: the last 15 s before the gap and the first 15 s after it.
        analysis["hypnogram"] = [{"part_session_id": "night-1", "onset_s": 45.0, "duration_s": 30.0, "stage": "N1", "confidence": 0.6, "uncertain": True,
                                  "wall_spans": [{"onset_s": 45.0, "duration_s": 15.0}, {"onset_s": 90.0, "duration_s": 15.0}]}]
        path.write_text(json.dumps(analysis), encoding="utf-8")
        with self._get("/night-1/epoch-review?epoch=0&channel=AF7") as response:
            waveform = json.load(response)["review"]["waveform"]
        self.assertTrue(waveform["spans_capture_gap"])
        self.assertAlmostEqual(float(np.mean(waveform["samples"])), 30.0, delta=1.5)

    def test_unreadable_analysis_is_named_as_such(self) -> None:
        _write_part(self.store, "night-1")
        (self.store.base_dir / "night-1" / "night_analysis.json").write_text("{not json", encoding="utf-8")
        code, message = self._error("/night-1/epoch-review?epoch=0&channel=AF7")
        self.assertEqual(code, 409)
        self.assertIn("unreadable", message)


if __name__ == "__main__":
    unittest.main()
