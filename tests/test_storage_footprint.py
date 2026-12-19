"""Per-night storage footprint: compressed derived CSVs and snapshot pruning.

Each test proves a size reduction did not break a consumer: capture repair,
final assembly, night analysis, cached rebuild, and report serving.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from threading import Thread
from unittest import mock
from urllib.request import Request, urlopen

import numpy as np
from brainflow.data_filter import DataFilter

import muse_sleep_lab.night_analysis as night_analysis_module
from muse_sleep_lab.capture_materialization import (
    PARTIAL_ANALYSIS_DIR,
    CaptureMaterialization,
    SNAPSHOT_PRUNE_RECORD,
    assemble_brainflow_csv,
    prune_superseded_snapshots,
    read_brainflow_file,
    write_compressed_brainflow_csv,
)
from muse_sleep_lab.night_analysis import reaggregate_cached_night_analysis, run_night_analysis
from muse_sleep_lab.recording import assemble_session_artifacts_from_segments
from muse_sleep_lab.server import (
    LabHTTPServer,
    LabRuntime,
    LiveHub,
    _is_structurally_valid_brainflow_csv,
    _session_needs_startup_segment_repair,
)
from muse_sleep_lab.storage import LabStore
from scripts.synthetic_full_night import run_synthetic_full_night

SESSION_ID = "20260909-000000-sleep-footprint"
STREAMS = ("brainflow_eeg.csv", "brainflow_imu.csv", "brainflow_ancillary.csv")
_FIXTURE: Path | None = None
_FIXTURE_TMP: tempfile.TemporaryDirectory[str] | None = None


def setUpModule() -> None:
    # One synthetic capture is long enough for whole-night YASA staging and is
    # copied per test; the catalog stores root-relative paths, so copies work.
    global _FIXTURE, _FIXTURE_TMP
    _FIXTURE_TMP = tempfile.TemporaryDirectory()
    _FIXTURE = Path(_FIXTURE_TMP.name) / "recordings"
    result = run_synthetic_full_night(output_dir=_FIXTURE, session_id=SESSION_ID, scenario="clean-adult-night", duration_s=20 * 60)
    assert result.status == "finished", result.error


def tearDownModule() -> None:
    if _FIXTURE_TMP is not None:
        _FIXTURE_TMP.cleanup()


def _copy_fixture(tmp: str) -> tuple[LabStore, Path]:
    assert _FIXTURE is not None
    root = Path(tmp).resolve() / "recordings"
    shutil.copytree(_FIXTURE, root)
    return LabStore(root), root / SESSION_ID


def _night_id(store: LabStore) -> str:
    return str(store.list_logical_nights()[0]["id"])


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _cookie(base_url: str) -> str:
    with urlopen(f"{base_url}/", timeout=10) as response:
        return (response.headers.get("Set-Cookie") or "").split(";", 1)[0]


class CompressedCaptureArtifactTests(unittest.TestCase):
    def test_compressed_reader_returns_exactly_what_brainflow_reads_from_plain_text(self) -> None:
        # Analysis must see identical samples whichever encoding is on disk; a
        # lossy float parse would silently shift timestamps and microvolts.
        rng = np.random.default_rng(3)
        data = np.vstack([np.arange(3000.0), rng.normal(0, 80, (4, 3000)), 1.7889e9 + np.arange(3000) / 256])
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "brainflow_eeg.csv"
            DataFilter.write_file(data, str(plain), "w")
            expected = DataFilter.read_file(str(plain))
            self.assertTrue(write_compressed_brainflow_csv(data, Path(tmp) / "brainflow_eeg.csv.gz"))
            actual = read_brainflow_file(Path(tmp) / "brainflow_eeg.csv.gz")
        np.testing.assert_array_equal(actual, expected)

    def test_final_assembly_stores_only_compressed_csvs_with_all_segment_samples(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store, session_dir = _copy_fixture(tmp)
            metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
            eeg = read_brainflow_file(session_dir / "brainflow_eeg.csv.gz")
            plain_left = [name for name in STREAMS if (session_dir / name).exists()]
            segment_samples = sum(
                DataFilter.read_file(str(path)).shape[1]
                for path in sorted((session_dir / "segments" / "default").glob("*.csv"))
            )
        self.assertEqual(plain_left, [])
        self.assertEqual(metadata["files"]["brainflow_eeg_csv"], "brainflow_eeg.csv.gz")
        self.assertEqual(eeg.shape[1], metadata["data_summary"]["default"]["sample_count"])
        self.assertEqual(eeg.shape[1], segment_samples)

    def test_a_plain_final_csv_is_rejected_and_repair_rebuilds_the_compressed_one(self) -> None:
        # Plain assembled CSVs were migrated once; one appearing now must not
        # count as a finished capture or be read as one.
        with tempfile.TemporaryDirectory() as tmp:
            store, session_dir = _copy_fixture(tmp)
            compressed = session_dir / "brainflow_eeg.csv.gz"
            expected = read_brainflow_file(compressed)
            plain = session_dir / "brainflow_eeg.csv"
            plain.write_bytes(gzip.decompress(compressed.read_bytes()))
            compressed.unlink()
            session = store.get_session(SESSION_ID)
            needs_repair = _session_needs_startup_segment_repair(session)
            with self.assertRaises(ValueError):
                read_brainflow_file(plain)
            with self.assertRaises(ValueError):
                assemble_brainflow_csv([], plain, {}, "plain")
            result = assemble_session_artifacts_from_segments(store, SESSION_ID, reason="rebuild")
            rebuilt = read_brainflow_file(compressed)
        self.assertTrue(needs_repair)
        self.assertEqual(result["files"]["brainflow_eeg_csv"], "brainflow_eeg.csv.gz")
        np.testing.assert_array_equal(rebuilt, expected)

    def test_structural_check_accepts_compressed_envelope_and_rejects_damage(self) -> None:
        # Startup repair and the repair button trust this check; a corrupt
        # compressed final CSV must look broken, not finished.
        with tempfile.TemporaryDirectory() as tmp:
            store, session_dir = _copy_fixture(tmp)
            final = session_dir / "brainflow_eeg.csv.gz"
            valid = _is_structurally_valid_brainflow_csv(final, session_dir)
            original = final.read_bytes()
            final.write_bytes(original[: len(original) // 2])
            truncated = _is_structurally_valid_brainflow_csv(final, session_dir)
            final.write_bytes(gzip.compress(b"not a BrainFlow CSV\n"))
            malformed = _is_structurally_valid_brainflow_csv(final, session_dir)
            final.write_bytes(b"\x1f\x8b garbage")
            garbage = _is_structurally_valid_brainflow_csv(final, session_dir)
        self.assertTrue(valid)
        self.assertFalse(truncated)
        self.assertFalse(malformed)
        self.assertFalse(garbage)


class SnapshotPruningTests(unittest.TestCase):
    def test_rerunning_night_analysis_prunes_only_raw_copies_of_the_superseded_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store, session_dir = _copy_fixture(tmp)
            night_id = _night_id(store)
            first = run_night_analysis(store, night_id, eeg="AF8")
            second = run_night_analysis(store, night_id, eeg="AF8")
            old = Path(first["parts"][0]["analysis_session_dir"])
            current = Path(second["parts"][0]["analysis_session_dir"])
            old_files = sorted(path.name for path in old.iterdir())
            current_files = sorted(path.name for path in current.iterdir())
            shares_root_inode = (current / "brainflow_eeg.csv.gz").stat().st_ino == (session_dir / "brainflow_eeg.csv.gz").stat().st_ino
            record = json.loads((old / SNAPSHOT_PRUNE_RECORD).read_text(encoding="utf-8"))
            segments_intact = len(list((session_dir / "segments" / "default").glob("*.csv")))
            analysis_file = Path(second["outputs"]["night_analysis_json"])
            rebuilt = reaggregate_cached_night_analysis(analysis_file, store)
            # The synthetic runner does not catalog its CSVs; reconciliation
            # must find the compressed names on its own.
            store.reconcile_session_catalog(SESSION_ID)

            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                cookie = _cookie(base_url)
                with urlopen(Request(f"{base_url}/api/nights/{night_id}/report", headers={"Cookie": cookie}), timeout=10) as response:
                    report_status = response.status
                    report = response.read().decode("utf-8")
                with urlopen(Request(f"{base_url}/api/sessions/{SESSION_ID}", headers={"Cookie": cookie}), timeout=10) as response:
                    detail = json.loads(response.read().decode("utf-8"))["session"]
                eeg_artifact = next(item for item in detail["artifacts"] if item["kind"] == "brainflow_eeg_csv")
                with urlopen(Request(f"{base_url}{eeg_artifact['downloadUrl']}", headers={"Cookie": cookie}), timeout=10) as response:
                    downloaded = response.read()
                    content_type = response.headers["Content-Type"]
                stored_eeg = (session_dir / "brainflow_eeg.csv.gz").read_bytes()
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        self.assertEqual(first["status"], "done")
        self.assertEqual(second["status"], "done")
        self.assertEqual(second["whole_night_scoring"]["status"], "done")
        self.assertNotEqual(old, current)
        for name in ("brainflow_eeg.csv.gz", "eeg.edf"):
            self.assertNotIn(name, old_files)
            self.assertIn(name, current_files)
        self.assertNotIn("brainflow_imu.csv.gz", current_files)
        self.assertNotIn("brainflow_ancillary.csv.gz", current_files)
        # Identical bytes are hard-linked to the root copy, not stored twice.
        self.assertTrue(shares_root_inode)
        self.assertIn("metadata.json", old_files)
        self.assertEqual(record["superseded_by"], current.name)
        self.assertGreater(second["snapshot_pruning"]["freed_bytes"], 0)
        self.assertEqual(first["snapshot_pruning"]["freed_bytes"], 0)
        self.assertEqual(segments_intact, 40)
        self.assertEqual(rebuilt["hypnogram"], second["hypnogram"])
        self.assertEqual(report_status, 200)
        self.assertIn("<html", report.lower())
        self.assertEqual(downloaded, stored_eeg)
        self.assertEqual(content_type, "application/gzip")

    def test_pruning_never_touches_a_newer_snapshot_that_may_still_be_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "part"
            root = source / PARTIAL_ANALYSIS_DIR
            names = {
                age: f"2026-09-0{day}T000000.000000Z0000-night-n-part-0000000{day}"
                for age, day in (("older", 1), ("current", 2), ("newer", 3))
            }
            for name in names.values():
                (root / name).mkdir(parents=True)
                (root / name / "eeg.edf").write_bytes(b"edf")
                (root / name / "brainflow_imu.csv.gz").write_bytes(b"imu")
                (root / name / "hypnogram.csv").write_text("stage\n", encoding="utf-8")
            pruned = prune_superseded_snapshots(source, current=root / names["current"], run_prefix="night-n-part-")
            remaining = {age: (root / name / "eeg.edf").exists() for age, name in names.items()}
            old_imu_pruned = not (root / names["older"] / "brainflow_imu.csv.gz").exists()
            older_results_kept = (root / names["older"] / "hypnogram.csv").exists()
        self.assertEqual([item["snapshot"] for item in pruned], [names["older"]])
        self.assertEqual(remaining, {"older": False, "current": True, "newer": True})
        self.assertTrue(older_results_kept)
        self.assertTrue(old_imu_pruned)

    def test_an_overlapping_run_of_the_same_night_fails_instead_of_pruning_the_running_one(self) -> None:
        # A server run and a CLI run of one night must not interleave: the
        # later one would prune the running one's EDF and overwrite its result.
        with tempfile.TemporaryDirectory() as tmp:
            store, _ = _copy_fixture(tmp)
            night_id = _night_id(store)
            real_materialize = night_analysis_module.materialize_capture_for_analysis
            overlapping: list[BaseException] = []

            started: list[bool] = []

            def materialize_then_overlap(*args: object, **kwargs: object) -> CaptureMaterialization:
                snapshot = real_materialize(*args, **kwargs)
                if not started:
                    started.append(True)
                    try:
                        run_night_analysis(store, night_id, eeg="AF8")
                    except RuntimeError as exc:
                        overlapping.append(exc)
                return snapshot

            with mock.patch.object(night_analysis_module, "materialize_capture_for_analysis", side_effect=materialize_then_overlap):
                first = run_night_analysis(store, night_id, eeg="AF8")
            snapshot = Path(first["parts"][0]["analysis_session_dir"])
            snapshot_count = len(list(snapshot.parent.iterdir()))
            edf_kept = (snapshot / "eeg.edf").is_file()
            after = run_night_analysis(store, night_id, eeg="AF8")
        self.assertEqual(len(overlapping), 1)
        self.assertIn("already running", str(overlapping[0]))
        self.assertEqual(first["status"], "done")
        self.assertEqual(snapshot_count, 1)
        self.assertTrue(edf_kept)
        self.assertEqual(after["status"], "done")

    def test_a_failed_unlink_still_records_what_was_already_pruned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "part"
            root = source / PARTIAL_ANALYSIS_DIR
            older = root / "2026-09-01T000000.000000Z0000-night-n-part-00000001"
            current = root / "2026-09-02T000000.000000Z0000-night-n-part-00000002"
            for snapshot in (older, current):
                snapshot.mkdir(parents=True)
                for name in ("brainflow_eeg.csv.gz", "eeg.edf"):
                    (snapshot / name).write_bytes(b"x")
            real_unlink = Path.unlink

            def fail_on_edf(path: Path, *args: object, **kwargs: object) -> None:
                if path.name == "eeg.edf":
                    raise PermissionError("locked")
                real_unlink(path, *args, **kwargs)

            with mock.patch.object(Path, "unlink", fail_on_edf), self.assertRaises(PermissionError):
                prune_superseded_snapshots(source, current=current, run_prefix="night-n-part-")
            record = json.loads((older / SNAPSHOT_PRUNE_RECORD).read_text(encoding="utf-8"))
        self.assertEqual([item["name"] for item in record["removed"]], ["brainflow_eeg.csv.gz"])

    def test_a_failed_rerun_never_prunes_the_last_scored_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store, _ = _copy_fixture(tmp)
            night_id = _night_id(store)
            first = run_night_analysis(store, night_id, eeg="AF8")
            old = Path(first["parts"][0]["analysis_session_dir"])
            with mock.patch("muse_sleep_lab.night_analysis.stage_continuous_muse_eeg", side_effect=RuntimeError("scorer down")):
                second = run_night_analysis(store, night_id, eeg="AF8")
            old_has_edf = (old / "eeg.edf").is_file()
        self.assertNotEqual(second["parts"][0]["status"], "done")
        self.assertTrue(old_has_edf)
        self.assertEqual(second["snapshot_pruning"]["pruned"], [])


if __name__ == "__main__":
    unittest.main()
