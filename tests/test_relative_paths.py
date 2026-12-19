from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from threading import Thread
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

import mne
import numpy as np

from muse_sleep_lab import scoring
from muse_sleep_lab.capture_materialization import CaptureMaterialization
from muse_sleep_lab.night_analysis import reaggregate_cached_night_analysis, run_night_analysis
import muse_sleep_lab.path_migration as path_migration
from muse_sleep_lab.path_migration import BACKUP_DIR_NAME, MIGRATION_ATTEMPT_META_KEY, MIGRATION_META_KEY, apply_path_migration
from muse_sleep_lab.paths import relativize_tree, resolve_catalog_output, resolve_path_fields, resolve_stored_path, stored_path
from muse_sleep_lab.session_export import SessionExportRequest, export_session
from muse_sleep_lab.server import LabHTTPServer, LabRuntime, LiveHub
from muse_sleep_lab.storage import SESSION_STATE_FINISHED, Artifact, LabStore


NIGHT_ID = "20260909-000000-sleep-abc123"


def _catalog_rows(root: Path, query: str) -> list[tuple]:
    with sqlite3.connect(root / "muse_sleep_lab.sqlite3") as conn:
        return conn.execute(query).fetchall()


def _local_token_cookie(base_url: str) -> str:
    parsed = urlparse(base_url)
    with urlopen(f"{parsed.scheme}://{parsed.netloc}/", timeout=10) as response:
        return (response.headers.get("Set-Cookie") or "").split(";", 1)[0]


def _build_night(root: Path) -> LabStore:
    """Record one finished part with a real EDF snapshot and an analyzed night."""

    store = LabStore(root)
    session_dir = store.base_dir / NIGHT_ID
    store.create_session(
        session_id=NIGHT_ID,
        label="sleep",
        board="synthetic",
        board_id=-1,
        preset=None,
        output_dir=session_dir,
        requested_duration_s=360,
        started_at="2026-09-09T00:00:00+00:00",
        status=SESSION_STATE_FINISHED,
    )
    (session_dir / "segments").mkdir()
    (session_dir / "segments" / "segment_index.jsonl").write_text(
        json.dumps({"stream_kind": "default", "complete": True, "segment_index": 1, "sample_count": 360 * 256, "sample_rate_hz": 256, "first_brainflow_timestamp": 0.0}) + "\n",
        encoding="utf-8",
    )
    eeg_csv = session_dir / "brainflow_eeg.csv.gz"
    eeg_csv.write_text("timestamp,TP9\n1,2\n", encoding="utf-8")
    store.add_artifact(NIGHT_ID, Artifact("brainflow_eeg_csv", str(eeg_csv), {"source": str(eeg_csv)}))

    snapshot_dir = session_dir / "analysis_snapshot"
    snapshot_dir.mkdir()
    (snapshot_dir / "metadata.json").write_text(json.dumps({"channel_map": {"default": {"eeg_channels": [1, 2]}}}), encoding="utf-8")
    channels = ["TP9", "AF7", "AF8", "TP10"]
    signals = np.random.default_rng(7).normal(0, 20, size=(len(channels), 360 * 256)) * 1e-6
    mne.io.RawArray(signals, mne.create_info(channels, 256, "eeg"), verbose=False).export(
        snapshot_dir / "eeg.edf", fmt="edf", overwrite=True, verbose=False
    )
    snapshot = CaptureMaterialization(
        path=snapshot_dir,
        source_session_dir=session_dir,
        created_at="2026-09-09T00:00:00+00:00",
        outputs={"eeg_edf": str(snapshot_dir / "eeg.edf")},
        segment_counts={"default": 1, "auxiliary": 0, "ancillary": 0},
        sample_count=360 * 256,
        provenance={"kind": "analysis_snapshot", "source_session_dir": str(session_dir)},
    )
    with (
        mock.patch("muse_sleep_lab.night_analysis.materialize_capture_for_analysis", return_value=snapshot),
        mock.patch("muse_sleep_lab.night_analysis.stage_continuous_muse_eeg", wraps=scoring.stage_continuous_muse_eeg),
    ):
        result = run_night_analysis(store, NIGHT_ID)
    assert result["whole_night_scoring"]["status"] == "done", result["whole_night_scoring"]
    return store


