import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

import muse_sleep_lab.session_export as session_export_module
from muse_sleep_lab.session_export import SessionExportRequest, export_session
from muse_sleep_lab.storage import Artifact, LabStore
from scripts.export_session import main as export_main


class SessionExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "recordings"
        self.store = LabStore(self.root)
        self.source = self.root / "session-1"
        self.source.mkdir()
        self.store.create_session(session_id="session-1", label="test", board="synthetic", board_id=None,
                                  preset=None, output_dir=self.source, requested_duration_s=None,
                                  started_at=None, status="finished")

    def tearDown(self):
        self.tmp.cleanup()

    def test_success_hashes_allowlist_and_private_modes(self):
        (self.source / "metadata.json").write_text("{}")
        payload = b"eeg"
        (self.source / "brainflow_eeg.csv.gz").write_bytes(payload)
        (self.source / "review_annotations.json").write_text("{}")
        (self.source / "unknown.txt").write_text("excluded")
        destination = Path(self.tmp.name) / "export"
        result = export_session(self.store, SessionExportRequest("session-1", destination))
        self.assertEqual(result.member_count, 4)
        self.assertEqual(hashlib.sha256(payload).hexdigest(), next(x["sha256"] for x in result.files if x["path"] == "brainflow_eeg.csv.gz"))
        self.assertFalse((destination / "unknown.txt").exists())
        self.assertEqual((destination / "session.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o700)

        destination2 = Path(self.tmp.name) / "raw-only"
        export_session(self.store, SessionExportRequest("session-1", destination2, include_derived=False))
        self.assertTrue((destination2 / "brainflow_eeg.csv.gz").exists())
        self.assertFalse((destination2 / "review_annotations.json").exists())

        destination3 = Path(self.tmp.name) / "derived-only"
        export_session(self.store, SessionExportRequest("session-1", destination3, include_raw=False))
        self.assertFalse((destination3 / "brainflow_eeg.csv.gz").exists())
        self.assertTrue((destination3 / "review_annotations.json").exists())
        self.assertTrue((destination3 / "metadata.json").exists())

    def test_cli_exports_and_reports_collisions_without_traceback(self):
        (self.source / "metadata.json").write_text("{}", encoding="utf-8")
        destination = Path(self.tmp.name) / "cli-export"
        previous_umask = os.umask(0o077)
        os.umask(previous_umask)
        try:
            stdout = StringIO()
            with redirect_stdout(stdout):
                self.assertEqual(
                    export_main(
                        [
                            "session-1",
                            "--recordings-dir",
                            str(self.root),
                            "--destination",
                            str(destination),
                        ]
                    ),
                    0,
                )
            self.assertIn("Exported session-1", stdout.getvalue())

            stderr = StringIO()
            with redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                export_main(
                    [
                        "session-1",
                        "--recordings-dir",
                        str(self.root),
                        "--destination",
                        str(destination),
                    ]
                )
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("Export failed:", stderr.getvalue())
            self.assertNotIn("Traceback", stderr.getvalue())
        finally:
            os.umask(previous_umask)

    def test_unknown_active_and_destination_rejected(self):
        with self.assertRaises(ValueError):
            export_session(self.store, SessionExportRequest("missing", Path(self.tmp.name) / "x"))
        with self.assertRaises(ValueError):
            export_session(self.store, SessionExportRequest("session-1", self.root))

    def test_active_session_and_job_rejected(self):
        active = self.root / "active"
        active.mkdir()
        self.store.create_session(session_id="active", label="x", board="synthetic", board_id=None,
                                  preset=None, output_dir=active, requested_duration_s=None,
                                  started_at=None, status="recording")
        with self.assertRaises(ValueError):
            export_session(self.store, SessionExportRequest("active", Path(self.tmp.name) / "x"))
        self.store.upsert_job(job_id="j1", kind="analysis", lane="analysis", title="x", status="queued", session_id="session-1")
        with self.assertRaises(ValueError):
            export_session(self.store, SessionExportRequest("session-1", Path(self.tmp.name) / "queued"))

    def test_symlink_and_destination_guards(self):
        (self.source / "metadata.json").write_text("{}")
        (self.source / "segments").mkdir()
        (self.source / "segments" / "escape").symlink_to(Path("/tmp"))
        with self.assertRaises(ValueError):
            export_session(self.store, SessionExportRequest("session-1", Path(self.tmp.name) / "x"))
        (self.source / "segments" / "escape").unlink()
        real_source = self.root / "session-1-real"
        self.source.rename(real_source)
        self.source.symlink_to(real_source, target_is_directory=True)
        with self.assertRaises(ValueError):
            export_session(self.store, SessionExportRequest("session-1", Path(self.tmp.name) / "source-link"))
        self.source.unlink()
        real_source.rename(self.source)
        existing = Path(self.tmp.name) / "existing"
        existing.mkdir()
        with self.assertRaises(FileExistsError):
            export_session(self.store, SessionExportRequest("session-1", existing))

        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        dangling = Path(self.tmp.name) / "dangling"
        dangling.symlink_to(outside / "missing")
        with self.assertRaises(FileExistsError):
            export_session(self.store, SessionExportRequest("session-1", dangling))

        actual_parent = Path(self.tmp.name) / "actual-parent"
        actual_parent.mkdir()
        linked_parent = Path(self.tmp.name) / "linked-parent"
        linked_parent.symlink_to(actual_parent, target_is_directory=True)
        with self.assertRaises(ValueError):
            export_session(
                self.store,
                SessionExportRequest("session-1", linked_parent / "snapshot"),
            )
        nested = actual_parent / "nested"
        nested.mkdir()
        with self.assertRaises(OSError):
            session_export_module._open_directory_nofollow(linked_parent / "nested")

    def test_allowlist_modes_and_generated_json_remove_absolute_paths(self):
        unix_root = "/" + "Users/example/private"
        file_uri = "file://" + unix_root
        windows_root = "C:" + "\\Users\\example\\private"
        (self.source / "metadata.json").write_text(
            json.dumps(
                {
                    "output_dir": unix_root,
                    "remote_path": f"{file_uri}/session-1",
                    "windows_path": f"{windows_root}\\session-1",
                    "relative_path": "segments/default/brainflow_default_segment_000001.csv",
                    "error": f"failed at /private/tmp/private.csv, {file_uri}, and {windows_root}",
                }
            ),
            encoding="utf-8",
        )
        segments = self.source / "segments" / "default"
        segments.mkdir(parents=True)
        (segments / "brainflow_default_segment_000001.csv").write_text("1\t2\n", encoding="utf-8")
        checkpoints = self.source / "checkpoints"
        checkpoints.mkdir()
        (checkpoints / "brainflow_eeg_checkpoint_000001.csv").write_text("1\t2\n", encoding="utf-8")
        (self.source / "review_annotations.json").write_text(
            json.dumps({"session_dir": unix_root, "status": "done"}),
            encoding="utf-8",
        )
        (self.source / "spectrogram_hypnogram.png").write_bytes(b"png")
        (self.source / "record_worker.log").write_text(
            f"--output-dir {unix_root}/session-1\n",
            encoding="utf-8",
        )
        (self.source / "analysis_private_notes.txt").write_text("excluded", encoding="utf-8")
        outside = Path(self.tmp.name) / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        self.store.add_artifact("session-1", Artifact("outside", str(outside)))
        self.store.add_artifact("session-1", Artifact("worker_log", str(self.source / "record_worker.log")))
        self.store.update_session("session-1", error=f"failed at {unix_root}/raw.csv")

        destination = Path(self.tmp.name) / "allowlist"
        result = export_session(self.store, SessionExportRequest("session-1", destination))

        names = {record["path"] for record in result.files}
        self.assertIn("segments/default/brainflow_default_segment_000001.csv", names)
        self.assertIn("checkpoints/brainflow_eeg_checkpoint_000001.csv", names)
        self.assertIn("review_annotations.json", names)
        self.assertNotIn("spectrogram_hypnogram.png", names)
        self.assertNotIn("record_worker.log", names)
        self.assertNotIn("analysis_private_notes.txt", names)
        combined_json = (destination / "metadata.json").read_text(encoding="utf-8")
        combined_json += (destination / "session.json").read_text(encoding="utf-8")
        combined_json += (destination / "export_manifest.json").read_text(encoding="utf-8")
        self.assertNotIn(unix_root, combined_json)
        self.assertNotIn("/private/tmp", combined_json)
        self.assertNotIn("file://", combined_json)
        self.assertNotIn(windows_root, combined_json)
        self.assertIn("segments/default/brainflow_default_segment_000001.csv", combined_json)
        session_json = json.loads((destination / "session.json").read_text(encoding="utf-8"))
        self.assertEqual(session_json["omitted_artifact_count"], 2)
        self.assertNotIn("outside.json", combined_json)
        self.assertNotIn("record_worker.log", combined_json)

    def test_unknown_file_in_allowlisted_tree_fails_closed(self):
        segment_dir = self.source / "segments" / "default"
        segment_dir.mkdir(parents=True)
        (segment_dir / "notes.txt").write_text("private", encoding="utf-8")
        destination = Path(self.tmp.name) / "unexpected"
        with self.assertRaises(ValueError):
            export_session(self.store, SessionExportRequest("session-1", destination))
        self.assertFalse(destination.exists())

    def test_source_addition_and_destination_race_publish_nothing(self):
        (self.source / "metadata.json").write_text("{}", encoding="utf-8")
        destination = Path(self.tmp.name) / "source-race"
        reads = 0

        def add_source_file(_store, _session_id):
            nonlocal reads
            reads += 1
            if reads == 2:
                (self.source / "review_annotations.json").write_text("{}", encoding="utf-8")
            return "stable"

        with self.assertRaises(RuntimeError):
            export_session(
                self.store,
                SessionExportRequest("session-1", destination),
                revision_reader=add_source_file,
            )
        self.assertFalse(destination.exists())

        (self.source / "review_annotations.json").unlink()
        destination_race = Path(self.tmp.name) / "destination-race"
        reads = 0

        def claim_destination(_store, _session_id):
            nonlocal reads
            reads += 1
            if reads == 2:
                destination_race.mkdir()
                (destination_race / "owned.txt").write_text("keep", encoding="utf-8")
            return "stable"

        with self.assertRaises(FileExistsError):
            export_session(
                self.store,
                SessionExportRequest("session-1", destination_race),
                revision_reader=claim_destination,
            )
        self.assertEqual((destination_race / "owned.txt").read_text(encoding="utf-8"), "keep")

    def test_same_stat_content_change_is_detected_by_second_hash_pass(self):
        metadata = self.source / "metadata.json"
        metadata.write_text('{"value":1}', encoding="utf-8")
        original = metadata.stat()
        destination = Path(self.tmp.name) / "content-race"
        reads = 0

        def change_content(_store, _session_id):
            nonlocal reads
            reads += 1
            if reads == 2:
                metadata.write_text('{"value":2}', encoding="utf-8")
                os.utime(metadata, ns=(original.st_atime_ns, original.st_mtime_ns))
            return "stable"

        with self.assertRaises(RuntimeError):
            export_session(
                self.store,
                SessionExportRequest("session-1", destination),
                revision_reader=change_content,
            )
        self.assertFalse(destination.exists())

    def test_growth_and_stage_failure_cleanup(self):
        with self.assertRaises(ValueError):
            session_export_module._copy_member(io.BytesIO(b"grew"), io.BytesIO(), "brainflow_eeg.csv.gz", 1)

        (self.source / "metadata.json").write_text("{}", encoding="utf-8")
        destination = Path(self.tmp.name) / "stage-failure"
        with mock.patch.object(session_export_module, "_create_private_stage", side_effect=OSError("no space")):
            with self.assertRaises(OSError):
                export_session(self.store, SessionExportRequest("session-1", destination))
        self.assertFalse(destination.exists())
        self.assertEqual(list(destination.parent.glob(".muse-session-export-*")), [])

    def test_revision_change_and_publication_failure_cleanup_is_identity_safe(self):
        (self.source / "metadata.json").write_text("{}", encoding="utf-8")
        destination = Path(self.tmp.name) / "race"
        tokens = iter(("before", "after"))
        with self.assertRaises(RuntimeError):
            export_session(
                self.store,
                SessionExportRequest("session-1", destination),
                revision_reader=lambda _store, _session_id: next(tokens),
            )
        self.assertFalse(destination.exists())
        self.assertEqual(list(Path(self.tmp.name).glob(".muse-session-export-*")), [])

        fsync_destination = Path(self.tmp.name) / "fsync-failure"
        with mock.patch.object(
            session_export_module,
            "_fsync_parent",
            side_effect=OSError("directory fsync failed"),
        ):
            with self.assertRaises(OSError):
                export_session(self.store, SessionExportRequest("session-1", fsync_destination))
        self.assertTrue((fsync_destination / "export_manifest.json").exists())

        replacement_destination = Path(self.tmp.name) / "replacement-during-rollback"
        moved_snapshot = Path(self.tmp.name) / "moved-snapshot"

        def replace_before_failure(_parent_fd):
            replacement_destination.rename(moved_snapshot)
            replacement_destination.mkdir()
            (replacement_destination / "owned.txt").write_text("preserve", encoding="utf-8")
            raise OSError("directory fsync failed")

        with mock.patch.object(session_export_module, "_fsync_parent", side_effect=replace_before_failure):
            with self.assertRaises(OSError):
                export_session(self.store, SessionExportRequest("session-1", replacement_destination))
        self.assertEqual(
            (replacement_destination / "owned.txt").read_text(encoding="utf-8"),
            "preserve",
        )
        self.assertTrue((moved_snapshot / "export_manifest.json").exists())

    def test_member_file_and_total_limits_fail_before_publication(self):
        (self.source / "metadata.json").write_text("{}", encoding="utf-8")
        destination = Path(self.tmp.name) / "limited"
        with mock.patch.object(session_export_module, "MAX_EXPORT_MEMBERS", 0):
            with self.assertRaises(ValueError):
                export_session(self.store, SessionExportRequest("session-1", destination))
        self.assertFalse(destination.exists())

        with mock.patch.object(session_export_module, "MAX_EXPORT_FILE_BYTES", 1):
            with self.assertRaises(ValueError):
                export_session(self.store, SessionExportRequest("session-1", destination))
        self.assertFalse(destination.exists())

        hardlink_source = Path(self.tmp.name) / "hardlinked-review_annotations.json"
        hardlink_source.write_text("{}", encoding="utf-8")
        os.link(hardlink_source, self.source / "review_annotations.json")
        with self.assertRaises(ValueError):
            export_session(self.store, SessionExportRequest("session-1", destination))
        self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
