"""Results-summary contract for the phone viewer, snapshot export, and night summary route."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from muse_sleep_lab.results_summary import SCHEMA_VERSION, build_night_results_summary, build_snapshot
from muse_sleep_lab.night_report import N3_CAVEAT
from muse_sleep_lab.server import LabHTTPServer, LabRuntime, LiveHub
from muse_sleep_lab.storage import LabStore


def _row(onset_s: float, stage: str, confidence: float | None = 0.9) -> dict:
    return {"part_session_id": "part", "onset_s": onset_s, "duration_s": 30.0, "covered_duration_s": 30.0, "stage": stage, "confidence": confidence}


def _write_night(night_dir: Path, rows: list[dict], *, wall_s: float, started_at: str = "2026-10-29T23:00:00+00:00", whole_night: bool = True, part_ids: list[str] | None = None) -> Path:
    night_dir.mkdir(parents=True, exist_ok=True)
    (night_dir / "metadata.json").write_text(json.dumps({"session_id": night_dir.name, "board": "muse-s"}), encoding="utf-8")
    analysis = {
        "night_id": night_dir.name,
        "night_started_at": started_at,
        "night_stopped_at": None,
        "part_session_ids": part_ids or [night_dir.name],
        "hypnogram": rows,
        "summary": {"wall_duration_s": wall_s, "captured_duration_s": 30.0 * len(rows), "part_count": 1, "uncertain_epoch_count": 0},
        "source_session_dir": str(night_dir),
    }
    if whole_night:
        analysis["whole_night_scoring"] = {
            "status": "done",
            "scorer": "yasa_baseline",
            "scorer_version": "0.7.0",
            "input": {"eeg_derivation": "AF8-TP9", "eog_derivation": None, "reference": "contralateral temporal electrode", "channel_artifact_epoch_fraction": {"AF8": 0.02, "TP9": 0.2}},
            "errors": [],
        }
    (night_dir / "night_analysis.json").write_text(json.dumps(analysis), encoding="utf-8")
    return night_dir


class ResultsSummaryTests(unittest.TestCase):
    def test_hypnogram_keeps_gaps_and_unscored_time_on_wall_clock(self) -> None:
        # Compressing gaps or counting artifact as a stage would misstate the
        # night; every slot must sit at its real wall-clock position.
        rows = [_row(0, "WAKE"), _row(30, "N1"), _row(60, "ART", None), _row(90.4, "N2"), _row(210, "R"), _row(240, "WAKE"), _row(270, "N3")]
        with tempfile.TemporaryDirectory() as tmp:
            summary = build_night_results_summary(_write_night(Path(tmp) / "night", rows, wall_s=300))

        self.assertEqual(summary["schema_version"], SCHEMA_VERSION)
        self.assertEqual(summary["hypnogram"]["stages"], ["W", "N1", "?", "N2", "-", "-", "-", "REM", "W", "N3"])
        self.assertIsNone(summary["hypnogram"]["confidence"][2])
        metrics = summary["metrics"]
        self.assertEqual(metrics["stage_minutes"], {"W": 1.0, "N1": 0.5, "N2": 0.5, "N3": 0.5, "REM": 0.5})
        self.assertEqual(metrics["total_sleep_min"], 2.0)
        self.assertEqual(metrics["not_recorded_min"], 1.5)
        self.assertEqual(metrics["unscored_min"], 0.5)
        self.assertEqual(metrics["sleep_onset_latency_min"], 0.5)
        self.assertEqual(metrics["waso_min"], 0.5)
        self.assertEqual(metrics["unknown_after_onset_min"], 2.0)
        self.assertEqual(metrics["stage_latency_min"], {"N3": 4.0, "REM": 3.0})
        self.assertEqual(summary["scorer"]["eeg_derivation"], "AF8-TP9")

    def test_short_dropout_does_not_open_a_false_gap_and_overlaps_are_reported(self) -> None:
        # Rows after a 1-2 second dropout start just past a slot boundary;
        # rounding down would invent 30 s of missing time and hide latency.
        rows = [_row(1, "WAKE"), _row(31.5, "N1"), _row(61, "N2"), _row(75, "N2"), _row(91, "N2")]
        with tempfile.TemporaryDirectory() as tmp:
            summary = build_night_results_summary(_write_night(Path(tmp) / "night", rows, wall_s=120))

        self.assertEqual(summary["hypnogram"]["stages"], ["W", "N1", "N2", "N2"])
        self.assertEqual(summary["metrics"]["sleep_onset_latency_min"], 0.5)
        self.assertEqual(summary["metrics"]["recorded_min"], 2.0)
        self.assertIn("1 epochs could not be placed on the night timeline and are not shown.", summary["caveats"])

    def test_latency_is_unknown_when_time_before_sleep_was_not_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            summary = build_night_results_summary(_write_night(Path(tmp) / "night", [_row(60, "N2")], wall_s=90))

        self.assertEqual(summary["hypnogram"]["stages"], ["-", "-", "N2"])
        self.assertIsNone(summary["metrics"]["sleep_onset_latency_min"])

    def test_summary_has_no_local_paths(self) -> None:
        # The summary leaves the Mac in a snapshot; it must not reveal the
        # local folder layout.
        with tempfile.TemporaryDirectory() as tmp:
            summary = build_night_results_summary(_write_night(Path(tmp) / "night", [_row(0, "N2")], wall_s=30))

        self.assertNotIn(tmp, json.dumps(summary))
        self.assertIn(N3_CAVEAT, summary["caveats"])
        self.assertIsNone(summary["validation"])

    def test_night_without_whole_night_staging_must_be_reanalyzed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            night_dir = _write_night(Path(tmp) / "night", [_row(0, "N2")], wall_s=30, whole_night=False)
            with self.assertRaisesRegex(ValueError, "re-run night analysis"):
                build_night_results_summary(night_dir)

    def test_user_disputed_night_carries_validation_and_caveat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            night_dir = _write_night(Path(tmp) / "night", [_row(0, "N2")], wall_s=30)
            analysis = json.loads((night_dir / "night_analysis.json").read_text(encoding="utf-8"))
            analysis["stage_validation"] = {"status": "user_disputed", "reason": "I was awake"}
            (night_dir / "night_analysis.json").write_text(json.dumps(analysis), encoding="utf-8")
            summary = build_night_results_summary(night_dir)

        self.assertEqual(summary["validation"], {"status": "user_disputed", "reason": "I was awake"})
        self.assertIn("You marked this night's staging as unreliable: I was awake", summary["caveats"])

    def test_low_confidence_count_uses_unrounded_confidence(self) -> None:
        # 0.496 rounds to 0.5 for storage but is below the threshold.
        with tempfile.TemporaryDirectory() as tmp:
            summary = build_night_results_summary(_write_night(Path(tmp) / "night", [_row(0, "N2", 0.496), _row(30, "N2", 0.9)], wall_s=60))

        self.assertEqual(summary["confidence"]["low_confidence_epochs"], 1)
        self.assertEqual(summary["hypnogram"]["confidence"][0], 0.5)

    def test_caveat_counts_real_exclusions_not_startup_fragments(self) -> None:
        # Restarts leave many sub-epoch startup fragments; calling those
        # "left out" would make a healthy night look broken.
        with tempfile.TemporaryDirectory() as tmp:
            night_dir = _write_night(Path(tmp) / "night", [_row(0, "N2")], wall_s=30)
            analysis = json.loads((night_dir / "night_analysis.json").read_text(encoding="utf-8"))
            analysis["whole_night_scoring"]["errors"] = [
                {"part_session_id": "a", "reason": "shorter_than_epoch"},
                {"part_session_id": "b", "reason": "shorter_than_epoch"},
                {"part_session_id": "c", "reason": "mismatched_input"},
            ]
            (night_dir / "night_analysis.json").write_text(json.dumps(analysis), encoding="utf-8")
            summary = build_night_results_summary(night_dir)

        self.assertIn("1 recording parts were left out of staging.", summary["caveats"])

    def test_snapshot_orders_nights_and_skips_unanalyzed_or_unstaged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            older = _write_night(root / "older", [_row(0, "N2")], wall_s=30, started_at="2026-10-28T23:00:00+00:00")
            newer = _write_night(root / "newer", [_row(0, "N3")], wall_s=30, started_at="2026-10-29T23:00:00+00:00")
            artifact_only = _write_night(root / "artifact-only", [_row(0, "ART", None)], wall_s=30)
            (root / "unanalyzed").mkdir()
            legacy = _write_night(root / "legacy", [_row(0, "N2")], wall_s=30, whole_night=False)
            snapshot = build_snapshot([older, newer, artifact_only, root / "unanalyzed", legacy])

        self.assertEqual(snapshot["snapshot_type"], "sleep_results_snapshot")
        self.assertEqual([item["night"]["id"] for item in snapshot["summaries"]], ["newer", "older"])
        self.assertEqual(snapshot["skipped"], ["legacy"])

    def test_night_summary_route_refuses_unanalyzed_stale_and_unauthenticated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            root = store.base_dir
            for session_id in ("analyzed", "stale", "unanalyzed", "legacy"):
                store.create_session(
                    session_id=session_id, label=session_id, board="muse-s", board_id=None, preset=None,
                    output_dir=root / session_id, requested_duration_s=60.0, started_at="2026-10-29T23:00:00+00:00", status="finished",
                )
            _write_night(root / "analyzed", [_row(0, "N2")], wall_s=30)
            _write_night(root / "stale", [_row(0, "N2")], wall_s=30, part_ids=["stale", "removed-part"])
            _write_night(root / "legacy", [_row(0, "N2")], wall_s=30, whole_night=False)
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime, local_token="test-token")
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            auth = {"X-Muse-Sleep-Lab-Token": "test-token"}
            codes: dict[str, int] = {}
            try:
                with urlopen(Request(f"{base_url}/api/nights/analyzed/summary", headers=auth), timeout=10) as response:
                    body = json.loads(response.read().decode("utf-8"))
                for night_id, headers in (("stale", auth), ("legacy", auth), ("unanalyzed", auth), ("analyzed", {})):
                    with self.assertRaises(HTTPError) as error:
                        urlopen(Request(f"{base_url}/api/nights/{night_id}/summary", headers=headers), timeout=10)
                    codes[night_id if headers else "no-token"] = error.exception.code
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        self.assertEqual(body["summary"]["hypnogram"]["stages"], ["N2"])
        self.assertEqual(codes, {"stale": 409, "legacy": 409, "unanalyzed": 404, "no-token": 401})


if __name__ == "__main__":
    unittest.main()