class RelativeCatalogPathTests(unittest.TestCase):
    def test_moved_recordings_tree_keeps_sessions_artifacts_night_rebuild_and_serving(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_root = Path(tmp).resolve() / "project" / "recordings"
            store = _build_night(old_root)
            original = json.loads((old_root / NIGHT_ID / "night_analysis.json").read_text(encoding="utf-8"))

            # Everything the catalog stores is relative to the recordings root.
            self.assertEqual(_catalog_rows(old_root, "SELECT output_dir, manifest_path FROM sessions"), [(NIGHT_ID, f"{NIGHT_ID}/manifest.json")])
            self.assertEqual(_catalog_rows(old_root, "SELECT path FROM artifacts"), [(f"{NIGHT_ID}/brainflow_eeg.csv.gz",)])
            self.assertNotIn(str(old_root), (old_root / NIGHT_ID / "night_analysis.json").read_text(encoding="utf-8"))
            self.assertNotIn(str(old_root), (old_root / NIGHT_ID / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(original["whole_night_scoring"]["hypnogram_csv"], f"{NIGHT_ID}/night_yasa_hypnogram.csv")
            self.assertEqual(original["parts"][0]["analysis_session_dir"], f"{NIGHT_ID}/analysis_snapshot")

            # Rows written by older releases: an absolute path and a
            # project-relative "recordings/..." path.
            legacy_absolute = old_root / NIGHT_ID / "legacy-absolute.txt"
            legacy_absolute.write_text("absolute", encoding="utf-8")
            legacy_project = old_root / NIGHT_ID / "legacy-project.txt"
            legacy_project.write_text("project", encoding="utf-8")
            outside = Path(tmp).resolve() / "outside.txt"
            outside.write_text("outside", encoding="utf-8")
            with sqlite3.connect(old_root / "muse_sleep_lab.sqlite3") as conn:
                for kind, path in (
                    ("legacy_absolute", str(legacy_absolute)),
                    ("legacy_project", f"recordings/{NIGHT_ID}/legacy-project.txt"),
                    ("escape_relative", f"{NIGHT_ID}/../../outside.txt"),
                    ("escape_absolute", str(outside)),
                ):
                    conn.execute(
                        "INSERT INTO artifacts(session_id, kind, path, metadata_json, created_at) VALUES(?, ?, ?, '{}', 'now')",
                        (NIGHT_ID, kind, path),
                    )
            del store

            new_root = Path(tmp).resolve() / "elsewhere" / "lab-data"
            new_root.parent.mkdir()
            shutil.move(str(old_root), str(new_root))
            self.assertFalse(old_root.exists())

            moved = LabStore(new_root)
            session = moved.get_session(NIGHT_ID)
            assert session is not None
            self.assertEqual(session["output_dir"], str(new_root / NIGHT_ID))
            artifacts = {artifact["kind"]: artifact for artifact in session["artifacts"]}
            for kind in ("brainflow_eeg_csv", "legacy_absolute", "legacy_project"):
                self.assertTrue(Path(artifacts[kind]["path"]).is_file(), kind)
                self.assertTrue(Path(artifacts[kind]["path"]).is_relative_to(new_root), kind)
            self.assertEqual(artifacts["brainflow_eeg_csv"]["metadata"]["source"], str(new_root / NIGHT_ID / "brainflow_eeg.csv.gz"))
            night = moved.get_logical_night(NIGHT_ID)
            assert night is not None
            self.assertEqual(night["part_summaries"][0]["output_dir"], str(new_root / NIGHT_ID))

            rebuilt = reaggregate_cached_night_analysis(new_root / NIGHT_ID / "night_analysis.json", moved)
            self.assertFalse(old_root.exists(), "rebuild must not write to the old location")
            self.assertEqual(
                [(row["onset_s"], row["stage"]) for row in rebuilt["hypnogram"]],
                [(row["onset_s"], row["stage"]) for row in original["hypnogram"]],
            )
            self.assertEqual(rebuilt["summary"]["scored_duration_s"], original["summary"]["scored_duration_s"])
            self.assertGreater(rebuilt["summary"]["scored_duration_s"], 0)
            on_disk = json.loads((new_root / NIGHT_ID / "night_analysis.json").read_text(encoding="utf-8"))
            self.assertEqual(on_disk["outputs"]["night_report_html"], f"{NIGHT_ID}/night_report.html")
            self.assertTrue((new_root / NIGHT_ID / "night_report.html").is_file())

            hub = LiveHub()
            runtime = LabRuntime(moved, hub)
            server = LabHTTPServer(("127.0.0.1", 0), moved, hub, runtime, local_token="relative-path-token")
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                cookie = _local_token_cookie(base_url)
                with urlopen(Request(f"{base_url}/api/sessions/{quote(NIGHT_ID)}", headers={"Cookie": cookie}), timeout=10) as response:
                    detail = json.loads(response.read().decode("utf-8"))["session"]
                projected = {artifact["kind"]: artifact for artifact in detail["artifacts"]}
                downloads = {}
                for kind in ("brainflow_eeg_csv", "legacy_absolute", "legacy_project"):
                    self.assertTrue(projected[kind]["available"], kind)
                    with urlopen(Request(f"{base_url}{projected[kind]['downloadUrl']}", headers={"Cookie": cookie}), timeout=10) as response:
                        downloads[kind] = response.read()
                for kind in ("escape_relative", "escape_absolute"):
                    self.assertFalse(projected[kind]["available"], kind)
                    with self.assertRaises(HTTPError) as rejected:
                        urlopen(
                            Request(f"{base_url}/api/sessions/{quote(NIGHT_ID)}/artifacts/{artifacts[kind]['id']}/download", headers={"Cookie": cookie}),
                            timeout=10,
                        )
                    self.assertEqual(rejected.exception.code, 404, kind)
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
            self.assertEqual(downloads["brainflow_eeg_csv"], b"timestamp,TP9\n1,2\n")
            self.assertEqual(downloads["legacy_absolute"], b"absolute")
            self.assertEqual(downloads["legacy_project"], b"project")
            self.assertNotIn(str(new_root), json.dumps(detail))

    def test_migration_backs_up_then_rewrites_legacy_paths_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_root = Path(tmp).resolve() / "Muse-Sleep-Lab" / "recordings"
            store = LabStore(old_root)
            session_dir = old_root / NIGHT_ID
            store.create_session(
                session_id=NIGHT_ID,
                label="sleep",
                board="synthetic",
                board_id=-1,
                preset=None,
                output_dir=session_dir,
                requested_duration_s=60,
                started_at="2026-09-09T00:00:00+00:00",
                status=SESSION_STATE_FINISHED,
            )
            (session_dir / "eeg.edf").write_bytes(b"edf")
            (session_dir / "night_yasa_hypnogram.csv").write_text("epoch,stage\n", encoding="utf-8")
            with sqlite3.connect(old_root / "muse_sleep_lab.sqlite3") as conn:
                conn.execute("UPDATE sessions SET output_dir=?, manifest_path=?", (str(session_dir), f"recordings/{NIGHT_ID}/manifest.json"))
                conn.execute(
                    "INSERT INTO artifacts(session_id, kind, path, metadata_json, created_at) VALUES(?, 'eeg_edf', ?, ?, 'now')",
                    (NIGHT_ID, str(session_dir / "eeg.edf"), json.dumps({"edf_file": str(session_dir / "eeg.edf"), "label": "night"})),
                )
            legacy_night = {
                "night_id": NIGHT_ID,
                "parts": [{"session_id": NIGHT_ID, "source_session_dir": str(session_dir), "analysis_session_dir": str(session_dir)}],
                "whole_night_scoring": {"status": "done", "hypnogram_csv": str(session_dir / "night_yasa_hypnogram.csv")},
                "notes": ["Unrelated text mentioning /tmp stays as written."],
                "external": "/opt/elsewhere/tool.py",
                "vanished": str(session_dir / "deleted-long-ago.csv"),
            }
            (session_dir / "night_analysis.json").write_text(json.dumps(legacy_night), encoding="utf-8")
            (old_root / "latest_session.txt").write_text(str(session_dir) + "\n", encoding="utf-8")
            del store

            new_root = Path(tmp).resolve() / "renamed" / "recordings"
            new_root.parent.mkdir()
            shutil.move(str(old_root), str(new_root))

            first = apply_path_migration(new_root)
            self.assertTrue(first["applied"])
            backup = Path(first["backup_dir"])
            self.assertTrue(backup.is_relative_to(new_root / BACKUP_DIR_NAME))
            self.assertEqual(
                json.loads((backup / "files" / NIGHT_ID / "night_analysis.json").read_text(encoding="utf-8")),
                legacy_night,
            )
            self.assertEqual(
                _catalog_rows(backup, "SELECT output_dir FROM sessions"),
                [(str(old_root / NIGHT_ID),)],
            )

            self.assertEqual(_catalog_rows(new_root, "SELECT output_dir, manifest_path FROM sessions"), [(NIGHT_ID, f"{NIGHT_ID}/manifest.json")])
            path, metadata = _catalog_rows(new_root, "SELECT path, metadata_json FROM artifacts")[0]
            self.assertEqual(path, f"{NIGHT_ID}/eeg.edf")
            self.assertEqual(json.loads(metadata), {"edf_file": f"{NIGHT_ID}/eeg.edf", "label": "night"})
            night = json.loads((new_root / NIGHT_ID / "night_analysis.json").read_text(encoding="utf-8"))
            self.assertEqual(night["parts"][0]["source_session_dir"], NIGHT_ID)
            self.assertEqual(night["whole_night_scoring"]["hypnogram_csv"], f"{NIGHT_ID}/night_yasa_hypnogram.csv")
            self.assertEqual(night["notes"], legacy_night["notes"])
            self.assertEqual(night["external"], "/opt/elsewhere/tool.py")
            # A legacy path whose file exists nowhere is preserved, not guessed.
            self.assertEqual(night["vanished"], legacy_night["vanished"])
            self.assertEqual((new_root / "latest_session.txt").read_text(encoding="utf-8").strip(), NIGHT_ID)

            second = apply_path_migration(new_root)
            self.assertFalse(second["applied"])
            self.assertIsNone(second["backup_dir"])
            self.assertEqual(len(list((new_root / BACKUP_DIR_NAME).iterdir())), 1)

            session = LabStore(new_root).get_session(NIGHT_ID)
            assert session is not None
            self.assertEqual(session["output_dir"], str(new_root / NIGHT_ID))
            self.assertEqual(session["artifacts"][0]["path"], str(new_root / NIGHT_ID / "eeg.edf"))

    def test_migration_refuses_while_a_recording_is_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "recordings"
            store = LabStore(root)
            store.create_session(
                session_id="live",
                label="sleep",
                board="synthetic",
                board_id=-1,
                preset=None,
                output_dir=root / "live",
                requested_duration_s=60,
                started_at="2026-09-09T00:00:00+00:00",
            )
            with self.assertRaisesRegex(RuntimeError, "live"):
                apply_path_migration(root)
            self.assertFalse((root / BACKUP_DIR_NAME).exists())

    def test_migration_keeps_data_written_between_plan_and_apply(self) -> None:
        # A job finishing or a night rebuild landing after planning must not be
        # replaced by the older planned rewrite.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "recordings"
            store = LabStore(root)
            for session_id in ("kept", "changed"):
                store.create_session(
                    session_id=session_id,
                    label="sleep",
                    board="synthetic",
                    board_id=-1,
                    preset=None,
                    output_dir=root / session_id,
                    requested_duration_s=60,
                    started_at="2026-09-09T00:00:00+00:00",
                    status=SESSION_STATE_FINISHED,
                )
            with sqlite3.connect(root / "muse_sleep_lab.sqlite3") as conn:
                conn.execute("UPDATE sessions SET output_dir='recordings/' || id")
            for session_id in ("kept", "changed"):
                (root / session_id / "night_analysis.json").write_text(
                    json.dumps({"parts": [{"source_session_dir": str(root / session_id)}]}), encoding="utf-8"
                )
            newer_night = {"parts": [{"source_session_dir": str(root / "changed")}], "rebuilt": True}
            real_backup = path_migration._backup

            def write_newer_data_then_back_up(plan):
                (root / "changed" / "night_analysis.json").write_text(json.dumps(newer_night), encoding="utf-8")
                with sqlite3.connect(root / "muse_sleep_lab.sqlite3") as conn:
                    conn.execute("UPDATE sessions SET output_dir=? WHERE id='changed'", (str(root / "changed"),))
                return real_backup(plan)

            with mock.patch.object(path_migration, "_backup", side_effect=write_newer_data_then_back_up):
                result = apply_path_migration(root)

            self.assertTrue(result["applied"])
            self.assertFalse(result["complete"])
            self.assertEqual(set(result["conflicts"]), {"sessions.output_dir[changed]", "changed/night_analysis.json"})
            self.assertEqual(result["failures"], [])
            self.assertEqual(json.loads((root / "changed" / "night_analysis.json").read_text(encoding="utf-8")), newer_night)
            self.assertEqual(_catalog_rows(root, "SELECT output_dir FROM sessions WHERE id='changed'"), [(str(root / "changed"),)])
            self.assertEqual(_catalog_rows(root, "SELECT output_dir FROM sessions WHERE id='kept'"), [("kept",)])
            self.assertEqual(
                json.loads((root / "kept" / "night_analysis.json").read_text(encoding="utf-8"))["parts"][0]["source_session_dir"],
                "kept",
            )
            self.assertEqual(_catalog_rows(root, f"SELECT value FROM meta WHERE key='{MIGRATION_META_KEY}'"), [])
            attempt = json.loads(_catalog_rows(root, f"SELECT value FROM meta WHERE key='{MIGRATION_ATTEMPT_META_KEY}'")[0][0])
            self.assertEqual(set(attempt["conflicts"]), set(result["conflicts"]))

            # Re-running picks up the newer data and completes.
            rerun = apply_path_migration(root)
            self.assertTrue(rerun["complete"])
            self.assertEqual(_catalog_rows(root, "SELECT output_dir FROM sessions WHERE id='changed'"), [("changed",)])
            self.assertTrue(json.loads((root / "changed" / "night_analysis.json").read_text(encoding="utf-8"))["rebuilt"])
            self.assertEqual(len(_catalog_rows(root, f"SELECT value FROM meta WHERE key='{MIGRATION_META_KEY}'")), 1)

    def test_migration_refuses_while_a_background_job_is_open(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "recordings"
            store = LabStore(root)
            store.upsert_job(job_id="night:analysis", session_id=None, kind="analysis", lane="analysis", title="Full-night analysis", status="queued")
            with self.assertRaisesRegex(RuntimeError, "Quit the Lab Center"):
                apply_path_migration(root)
            self.assertFalse((root / BACKUP_DIR_NAME).exists())

    def test_session_export_works_from_a_moved_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_root = Path(tmp).resolve() / "old" / "recordings"
            store = LabStore(old_root)
            store.create_session(
                session_id="session-1",
                label="sleep",
                board="synthetic",
                board_id=-1,
                preset=None,
                output_dir=old_root / "session-1",
                requested_duration_s=60,
                started_at="2026-09-09T00:00:00+00:00",
                status=SESSION_STATE_FINISHED,
            )
            (old_root / "session-1" / "brainflow_eeg.csv.gz").write_bytes(b"eeg")
            del store
            new_root = Path(tmp).resolve() / "new" / "recordings"
            new_root.parent.mkdir()
            shutil.move(str(old_root), str(new_root))

            result = export_session(LabStore(new_root), SessionExportRequest("session-1", Path(tmp) / "export"))

            self.assertIn("brainflow_eeg.csv.gz", {item["path"] for item in result.files})
            self.assertEqual((Path(tmp) / "export" / "brainflow_eeg.csv.gz").read_bytes(), b"eeg")

    def test_relative_forms_never_escape_the_recordings_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "recordings"
            root.mkdir()
            self.assertEqual(relativize_tree("recordings/../../etc/passwd", root), "recordings/../../etc/passwd")
            self.assertEqual(relativize_tree(f"{root}/../outside", root), f"{root}/../outside")
            self.assertEqual(stored_path("/etc/passwd", root), "/etc/passwd")
            self.assertFalse(resolve_stored_path("../outside", root).resolve().is_relative_to(root))
            (root.parent / "outside.csv").write_text("x", encoding="utf-8")
            (root / "muse_sleep_lab.sqlite3").write_bytes(b"")
            (root / "session").mkdir()
            self.assertIsNone(resolve_catalog_output("../outside.csv", root / "session"))
            self.assertIsNone(resolve_catalog_output("session/../../outside.csv", root / "session"))
            self.assertEqual(
                resolve_path_fields({"source_session_dir": "../outside.csv", "outputs": {"csv": "a/../../outside.csv"}}, root),
                {"source_session_dir": None, "outputs": {"csv": None}},
            )


if __name__ == "__main__":
    unittest.main()
