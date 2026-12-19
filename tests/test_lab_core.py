from __future__ import annotations

import contextlib
import errno
import fcntl
import gzip
import io
import json
import os
import re
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from threading import Barrier, Event, Thread
from typing import Any, cast
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

import numpy as np
from brainflow import BrainFlowPresets

import muse_sleep_lab.capture_materialization as capture_materialization_module
import muse_sleep_lab.recording as recording_module
import muse_sleep_lab.server as server_module
from muse_sleep_lab.capture_materialization import (
    assemble_brainflow_csv,
    materialize_capture_for_analysis,
    read_brainflow_file,
)
from muse_sleep_lab.quality import build_signal_quality_summary, score_channel, summarize_quality
from muse_sleep_lab.paths import RECORDINGS_DIR_ENV, default_recordings_dir
from muse_sleep_lab.recording import (
    PARENT_RECOVERY_EXIT_CODE,
    PARENT_RECOVERY_STAGE,
    _append_board_data,
    _complete_segment_paths,
    _drain_and_write_segments,
    _merge_board_data_by_timestamp,
    _stream_stall_error,
    _uses_parent_process_recovery,
    CHECKPOINT_ARTIFACT_KIND,
    SIGNAL_QUALITY_ARTIFACT_KIND,
    RecorderConfig,
    STREAM_STALL_TIMEOUT_S,
    _write_checkpoint_segment,
    _write_recording_artifacts,
    board_id_for,
    build_preflight_report,
    build_params,
    channel_map,
    checkpoint_segment_path,
    eeg_capture_summary,
    eeg_capture_summary_from_counts,
    eeg_coverage_error,
    eeg_stream_integrity_error,
    assemble_session_artifacts_from_segments,
    preset_for,
    reconcile_segment_integrity,
    record_session,
    segment_integrity_error,
    stream_buffer_samples,
)
from muse_sleep_lab.scorer_schema import build_scorer_result, validate_scorer_result
from muse_sleep_lab.session_metadata import append_session_metadata_error, write_json_atomically, write_session_metadata
from muse_sleep_lab.server import (
    LabHTTPServer,
    LabRuntime,
    LiveHub,
    MAX_FILE_RESPONSE_BYTES,
    MAX_REQUEST_BODY_BYTES,
    RECORD_PROCESS_ASSEMBLY_TIMEOUT_S,
    RECORD_PROCESS_STARTUP_TIMEOUT_S,
    RECORD_PROCESS_STALL_TIMEOUT_S,
    RECORD_PROCESS_TERMINATE_GRACE_S,
    RECORD_PROCESS_STOP_GRACE_S,
    RECORD_PROCESS_WATCHDOG_INTERVAL_S,
    _float_payload,
    _is_parent_recovery_requested,
    _record_process_progress_state,
    _record_process_stall_reason,
    _recording_safety_from_payload,
    _record_process_command,
    repair_stale_segment_artifacts,
    run_server,
)
from muse_sleep_lab.storage import Artifact, LabStore, validate_session_state, validate_session_transition
from muse_sleep_lab.support_bundle import MAX_SUPPORT_FILE_BYTES, build_support_bundle, redact_json
import muse_sleep_lab.support_bundle as support_bundle_module
from muse_sleep_lab.synthetic import ScenarioMuseBoard, available_profiles, build_truth, get_profile
from muse_sleep_lab.timeutils import ensure_utc_datetime, utc_now_iso
from scripts.assemble_session import main as assemble_session_cli
from scripts.synthetic_full_night import SyntheticFullNightResult, main as synthetic_full_night_main, run_synthetic_full_night
from scripts.synthetic_scenario_matrix import main as synthetic_scenario_matrix_main, run_synthetic_scenario_matrix
from scripts.synthetic_capture_soak import (
    BOARD_NOT_READY_FAILURE,
    PARENT_RECOVERY_FAILURE,
    STARTUP_WEDGE_FAILURE,
    SupervisedStopWedgeResult,
    main as synthetic_capture_main,
    run_supervised_synthetic_process_soak,
    run_supervised_synthetic_stop_wedge,
    run_synthetic_soak,
)


def _write_segment_index_only_session(
    store: LabStore,
    session_id: str = "segment-only",
    *,
    status: str = "failed",
    include_default: bool = True,
    default_complete: bool = True,
) -> Path:
    from brainflow.data_filter import DataFilter

    session_dir = store.base_dir / session_id
    started_at = "2026-06-02T03:00:00+00:00"
    board_id = board_id_for("synthetic")
    store.create_session(
        session_id=session_id,
        label="sleep",
        board="synthetic",
        board_id=board_id,
        preset=None,
        output_dir=session_dir,
        requested_duration_s=600,
        started_at=started_at,
        status=status,
    )
    metadata = {
        "schema_version": 1,
        "session_id": session_id,
        "started_at_iso": started_at,
        "requested_duration_s": 600,
        "actual_duration_s": 2,
        "board": "synthetic",
        "board_id": board_id,
        "channel_map": {
            "default": {"sampling_rate_hz": 256, "timestamp_channel": [9]},
            "auxiliary": {"sampling_rate_hz": 52, "timestamp_channel": [7]},
            "ancillary": {"sampling_rate_hz": 64, "timestamp_channel": [4]},
        },
        "files": {},
        "errors": [],
    }
    (session_dir / "metadata.json").parent.mkdir(parents=True, exist_ok=True)
    (session_dir / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    rows: list[dict[str, object]] = []

    def write_stream(stream: str, row_count: int, samples: int, timestamp_row: int, sfreq: float, complete: bool = True) -> None:
        stream_dir = session_dir / "segments" / stream
        stream_dir.mkdir(parents=True, exist_ok=True)
        path = stream_dir / f"brainflow_{stream}_segment_000001.csv"
        t = np.arange(samples, dtype=np.float64) / sfreq
        data = np.zeros((row_count, samples), dtype=np.float64)
        data[0, :] = 10 + t
        if row_count > 4:
            data[1, :] = 20 * np.sin(2 * np.pi * 10 * t)
            data[2, :] = 18 * np.sin(2 * np.pi * 8 * t)
            data[3, :] = 15 * np.sin(2 * np.pi * 6 * t)
            data[4, :] = 12 * np.sin(2 * np.pi * 12 * t)
        data[timestamp_row, :] = t
        DataFilter.write_file(data, str(path), "w")
        rows.append(
            {
                "session_id": session_id,
                "board_id": board_id,
                "stream_kind": stream,
                "segment_index": 1,
                "relative_path": str(path.relative_to(session_dir)),
                "complete": complete,
                "sample_count": samples,
                "row_count": row_count,
                "timestamp_index": timestamp_row,
                "first_brainflow_timestamp": float(t[0]),
                "last_brainflow_timestamp": float(t[-1]),
            }
        )

    if include_default:
        write_stream("default", 10, 512, 9, 256, complete=default_complete)
    write_stream("auxiliary", 9, 104, 7, 52)
    write_stream("ancillary", 6, 128, 4, 64)
    index = session_dir / "segments" / "segment_index.jsonl"
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    return session_dir


class TimeUtilsTests(unittest.TestCase):
    def test_ensure_utc_datetime_converts_local_offset(self) -> None:
        local = datetime(2026, 5, 27, 13, 1, tzinfo=timezone(timedelta(hours=-5)))

        result = ensure_utc_datetime(local)

        self.assertEqual(result.tzinfo, timezone.utc)
        self.assertEqual(result.hour, 18)


class StorageTests(unittest.TestCase):
    def test_existing_catalog_adds_artifact_revision_column(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            db_path = base_dir / "muse_sleep_lab.sqlite3"
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    """
                    CREATE TABLE sessions (
                        id TEXT PRIMARY KEY,
                        label TEXT NOT NULL,
                        board TEXT NOT NULL,
                        board_id INTEGER,
                        preset TEXT,
                        status TEXT NOT NULL,
                        output_dir TEXT NOT NULL,
                        manifest_path TEXT NOT NULL,
                        requested_duration_s REAL,
                        actual_duration_s REAL,
                        started_at TEXT,
                        stopped_at TEXT,
                        stopped_early INTEGER DEFAULT 0,
                        error TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )

            LabStore(base_dir)
            with sqlite3.connect(db_path) as conn:
                columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(sessions)")}
                schema_version = conn.execute(
                    "SELECT value FROM meta WHERE key='schema_version'"
                ).fetchone()[0]

        self.assertIn("artifact_revision", columns)
        self.assertEqual(schema_version, "3")

    def test_new_data_directories_and_catalog_are_private(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp) / "recordings"
            session_dir = base_dir / "private-session"
            previous_umask = os.umask(0)
            try:
                store = LabStore(base_dir)
                store.create_session(
                    session_id="private-session",
                    label="sleep",
                    board="synthetic",
                    board_id=-1,
                    preset=None,
                    output_dir=session_dir,
                    requested_duration_s=60,
                    started_at="2026-09-03T08:00:00+00:00",
                )
            finally:
                os.umask(previous_umask)

            root_mode = stat.S_IMODE(base_dir.stat().st_mode)
            session_mode = stat.S_IMODE(session_dir.stat().st_mode)
            catalog_mode = stat.S_IMODE(store.db_path.stat().st_mode)

        self.assertEqual(root_mode, 0o700)
        self.assertEqual(session_mode, 0o700)
        self.assertEqual(catalog_mode, 0o600)

    def test_default_recordings_directory_is_stable_for_source_and_installed_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            (source / "muse_sleep_lab").mkdir(parents=True)
            (source / "scripts").mkdir()
            (source / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
            source_default = default_recordings_dir(
                module_file=source / "muse_sleep_lab" / "paths.py",
                platform_name="darwin",
                home=root / "home",
                environ={},
            )
            installed_default = default_recordings_dir(
                module_file=root / "site-packages" / "muse_sleep_lab" / "paths.py",
                platform_name="darwin",
                home=root / "home",
                environ={},
            )
            overridden = default_recordings_dir(
                module_file=root / "site-packages" / "muse_sleep_lab" / "paths.py",
                platform_name="darwin",
                home=root / "home",
                environ={RECORDINGS_DIR_ENV: str(root / "custom")},
            )

        self.assertEqual(source_default, source.resolve() / "recordings")
        self.assertEqual(installed_default, root / "home" / "Library" / "Application Support" / "Muse Sleep Lab" / "recordings")
        self.assertEqual(overridden, root / "custom")

    def test_session_state_contract_rejects_unknown_states_and_invalid_transitions(self) -> None:
        self.assertEqual(validate_session_state(" RECORDING "), "recording")
        self.assertEqual(validate_session_transition("starting", "recording"), "recording")
        self.assertEqual(validate_session_transition("recording", "assembling"), "assembling")
        self.assertEqual(validate_session_transition("assembling", "finished"), "finished")
        self.assertEqual(validate_session_transition("finished", "failed"), "failed")

        with self.assertRaises(ValueError):
            validate_session_state("created")
        with self.assertRaises(ValueError):
            validate_session_transition("failed", "recording")

    def test_store_validates_session_status_on_create_and_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            session_dir = Path(tmp) / "session"

            with self.assertRaises(ValueError):
                store.create_session(
                    session_id="bad",
                    label="sleep",
                    board="synthetic",
                    board_id=-1,
                    preset=None,
                    output_dir=session_dir,
                    requested_duration_s=60,
                    started_at="2026-05-27T18:00:00+00:00",
                    status="created",
                )
            store.create_session(
                session_id="session",
                label="sleep",
                board="synthetic",
                board_id=-1,
                preset=None,
                output_dir=session_dir,
                requested_duration_s=60,
                started_at="2026-05-27T18:00:00+00:00",
                status="starting",
            )

            with self.assertRaises(ValueError):
                store.update_session("session", status="finished")
            store.update_session("session", status="recording")
            store.update_session("session", status="assembling")
            store.update_session("session", status="finished")
            session = store.get_session("session")

        self.assertEqual(session["status"], "finished")

    def test_store_rejects_unknown_mutable_session_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            session_dir = Path(tmp) / "session"
            store.create_session(
                session_id="session",
                label="sleep",
                board="synthetic",
                board_id=-1,
                preset=None,
                output_dir=session_dir,
                requested_duration_s=60,
                started_at="2026-05-27T18:00:00+00:00",
            )

            with self.assertRaisesRegex(ValueError, "Unknown mutable session fields: bogus"):
                store.update_session("session", **{"bogus": "value"})

            session = store.get_session("session")

        self.assertEqual(session["status"], "starting")

    def test_session_manifest_and_artifact_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            session_dir = Path(tmp) / "session"
            store.create_session(
                session_id="session",
                label="sleep",
                board="synthetic",
                board_id=-1,
                preset=None,
                output_dir=session_dir,
                requested_duration_s=60,
                started_at="2026-05-27T18:00:00+00:00",
            )
            artifact = session_dir / "brainflow_eeg.csv.gz"
            artifact.write_text("1,2,3\n", encoding="utf-8")
            store.add_artifact("session", Artifact("brainflow_eeg_csv", str(artifact)))

            session = store.get_session("session")
            manifest = json.loads((session_dir / "manifest.json").read_text(encoding="utf-8"))

            self.assertIsNotNone(session)
            self.assertEqual(session["artifacts"][0]["kind"], "brainflow_eeg_csv")
            first_revision = session["artifact_revision"]
            self.assertEqual(first_revision, session["artifactRevision"])
            self.assertEqual(session["status"], "starting")
            late_artifact = session_dir / "metadata.json"
            late_artifact.write_text("{}\n", encoding="utf-8")
            store.add_artifact("session", Artifact("metadata", str(late_artifact)))
            updated = store.get_session("session")
            self.assertEqual(updated["status"], "starting")
            self.assertGreater(updated["artifact_revision"], first_revision)
            catalog = store.list_sessions()[0]
            self.assertEqual(catalog["artifact_revision"], updated["artifact_revision"])
            self.assertEqual(manifest["session"]["id"], "session")

    def test_concurrent_manifest_writes_cannot_restore_an_older_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first_store = LabStore(Path(tmp))
            second_store = LabStore(Path(tmp))
            session_dir = Path(tmp) / "session"
            first_store.create_session(
                session_id="session",
                label="initial",
                board="synthetic",
                board_id=-1,
                preset=None,
                output_dir=session_dir,
                requested_duration_s=60,
                started_at="2026-05-27T18:00:00+00:00",
            )
            first_snapshot_ready = Event()
            release_first_write = Event()
            real_atomic_write = write_json_atomically

            def delay_first_snapshot(path: Path, payload: dict[str, object]) -> None:
                session = payload.get("session")
                if isinstance(session, dict) and session.get("label") == "first":
                    first_snapshot_ready.set()
                    self.assertTrue(release_first_write.wait(timeout=5))
                real_atomic_write(path, payload)

            first = Thread(target=first_store.update_session, args=("session",), kwargs={"label": "first"})
            second = Thread(target=second_store.update_session, args=("session",), kwargs={"label": "second"})
            with mock.patch("muse_sleep_lab.storage.write_json_atomically", side_effect=delay_first_snapshot):
                first.start()
                self.assertTrue(first_snapshot_ready.wait(timeout=5))
                second.start()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    current = second_store.get_session_without_manifest("session")
                    if current is not None and current["label"] == "second":
                        break
                    time.sleep(0.01)
                else:
                    self.fail("Second catalog mutation did not commit")
                release_first_write.set()
                first.join(timeout=5)
                second.join(timeout=5)

            manifest = json.loads((session_dir / "manifest.json").read_text(encoding="utf-8"))

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(manifest["session"]["label"], "second")

    def test_reconcile_session_catalog_repairs_file_db_and_manifest_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            session_dir = Path(tmp) / "session"
            store.create_session(
                session_id="session",
                label="sleep",
                board="synthetic",
                board_id=-1,
                preset=None,
                output_dir=session_dir,
                requested_duration_s=60,
                started_at="2026-05-27T18:00:00+00:00",
                status="starting",
            )
            store.update_session("session", status="recording")
            store.update_session("session", status="finished")
            eeg_csv = session_dir / "brainflow_eeg.csv.gz"
            eeg_csv.write_text("1,2,3\n", encoding="utf-8")
            missing = session_dir / "missing.edf"
            store.add_artifact("session", Artifact("eeg_edf", str(missing)))
            revision_before_reconcile = store.get_session("session")["artifact_revision"]
            (session_dir / "manifest.json").write_text(json.dumps({"session": {"id": "wrong", "artifacts": []}}), encoding="utf-8")

            result = store.reconcile_session_catalog("session")
            session = store.get_session("session")
            revision_after_reconcile = session["artifact_revision"]
            store.reconcile_session_catalog("session")
            revision_after_noop = store.get_session("session")["artifact_revision"]
            manifest = json.loads((session_dir / "manifest.json").read_text(encoding="utf-8"))

        artifact_kinds = [artifact["kind"] for artifact in session["artifacts"]]
        manifest_kinds = [artifact["kind"] for artifact in manifest["session"]["artifacts"]]
        self.assertIn("brainflow_eeg_csv", result["added"])
        self.assertIn("eeg_edf", result["removed"])
        self.assertIn("brainflow_eeg_csv", artifact_kinds)
        self.assertNotIn("eeg_edf", artifact_kinds)
        self.assertEqual(manifest["session"]["id"], "session")
        self.assertIn("brainflow_eeg_csv", manifest_kinds)
        self.assertNotIn("eeg_edf", manifest_kinds)
        self.assertGreater(revision_after_reconcile, revision_before_reconcile)
        self.assertEqual(revision_after_noop, revision_after_reconcile)

    def test_reconcile_session_catalog_repairs_same_kind_stale_path_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            session_dir = Path(tmp) / "session"
            store.create_session(
                session_id="session",
                label="sleep",
                board="synthetic",
                board_id=-1,
                preset=None,
                output_dir=session_dir,
                requested_duration_s=60,
                started_at="2026-05-27T18:00:00+00:00",
                status="starting",
            )
            store.update_session("session", status="recording")
            store.update_session("session", status="finished")
            stale = session_dir / "old-brainflow-eeg.csv"
            store.add_artifact("session", Artifact("brainflow_eeg_csv", str(stale)))
            canonical = session_dir / "brainflow_eeg.csv.gz"
            canonical.write_text("1,2,3\n", encoding="utf-8")

            result = store.reconcile_session_catalog("session")
            session = store.get_session("session")
            second = store.reconcile_session_catalog("session")

        eeg_artifacts = [artifact for artifact in session["artifacts"] if artifact["kind"] == "brainflow_eeg_csv"]
        self.assertEqual(result["removed"], ["brainflow_eeg_csv"])
        self.assertEqual(result["added"], ["brainflow_eeg_csv"])
        self.assertEqual(len(eeg_artifacts), 1)
        self.assertEqual(eeg_artifacts[0]["path"], str(canonical.resolve()))
        self.assertEqual(second["added"], [])
        self.assertEqual(second["removed"], [])

    def test_fail_stale_recordings_updates_session_job_and_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            session_dir = Path(tmp) / "session"
            store.create_session(
                session_id="session",
                label="sleep",
                board="synthetic",
                board_id=-1,
                preset=None,
                output_dir=session_dir,
                requested_duration_s=60,
                started_at="2026-05-27T18:00:00+00:00",
                status="recording",
            )
            store.upsert_job(
                job_id="session:record",
                session_id="session",
                kind="recording",
                lane="acquisition",
                title="Recording",
                status="running",
            )

            stale = store.fail_stale_recordings("restart")
            session = store.get_session("session")
            manifest = json.loads((session_dir / "manifest.json").read_text(encoding="utf-8"))

            self.assertEqual(stale, ["session"])
            self.assertEqual(session["status"], "failed")
            self.assertEqual(session["jobs"][0]["status"], "failed")
            self.assertEqual(manifest["session"]["status"], "failed")

    def test_logical_nights_group_restarted_recording_parts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            part1_dir = Path(tmp) / "part-1"
            part2_dir = Path(tmp) / "part-2"
            store.create_session(
                session_id="part-1",
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=part1_dir,
                requested_duration_s=7200,
                started_at="2026-06-01T05:00:00+00:00",
                status="recording",
            )
            store.update_session(
                "part-1",
                status="failed",
                stopped_at="2026-06-01T06:00:00+00:00",
                actual_duration_s=3540,
                error="stream stalled",
            )
            store.upsert_job(
                job_id="part-1:record",
                session_id="part-1",
                kind="recording",
                lane="acquisition",
                title="Recording",
                status="failed",
                result={
                    "restarted_as": "part-2",
                    "capture_chain_file": str(part1_dir / "capture_chain.jsonl"),
                    "child_returncode": 75,
                    "timing": {
                        "startup_phase": "found_device_no_default_eeg",
                        "startup_phase_elapsed_s": 10.25,
                    },
                },
                error="stream stalled",
            )
            store.create_session(
                session_id="part-2",
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=part2_dir,
                requested_duration_s=3600,
                started_at="2026-06-01T06:00:12+00:00",
                status="recording",
            )
            store.update_session(
                "part-2",
                status="finished",
                stopped_at="2026-06-01T07:00:00+00:00",
                actual_duration_s=3588,
            )
            for session_id, session_dir in (("part-1", part1_dir), ("part-2", part2_dir)):
                artifact_path = session_dir / "metadata.json"
                artifact_path.write_text("{}\n", encoding="utf-8")
                store.add_artifact(session_id, Artifact("metadata", str(artifact_path)))

            payload = store.list_sessions_with_logical_nights()
            limited_payload = store.list_sessions_with_logical_nights(limit=1)
            jobs = store.list_jobs()
            session = store.get_session("part-1")
            nights = payload["nights"]
            sessions = {session["id"]: session for session in payload["sessions"]}

        self.assertEqual(len(nights), 1)
        self.assertEqual(nights[0]["id"], "part-1")
        self.assertEqual(nights[0]["status"], "fragmented")
        self.assertEqual(nights[0]["part_session_ids"], ["part-1", "part-2"])
        self.assertEqual(nights[0]["part_count"], 2)
        self.assertEqual(nights[0]["artifact_revision"], 2)
        self.assertEqual(nights[0]["artifactRevision"], 2)
        self.assertEqual(nights[0]["failed_part_count"], 1)
        self.assertEqual(nights[0]["report_session_id"], "part-2")
        self.assertEqual(nights[0]["report_url"], "/api/nights/part-1/report")
        self.assertNotIn("part_report_url", nights[0])
        self.assertEqual([part["id"] for part in nights[0]["part_summaries"]], ["part-1", "part-2"])
        self.assertNotIn("report_url", nights[0]["part_summaries"][0])
        self.assertEqual(nights[0]["restart_events"][0]["session_id"], "part-1")
        self.assertEqual(nights[0]["restart_events"][0]["restarted_as"], "part-2")
        self.assertEqual(nights[0]["restart_events"][0]["capture_chain_file"], str((part1_dir / "capture_chain.jsonl").resolve()))
        self.assertEqual(nights[0]["restart_events"][0]["child_returncode"], 75)
        self.assertEqual(nights[0]["restart_events"][0]["timing"]["startup_phase_elapsed_s"], 10.25)
        self.assertEqual(nights[0]["part_summaries"][0]["restart_event"], nights[0]["restart_events"][0])
        self.assertEqual([part["id"] for part in limited_payload["nights"][0]["part_summaries"]], ["part-1", "part-2"])
        self.assertEqual(limited_payload["nights"][0]["part_session_ids"], ["part-1", "part-2"])
        self.assertEqual(limited_payload["nights"][0]["restart_events"][0]["restarted_as"], "part-2")
        self.assertEqual(sessions["part-2"]["logical_night_id"], "part-1")
        self.assertEqual(sessions["part-2"]["logical_report_session_id"], "part-2")
        self.assertEqual(jobs[0]["restarted_as"], "part-2")
        self.assertEqual(jobs[0]["restart_timing"]["startup_phase"], "found_device_no_default_eeg")
        self.assertEqual(jobs[0]["recording_restart"]["capture_chain_file"], str((part1_dir / "capture_chain.jsonl").resolve()))
        self.assertEqual(jobs[0]["result"]["restarted_as"], "part-2")
        self.assertEqual(session["jobs"][0]["recording_restart"]["restarted_as"], "part-2")

    def test_logical_night_recorded_duration_uses_verified_capture_for_failed_parts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            store.create_session(
                session_id="part-1",
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=Path(tmp) / "part-1",
                requested_duration_s=7200,
                started_at="2026-06-01T05:00:00+00:00",
                status="recording",
            )
            store.update_session("part-1", status="failed", stopped_at="2026-06-01T06:00:00+00:00", actual_duration_s=1200)
            store.upsert_job(
                job_id="part-1:record",
                session_id="part-1",
                kind="recording",
                lane="acquisition",
                title="Recording",
                status="failed",
                result={"restarted_as": "part-2"},
            )
            store.create_session(
                session_id="part-2",
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=Path(tmp) / "part-2",
                requested_duration_s=6000,
                started_at="2026-06-01T06:00:10+00:00",
                status="recording",
            )

            night = store.list_logical_nights()[0]

        self.assertEqual(night["status"], "recording")
        self.assertEqual(night["recorded_duration_s"], 0)
        self.assertEqual(night["wall_recorded_duration_s"], 1200)
        self.assertEqual(night["coverage_basis"], "verified_eeg_capture_duration")

    def test_reconcile_terminal_recording_jobs_fails_empty_finished_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            session_dir = Path(tmp) / "session"
            store.create_session(
                session_id="session",
                label="sleep",
                board="muse-s-athena",
                board_id=67,
                preset="p1041",
                output_dir=session_dir,
                requested_duration_s=60,
                started_at="2026-05-27T18:00:00+00:00",
                status="finished",
            )
            store.upsert_job(
                job_id="session:record",
                session_id="session",
                kind="recording",
                lane="acquisition",
                title="Recording",
                status="running",
            )

            changed = store.reconcile_terminal_recording_jobs()
            session = store.get_session("session")

            self.assertEqual(changed, ["session"])
            self.assertEqual(session["status"], "failed")
            self.assertEqual(session["jobs"][0]["status"], "failed")
            self.assertIn("No EEG samples", session["error"])

    def test_restart_cancels_stale_background_jobs_without_touching_recordings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            store.upsert_job(
                job_id="analysis-running",
                kind="analysis",
                lane="analysis",
                title="Analysis",
                status="running",
            )
            store.upsert_job(
                job_id="recording-running",
                kind="recording",
                lane="acquisition",
                title="Recording",
                status="running",
            )

            changed = store.cancel_stale_background_jobs("backend restarted")
            jobs = {job["id"]: job for job in store.list_jobs()}

        self.assertEqual(changed, [{"id": "analysis-running", "session_id": None, "title": "Analysis"}])
        self.assertEqual(jobs["analysis-running"]["status"], "cancelled")
        self.assertEqual(jobs["analysis-running"]["error"], "backend restarted")
        self.assertEqual(jobs["recording-running"]["status"], "running")


class SessionMetadataTests(unittest.TestCase):
    def test_recorder_write_preserves_error_appended_from_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "session"
            recorder_error = {
                "at": "2026-09-02T01:00:00+00:00",
                "stage": "recorder",
                "error": "drain warning",
            }
            stale_recorder_metadata = {
                "session_id": "session",
                "phase": "recording",
                "errors": [recorder_error],
            }
            write_session_metadata(session_dir, stale_recorder_metadata)
            append_session_metadata_error(session_dir, "watchdog", "process stalled")

            stale_recorder_metadata["phase"] = "failed"
            write_session_metadata(session_dir, stale_recorder_metadata)

            metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))

        self.assertEqual(metadata["phase"], "failed")
        self.assertEqual([entry["stage"] for entry in metadata["errors"]], ["recorder", "watchdog"])

    def test_concurrent_metadata_error_appends_do_not_lose_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "session"
            write_session_metadata(session_dir, {"session_id": "session", "errors": []})
            barrier = Barrier(9)

            def append_error(index: int) -> None:
                barrier.wait()
                append_session_metadata_error(session_dir, f"watchdog_{index}", f"error {index}")

            threads = [Thread(target=append_error, args=(index,)) for index in range(8)]
            for thread in threads:
                thread.start()
            barrier.wait()
            for thread in threads:
                thread.join(timeout=5)

            metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(
            {entry["stage"] for entry in metadata["errors"]},
            {f"watchdog_{index}" for index in range(8)},
        )


class QualityTests(unittest.TestCase):
    def test_quality_scores_flatline_as_no_signal(self) -> None:
        result = score_channel(np.zeros(256), "AF7")

        self.assertEqual(result.quality, "no_signal")

    def test_quality_scores_clean_signal(self) -> None:
        t = np.arange(512) / 256
        data = 25 * np.sin(2 * np.pi * 10 * t)

        result = score_channel(data, "AF7")

        self.assertIn(result.quality, {"good", "fair"})
        self.assertGreater(result.score, 0.4)

    def test_summarize_quality_uses_channel_names(self) -> None:
        summary = summarize_quality(np.vstack([np.zeros(128), np.ones(128)]), ["TP9", "AF7"])

        self.assertEqual([row["channel"] for row in summary], ["TP9", "AF7"])


class RecordingTests(unittest.TestCase):
    def test_recorder_defaults_to_primary_muse_s_path(self) -> None:
        config = RecorderConfig(session_id="session", output_dir=Path("recordings"))

        self.assertEqual(config.board, "muse-s")
        self.assertEqual(preset_for(config.board, config.preset), "p61")

    def test_build_params_sets_timeout(self) -> None:
        config = RecorderConfig(session_id="session", output_dir=Path("recordings"), board="muse-s", serial_number="MuseS-1234", timeout_s=20.0)

        params = build_params(config)

        self.assertEqual(params.serial_number, "MuseS-1234")
        self.assertEqual(params.timeout, 20)
        self.assertEqual(params.other_info, "preset=p61")

    def test_record_process_command_passes_timeout_to_subprocess(self) -> None:
        config = RecorderConfig(session_id="session", output_dir=Path("recordings"), label="sleep", board="muse-s", timeout_s=22.0, safety_cap_s=1800)

        command = _record_process_command(config, Path("recordings"))

        self.assertIn("--timeout-s", command)
        self.assertEqual(command[command.index("--timeout-s") + 1], "22.0")
        self.assertNotIn("--minutes", command)
        self.assertEqual(command[command.index("--safety-cap-s") + 1], "1800.0")

    def test_muse_s_bled_board_uses_p61_preset(self) -> None:
        self.assertGreater(board_id_for("muse-s-bled"), 0)
        self.assertEqual(preset_for("muse-s-bled", None), "p61")
        self.assertEqual(preset_for("muse-s-bled", "p21"), "p21")

    def test_preflight_report_includes_static_board_channel_data(self) -> None:
        report = build_preflight_report()
        boards = {board["board"]: board for board in report["boards"]}

        self.assertEqual(report["defaults"]["board"], "muse-s")
        self.assertEqual(report["defaults"]["preset"], "p61")
        self.assertIn(report["bluetooth"]["status"], {"launcher_active", "launcher_available_inactive", "launcher_missing", "unsupported_platform"})
        self.assertIn("does not scan", report["bluetooth"]["note"])
        self.assertIn("aisleep", report)
        self.assertIn("ready", report["aisleep"])
        self.assertIn("status", report["aisleep"])
        self.assertNotIn("spike_dir", report["aisleep"])
        self.assertNotIn("python", report["aisleep"])
        self.assertNotIn("runner", report["aisleep"])
        self.assertNotIn("missing", report["aisleep"])
        self.assertIn("version", report["brainflow"])
        self.assertIn("muse-s", boards)
        self.assertEqual(boards["muse-s"]["board_id"], board_id_for("muse-s"))
        self.assertIn("default", boards["muse-s"]["channel_map"])
        self.assertIn("auxiliary", boards["muse-s"]["channel_map"])
        self.assertIn("ancillary", boards["muse-s"]["channel_map"])
        self.assertIn("eeg_channels", boards["muse-s"]["channel_map"]["default"])
        self.assertNotIn("python_executable", report["platform"])
        self.assertNotIn("launcher_app", report["bluetooth"])
        self.assertIn("static_usable", boards["muse-s"])
        self.assertIn("support_category", boards["muse-s"])

    def test_preflight_board_facts_distinguish_support_and_transport(self) -> None:
        boards = {board["board"]: board for board in build_preflight_report()["boards"]}

        self.assertEqual(boards["muse-s"]["support_category"], "primary")
        self.assertEqual(boards["muse-s-athena"]["support_category"], "diagnostic")
        self.assertEqual(boards["muse-s-bled"]["support_category"], "dongle-dependent")
        self.assertEqual(boards["synthetic-headband"]["support_category"], "synthetic")
        self.assertEqual(boards["synthetic"]["support_category"], "synthetic")
        self.assertEqual(boards["muse-s"]["connection_kind"], "native_bluetooth")
        self.assertEqual(boards["muse-s-athena"]["connection_kind"], "native_bluetooth")
        self.assertEqual(boards["muse-s-bled"]["connection_kind"], "bled112_dongle")
        self.assertEqual(boards["synthetic"]["connection_kind"], "synthetic")
        for board in boards.values():
            self.assertEqual(board["available"], board["board_id"] is not None)
            self.assertEqual(board["static_usable"], bool(board["sampling_rate_hz"] and board["eeg_channel_count"]))

    def test_preflight_launcher_context_is_truthful_without_exposing_its_path(self) -> None:
        with mock.patch.dict(os.environ, {"MUSE_SLEEP_LAB_LAUNCHED_BY_APP": "1"}, clear=True):
            active = recording_module._static_bluetooth_readiness("Darwin")
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(Path, "exists", return_value=True),
        ):
            available = recording_module._static_bluetooth_readiness("Darwin")
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(Path, "exists", return_value=False),
        ):
            missing = recording_module._static_bluetooth_readiness("Darwin")

        self.assertEqual((active["status"], active["launcher_context"], active["ready"]), ("launcher_active", "active", True))
        self.assertEqual(
            (available["status"], available["launcher_context"], available["ready"]),
            ("launcher_available_inactive", "available_inactive", False),
        )
        self.assertEqual((missing["status"], missing["launcher_context"], missing["ready"]), ("launcher_missing", "missing", False))
        for state in (active, available, missing):
            self.assertNotIn("launcher_app", state)
            self.assertIn("does not scan or connect", state["note"])

    def test_stream_buffer_is_independent_of_safety_cap(self) -> None:
        thirty_minute_cap = stream_buffer_samples(board_id_for("muse-s-athena"))
        twelve_hour_cap = stream_buffer_samples(board_id_for("muse-s-athena"))

        self.assertEqual(thirty_minute_cap, 256 * 3 * 60)
        self.assertEqual(twelve_hour_cap, thirty_minute_cap)

    def test_eeg_coverage_flags_frozen_long_capture(self) -> None:
        sfreq = 256
        sample_count = int(44.6 * sfreq)
        data = np.zeros((10, sample_count))
        data[6, :] = np.arange(sample_count) / sfreq
        metadata = {
            "actual_duration_s": 2400,
            "requested_duration_s": 2400,
            "channel_map": {"default": {"sampling_rate_hz": sfreq, "timestamp_channel": [6]}},
        }

        summary = eeg_capture_summary(data, board_id_for("muse-s"), metadata)
        error = eeg_coverage_error(summary)

        self.assertAlmostEqual(summary["eeg_capture_duration_s"], 44.598, places=2)
        self.assertLess(summary["coverage_fraction"], 0.02)
        self.assertIsNotNone(error)
        self.assertIn("recording likely froze", error)

    def test_eeg_coverage_uses_flat_timestamp_as_zero_duration(self) -> None:
        sfreq = 256
        data = np.zeros((10, sfreq * 90))
        data[6, :] = 123.0
        metadata = {
            "actual_duration_s": 90,
            "channel_map": {"default": {"sampling_rate_hz": sfreq, "timestamp_channel": [6]}},
        }

        summary = eeg_capture_summary(data, board_id_for("muse-s"), metadata)

        self.assertEqual(summary["eeg_capture_duration_s"], 0.0)
        self.assertIn("recording likely froze", eeg_coverage_error(summary) or "")

    def test_eeg_coverage_can_use_assembled_segment_counts(self) -> None:
        metadata = {
            "actual_duration_s": 600,
            "channel_map": {"default": {"sampling_rate_hz": 256, "timestamp_channel": [6]}},
        }

        summary = eeg_capture_summary_from_counts(600 * 256, board_id_for("muse-s"), metadata)

        self.assertEqual(summary["eeg_capture_duration_s"], 600.0)
        self.assertIsNone(eeg_coverage_error(summary))

    def test_stream_stall_error_fails_no_samples_after_timeout(self) -> None:
        error = _stream_stall_error(
            elapsed=121.0,
            durable_default_samples=0,
            last_default_sample_elapsed=None,
        )

        self.assertIsNotNone(error)
        self.assertIn("no durable samples", error or "")

    def test_stream_stall_error_fails_stagnant_sample_count(self) -> None:
        error = _stream_stall_error(
            elapsed=300.0,
            durable_default_samples=195252,
            last_default_sample_elapsed=170.0,
        )

        self.assertIsNotNone(error)
        self.assertIn("stalled", error or "")
        self.assertIn("195252", error or "")

    def test_stream_stall_error_allows_recent_samples(self) -> None:
        error = _stream_stall_error(
            elapsed=300.0,
            durable_default_samples=195252,
            last_default_sample_elapsed=290.0,
        )

        self.assertIsNone(error)

    def test_stream_stall_timeout_preempts_parent_watchdog(self) -> None:
        self.assertLess(STREAM_STALL_TIMEOUT_S, RECORD_PROCESS_STALL_TIMEOUT_S)
        error = _stream_stall_error(
            elapsed=30.1,
            durable_default_samples=195252,
            last_default_sample_elapsed=15.0,
        )

        self.assertIsNotNone(error)
        self.assertIn("15.1s", error or "")

    def test_eeg_stream_integrity_fails_any_stalled_recording(self) -> None:
        metadata = {
            "errors": [
                {
                    "at": "2026-05-29T14:35:58Z",
                    "stage": "stream_stall",
                    "error": "EEG stream stalled for 122.1s after capturing 582828 samples.",
                }
            ]
        }

        error = eeg_stream_integrity_error(metadata)

        self.assertIsNotNone(error)
        self.assertIn("capture was not continuous", error or "")

    def test_eeg_stream_integrity_allows_clean_recording(self) -> None:
        self.assertIsNone(eeg_stream_integrity_error({"errors": []}))

    def test_real_muse_stall_exits_for_parent_recovery_without_cleanup(self) -> None:
        class FakeMuseBoard:
            def __init__(self) -> None:
                self.stop_calls = 0
                self.release_calls = 0

            def prepare_session(self) -> None:
                pass

            def start_stream(self, num_samples: int | None = None) -> None:
                del num_samples

            def is_prepared(self) -> bool:
                return True

            def stop_stream(self) -> None:
                self.stop_calls += 1

            def release_session(self) -> None:
                self.release_calls += 1

            def get_current_board_data(self, num_samples: int, preset=BrainFlowPresets.DEFAULT_PRESET) -> np.ndarray:
                del num_samples
                return self.get_board_data(preset)

            def get_board_data(self, preset) -> np.ndarray:
                if preset == BrainFlowPresets.DEFAULT_PRESET:
                    samples = 512
                    t = np.arange(samples) / 256
                    data = np.zeros((10, samples))
                    data[1, :] = 20 * np.sin(2 * np.pi * 10 * t)
                    data[2, :] = 18 * np.sin(2 * np.pi * 8 * t)
                    data[3, :] = 15 * np.sin(2 * np.pi * 6 * t)
                    data[4, :] = 12 * np.sin(2 * np.pi * 12 * t)
                    data[9, :] = t
                    return data
                return np.empty((0, 0))

        class FakeClock:
            def __init__(self) -> None:
                self.values = iter([100.0, 102.1, 102.1, 102.1, 102.1])
                self.last = 102.1

            def __call__(self) -> float:
                try:
                    self.last = next(self.values)
                except StopIteration:
                    pass
                return self.last

        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            board = FakeMuseBoard()
            config = RecorderConfig(
                session_id="real-stall-parent-exit",
                label="sleep",
                board="muse-s",
                minutes=10,
                output_dir=store.base_dir,
                preset="p61",
                checkpoint_interval_s=10,
            )
            with (
                mock.patch.object(recording_module, "_create_recording_board", return_value=board),
                mock.patch.object(recording_module.BoardShim, "enable_dev_board_logger"),
                mock.patch.object(recording_module, "_stream_stall_error", return_value="EEG stream stalled for 15.0s."),
                mock.patch.object(recording_module.time, "monotonic", side_effect=FakeClock()),
                mock.patch.object(recording_module.time, "sleep"),
            ):
                with self.assertRaises(SystemExit) as raised:
                    record_session(config, store)

            session_dir = store.base_dir / config.session_id
            metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
            session = store.get_session(config.session_id)

        self.assertEqual(raised.exception.code, PARENT_RECOVERY_EXIT_CODE)
        self.assertEqual(board.stop_calls, 0)
        self.assertEqual(board.release_calls, 0)
        self.assertEqual(session["status"], "failed")
        self.assertTrue(any(item.get("stage") == PARENT_RECOVERY_STAGE for item in metadata["errors"]))

    def test_checkpoint_merge_keeps_unique_timestamp_span(self) -> None:
        sfreq = 10
        metadata = {
            "actual_duration_s": 120,
            "channel_map": {"default": {"sampling_rate_hz": sfreq, "timestamp_channel": [6]}},
        }

        def segment(start_s: int, stop_s: int) -> np.ndarray:
            timestamps = np.arange(start_s * sfreq, stop_s * sfreq) / sfreq
            data = np.zeros((10, timestamps.size))
            data[6, :] = timestamps
            return data

        final_data = segment(90, 120)
        checkpoints = [segment(0, 45), segment(30, 75), segment(60, 105)]

        merged = _merge_board_data_by_timestamp(final_data, checkpoints, board_id_for("muse-s"), metadata)
        summary = eeg_capture_summary(merged, board_id_for("muse-s"), metadata)

        self.assertEqual(merged.shape[1], 120 * sfreq)
        self.assertGreater(summary["coverage_fraction"], 0.99)

    def test_durable_drain_writes_segment_files_and_index_without_manifest_churn(self) -> None:
        class FakeBoard:
            def __init__(self) -> None:
                default = np.zeros((10, 20))
                default[9, :] = np.arange(20) / 10
                auxiliary = np.ones((3, 5))
                ancillary = np.full((4, 6), 2.0)
                self.by_preset = {
                    0: default,
                    1: auxiliary,
                    2: ancillary,
                }

            def get_board_data(self, preset) -> np.ndarray:
                return self.by_preset.get(int(preset.value), np.empty((0, 0)))

        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "session"
            store = LabStore(Path(tmp) / "recordings")
            store.create_session(
                session_id="session",
                label="sleep",
                board="synthetic",
                board_id=board_id_for("synthetic"),
                preset=None,
                output_dir=session_dir,
                requested_duration_s=600,
                started_at="2026-05-28T18:00:00+00:00",
            )
            metadata = {"channel_map": channel_map(board_id_for("synthetic")), "errors": [], "preset": "synthetic-night"}

            result = _drain_and_write_segments(
                board=FakeBoard(),
                board_id=board_id_for("synthetic"),
                session_dir=session_dir,
                session_id="session",
                duration_s=600,
                elapsed=10.0,
                store=store,
                metadata=metadata,
                default_index=0,
                auxiliary_index=0,
                ancillary_index=0,
            )
            index_lines = (session_dir / "segments" / "segment_index.jsonl").read_text(encoding="utf-8").splitlines()
            path_exists = {
                path_key: [path.exists() for path in result[path_key]]
                for path_key in ["default_paths", "auxiliary_paths", "ancillary_paths"]
            }

        self.assertEqual(result["default_index"], 1)
        self.assertEqual(result["auxiliary_index"], 1)
        self.assertEqual(result["ancillary_index"], 1)
        self.assertEqual(result["default_sample_count"], 20)
        self.assertEqual(result["default_last_timestamp"], 1.9)
        self.assertEqual(result["auxiliary_sample_count"], 5)
        self.assertEqual(result["ancillary_sample_count"], 6)
        self.assertEqual(len(index_lines), 3)
        for path_key in ["default_paths", "auxiliary_paths", "ancillary_paths"]:
            self.assertEqual(len(result[path_key]), 1)
            self.assertEqual(path_exists[path_key], [True])
        first_index = json.loads(index_lines[0])
        self.assertEqual(first_index["stream_kind"], "default")
        self.assertTrue(first_index["complete"])
        self.assertEqual(first_index["sample_count"], 20)
        self.assertEqual(first_index["source"], "get_board_data_drain")
        self.assertEqual(first_index["schema_version"], 1)
        self.assertEqual(first_index["session_id"], "session")
        self.assertEqual(first_index["segment_index"], 1)
        self.assertEqual(first_index["board_id"], board_id_for("synthetic"))
        self.assertEqual(first_index["channel_map_version"], 1)
        self.assertEqual(first_index["relative_path"], "segments/default/brainflow_default_segment_000001.csv")
        self.assertEqual(first_index["row_count"], 10)
        self.assertEqual(first_index["sample_rate_hz"], 256.0)
        self.assertEqual(first_index["timestamp_row"], 9)
        self.assertEqual(first_index["timestamp_index"], 9)
        self.assertEqual(first_index["first_brainflow_timestamp"], 0.0)
        self.assertEqual(first_index["last_brainflow_timestamp"], 1.9)
        self.assertEqual(first_index["elapsed_start_s"], 9.922)
        self.assertEqual(first_index["elapsed_end_s"], 10.0)
        self.assertIn("created_at", first_index)
        self.assertEqual(first_index["acquisition_preset"], "synthetic-night")
        self.assertEqual(first_index["brainflow_preset_name"], "DEFAULT_PRESET")

    def test_segment_integrity_reports_orphan_durable_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "session"
            orphan = session_dir / "segments" / "default" / "brainflow_default_segment_000001.csv"
            orphan.parent.mkdir(parents=True)
            orphan.write_text("orphan", encoding="utf-8")
            metadata: dict[str, object] = {"errors": []}

            integrity = reconcile_segment_integrity(session_dir, metadata)

        self.assertEqual(integrity["status"], "failed")
        self.assertEqual(integrity["orphan_segment_count"], 1)
        self.assertIsNotNone(segment_integrity_error(metadata))

    def test_index_append_failure_preserves_orphan_samples_for_failed_session_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            session_dir = _write_segment_index_only_session(store, "orphan-recovery")
            for path in (session_dir / "segments").glob("*/*.csv"):
                path.unlink()
            (session_dir / "segments" / "segment_index.jsonl").unlink()
            metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
            data = np.zeros((10, 512), dtype=np.float64)
            data[1:5, :] = 10.0
            data[9, :] = np.arange(512, dtype=np.float64) / 256.0

            with mock.patch.object(recording_module, "_append_segment_index", side_effect=OSError("disk append failed")):
                segment = recording_module._write_durable_segment(
                    data,
                    session_dir=session_dir,
                    stream_name="default",
                    segment_index=1,
                    duration_s=600,
                    elapsed=2.0,
                    board_id=board_id_for("synthetic"),
                    preset=BrainFlowPresets.DEFAULT_PRESET,
                    session_id="orphan-recovery",
                    metadata=metadata,
                )
            (session_dir / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")

            result = assemble_session_artifacts_from_segments(store, "orphan-recovery", reason="recover orphan")
            assembled = read_brainflow_file(session_dir / "brainflow_eeg.csv.gz")
            session = store.get_session("orphan-recovery")

        self.assertIsNotNone(segment)
        self.assertEqual(assembled.shape, (10, 512))
        self.assertEqual(result["segment_integrity"]["status"], "failed")
        self.assertEqual(result["segment_integrity"]["orphan_segment_count"], 1)
        self.assertEqual(session["status"], "failed")
        self.assertTrue(any(item.get("stage") == "segment_index:default" for item in metadata["errors"]))

    def test_segment_integrity_rejects_zero_byte_and_malformed_complete_segments(self) -> None:
        from brainflow.data_filter import DataFilter

        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            segment_dir = session_dir / "segments" / "default"
            segment_dir.mkdir(parents=True)
            valid = segment_dir / "brainflow_default_segment_000001.csv"
            zero = segment_dir / "brainflow_default_segment_000002.csv"
            malformed = segment_dir / "brainflow_default_segment_000003.csv"
            DataFilter.write_file(np.ones((2, 2), dtype=np.float64), str(valid), "w")
            zero.touch()
            malformed.write_text("not,a,brainflow,csv\n", encoding="utf-8")
            rows = [
                {"session_id": session_dir.name, "board_id": -1, "stream_kind": "default", "segment_index": 1, "relative_path": "segments/default/brainflow_default_segment_000001.csv", "complete": True},
                {"session_id": session_dir.name, "board_id": -1, "stream_kind": "default", "segment_index": 2, "relative_path": "segments/default/brainflow_default_segment_000002.csv", "complete": True},
                {"session_id": session_dir.name, "board_id": -1, "stream_kind": "default", "segment_index": 3, "relative_path": "segments/default/brainflow_default_segment_000003.csv", "complete": True},
            ]
            (session_dir / "segments" / "segment_index.jsonl").write_text(
                "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
            )
            metadata: dict[str, object] = {"errors": [], "session_id": session_dir.name, "board_id": -1}

            integrity = reconcile_segment_integrity(session_dir, metadata)

        self.assertEqual(integrity["status"], "failed")
        self.assertEqual(integrity["invalid_segment_count"], 2)
        self.assertTrue(any("empty segment file" in row["reason"] for row in integrity["invalid_segment_rows"]))
        self.assertIsNotNone(segment_integrity_error(metadata))

    def test_segment_integrity_rejects_duplicate_and_escaped_segment_paths(self) -> None:
        from brainflow.data_filter import DataFilter

        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            segment_dir = session_dir / "segments" / "default"
            segment_dir.mkdir(parents=True)
            valid = segment_dir / "brainflow_default_segment_000001.csv"
            outside = session_dir.parent / "outside.csv"
            DataFilter.write_file(np.ones((2, 2), dtype=np.float64), str(valid), "w")
            outside.write_text("outside", encoding="utf-8")
            rows = [
                {"session_id": session_dir.name, "board_id": -1, "stream_kind": "default", "segment_index": 1, "relative_path": "segments/default/brainflow_default_segment_000001.csv", "complete": True},
                {"session_id": session_dir.name, "board_id": -1, "stream_kind": "default", "segment_index": 1, "relative_path": "segments/default/brainflow_default_segment_000001.csv", "complete": True},
                {"session_id": session_dir.name, "board_id": -1, "stream_kind": "default", "segment_index": 3, "relative_path": "../outside.csv", "complete": True},
                {"stream_kind": "default", "segment_index": 2, "relative_path": "segments/default/brainflow_default_segment_000002.csv", "complete": True},
            ]
            (session_dir / "segments" / "segment_index.jsonl").write_text(
                "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
            )
            metadata: dict[str, object] = {"errors": [], "session_id": session_dir.name, "board_id": -1}

            integrity = reconcile_segment_integrity(session_dir, metadata)

        self.assertEqual(integrity["status"], "failed")
        self.assertEqual(integrity["duplicate_segment_count"], 1)
        self.assertEqual(integrity["invalid_index_row_count"], 2)
        self.assertIsNotNone(segment_integrity_error(metadata))

    def test_segment_integrity_rejects_symlink_without_path_boundary_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "session"
            segment_root = session_dir / "segments"
            segment_root.mkdir(parents=True)
            outside_dir = Path(tmp) / "outside-segments"
            outside_dir.mkdir()
            (outside_dir / "brainflow_default_segment_000001.csv").write_text("outside", encoding="utf-8")
            (segment_root / "default").symlink_to(outside_dir, target_is_directory=True)
            row = {"session_id": session_dir.name, "board_id": -1, "stream_kind": "default", "segment_index": 1, "relative_path": "segments/default/brainflow_default_segment_000001.csv", "complete": True}
            (session_dir / "segments" / "segment_index.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
            metadata: dict[str, object] = {"errors": [], "session_id": session_dir.name, "board_id": -1}

            integrity = reconcile_segment_integrity(session_dir, metadata)

            linked_index_session = Path(tmp) / "linked-index-session"
            linked_segment = (
                linked_index_session / "segments" / "default" / "brainflow_default_segment_000001.csv"
            )
            linked_segment.parent.mkdir(parents=True)
            linked_segment.write_text("local", encoding="utf-8")
            external_index = Path(tmp) / "external-index.jsonl"
            external_index.write_text(json.dumps(row) + "\n", encoding="utf-8")
            (linked_index_session / "segments" / "segment_index.jsonl").symlink_to(external_index)
            linked_metadata: dict[str, object] = {
                "errors": [],
                "session_id": linked_index_session.name,
                "board_id": -1,
            }
            linked_integrity = reconcile_segment_integrity(linked_index_session, linked_metadata)
            linked_paths = _complete_segment_paths(linked_index_session, linked_metadata)

            write_session = Path(tmp) / "linked-write-session"
            write_session.mkdir()
            outside_write = Path(tmp) / "outside-write"
            outside_write.mkdir()
            (write_session / "segments").symlink_to(outside_write, target_is_directory=True)
            write_metadata: dict[str, object] = {"errors": []}
            escaped_write = recording_module._write_durable_segment(
                np.ones((10, 4), dtype=np.float64),
                session_dir=write_session,
                stream_name="default",
                segment_index=1,
                duration_s=60,
                elapsed=1.0,
                board_id=board_id_for("synthetic"),
                preset=BrainFlowPresets.DEFAULT_PRESET,
                session_id=write_session.name,
                metadata=write_metadata,
            )
            outside_write_files = list(outside_write.iterdir())

            temp_link_session = Path(tmp) / "linked-temp-session"
            temp_segment_dir = temp_link_session / "segments" / "default"
            temp_segment_dir.mkdir(parents=True)
            external_temp = Path(tmp) / "external-temp.csv"
            external_temp.write_text("external temp unchanged", encoding="utf-8")
            legacy_temp = temp_segment_dir / ".brainflow_default_segment_000001.csv.tmp"
            legacy_temp.symlink_to(external_temp)
            temp_link_metadata: dict[str, object] = {"errors": []}
            temp_link_write = recording_module._write_durable_segment(
                np.ones((10, 4), dtype=np.float64),
                session_dir=temp_link_session,
                stream_name="default",
                segment_index=1,
                duration_s=60,
                elapsed=1.0,
                board_id=board_id_for("synthetic"),
                preset=BrainFlowPresets.DEFAULT_PRESET,
                session_id=temp_link_session.name,
                metadata=temp_link_metadata,
            )

            index_link_session = Path(tmp) / "linked-index-write-session"
            (index_link_session / "segments" / "default").mkdir(parents=True)
            external_write_index = Path(tmp) / "external-write-index.jsonl"
            external_write_index.write_text("external index unchanged\n", encoding="utf-8")
            (index_link_session / "segments" / "segment_index.jsonl").symlink_to(external_write_index)
            index_link_metadata: dict[str, object] = {"errors": []}
            index_link_write = recording_module._write_durable_segment(
                np.ones((10, 4), dtype=np.float64),
                session_dir=index_link_session,
                stream_name="default",
                segment_index=1,
                duration_s=60,
                elapsed=1.0,
                board_id=board_id_for("synthetic"),
                preset=BrainFlowPresets.DEFAULT_PRESET,
                session_id=index_link_session.name,
                metadata=index_link_metadata,
            )
            external_temp_text = external_temp.read_text(encoding="utf-8")
            temp_segment_exists = (temp_segment_dir / "brainflow_default_segment_000001.csv").exists()
            external_write_index_text = external_write_index.read_text(encoding="utf-8")
            index_segment_exists = (
                index_link_session / "segments" / "default" / "brainflow_default_segment_000001.csv"
            ).exists()

        self.assertEqual(integrity["status"], "failed")
        self.assertEqual(integrity["invalid_index_row_count"], 1)
        self.assertIn("symbolic link", integrity["invalid_segment_rows"][0]["reason"])
        self.assertEqual(linked_integrity["status"], "failed")
        self.assertEqual(linked_paths["default"], [])
        self.assertIsNone(escaped_write)
        self.assertEqual(outside_write_files, [])
        self.assertIn("symbolic link", str(write_metadata["errors"]))
        self.assertIsNone(temp_link_write)
        self.assertEqual(external_temp_text, "external temp unchanged")
        self.assertFalse(temp_segment_exists)
        self.assertIn("temporary target cannot be a symbolic link", str(temp_link_metadata["errors"]))
        self.assertIsNone(index_link_write)
        self.assertEqual(external_write_index_text, "external index unchanged\n")
        self.assertFalse(index_segment_exists)
        self.assertIn("segment index cannot be a symbolic link", str(index_link_metadata["errors"]))

    def test_final_csv_assembly_streams_segments_without_full_concatenate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            metadata: dict[str, object] = {"errors": []}
            first = session_dir / "segments" / "default" / "first.csv"
            second = session_dir / "segments" / "default" / "second.csv"
            first.parent.mkdir(parents=True)
            data_a = np.ones((3, 4), dtype=np.float64)
            data_b = np.full((3, 5), 2.0, dtype=np.float64)
            data_bad = np.ones((2, 3), dtype=np.float64)
            write_bad = session_dir / "segments" / "default" / "bad.csv"
            from brainflow.data_filter import DataFilter

            DataFilter.write_file(data_a, str(first), "w")
            DataFilter.write_file(data_bad, str(write_bad), "w")
            DataFilter.write_file(data_b, str(second), "w")

            summary = assemble_brainflow_csv(
                [first, write_bad, second],
                session_dir / "brainflow_eeg.csv.gz",
                metadata,
                "unit",
            )
            assembled = read_brainflow_file(session_dir / "brainflow_eeg.csv.gz")
            with mock.patch.object(
                capture_materialization_module,
                "_fsync_directory",
                side_effect=OSError("directory fsync failed"),
            ):
                failed_summary = assemble_brainflow_csv(
                    [first, second],
                    session_dir / "failed_brainflow_eeg.csv.gz",
                    metadata,
                    "publish-failure",
                )
            failed_output_exists = (session_dir / "failed_brainflow_eeg.csv.gz").exists()

        self.assertEqual(summary, {"row_count": 3, "sample_count": 9})
        self.assertEqual(assembled.shape, (3, 9))
        self.assertEqual(assembled[:, :4].tolist(), data_a.tolist())
        self.assertEqual(assembled[:, 4:].tolist(), data_b.tolist())
        self.assertIn("did not match", str(metadata["errors"]))
        self.assertEqual(failed_summary, {"row_count": 0, "sample_count": 0})
        self.assertFalse(failed_output_exists)

    def test_final_csv_assembly_reports_heartbeat_progress(self) -> None:
        from brainflow.data_filter import DataFilter

        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            metadata: dict[str, object] = {"errors": []}
            first = session_dir / "segments" / "default" / "first.csv"
            second = session_dir / "segments" / "default" / "second.csv"
            first.parent.mkdir(parents=True)
            DataFilter.write_file(np.ones((3, 2), dtype=np.float64), str(first), "w")
            DataFilter.write_file(np.full((3, 3), 2.0, dtype=np.float64), str(second), "w")
            heartbeats: list[tuple[str, dict[str, object]]] = []

            summary = assemble_brainflow_csv(
                [first, second],
                session_dir / "brainflow_eeg.csv.gz",
                metadata,
                "unit-heartbeat",
                stream_name="default",
                heartbeat=lambda stage, fields: heartbeats.append((stage, dict(fields))),
            )

        self.assertEqual(summary, {"row_count": 3, "sample_count": 5})
        self.assertEqual([stage for stage, _fields in heartbeats], [
            "final_csv_segment_read",
            "final_csv_segment_written",
            "final_csv_segment_read",
            "final_csv_segment_written",
        ])
        self.assertEqual(heartbeats[0][1]["completed_segments"], 0)
        self.assertEqual(heartbeats[-1][1]["completed_segments"], 2)
        self.assertEqual(heartbeats[-1][1]["total_segments"], 2)
        self.assertEqual(heartbeats[-1][1]["sample_count"], 5)

    def test_final_csv_assembly_deduplicates_overlapping_timestamps(self) -> None:
        from brainflow.data_filter import DataFilter

        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            metadata: dict[str, object] = {
                "errors": [],
                "channel_map": {"default": {"sampling_rate_hz": 10, "timestamp_channel": [6]}},
            }
            segment_dir = session_dir / "segments" / "default"
            segment_dir.mkdir(parents=True)

            def write_segment(name: str, start_s: int, stop_s: int) -> Path:
                timestamps = np.arange(start_s * 10, stop_s * 10, dtype=np.float64) / 10
                data = np.zeros((10, timestamps.size), dtype=np.float64)
                data[0, :] = timestamps + 100
                data[6, :] = timestamps
                path = segment_dir / name
                DataFilter.write_file(data, str(path), "w")
                return path

            first = write_segment("first.csv", 0, 4)
            second = write_segment("second.csv", 3, 7)
            third = write_segment("third.csv", 7, 10)

            summary = assemble_brainflow_csv(
                [first, second, third],
                session_dir / "brainflow_eeg.csv.gz",
                metadata,
                "dedupe",
                board_id=board_id_for("muse-s"),
                stream_name="default",
            )
            assembled = read_brainflow_file(session_dir / "brainflow_eeg.csv.gz")

        self.assertEqual(summary, {"row_count": 10, "sample_count": 100})
        self.assertEqual(assembled.shape, (10, 100))
        self.assertEqual(assembled[6, 0], 0.0)
        self.assertEqual(assembled[6, -1], 9.9)
        self.assertEqual(len(set(assembled[6, :].tolist())), 100)

    def test_final_csv_assembly_rolls_back_torn_append_and_keeps_replayed_samples(self) -> None:
        # A non-strict write failure must not publish a half-written segment,
        # and its timestamps must not suppress a later re-drain of the same data.
        from brainflow.data_filter import DataFilter

        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            metadata: dict[str, object] = {
                "errors": [],
                "channel_map": {"default": {"sampling_rate_hz": 10, "timestamp_channel": [6]}},
            }
            segment_dir = session_dir / "segments" / "default"
            segment_dir.mkdir(parents=True)

            def write_segment(name: str, start_s: int, stop_s: int) -> Path:
                timestamps = np.arange(start_s * 10, stop_s * 10, dtype=np.float64) / 10
                data = np.zeros((10, timestamps.size), dtype=np.float64)
                data[6, :] = timestamps
                path = segment_dir / name
                DataFilter.write_file(data, str(path), "w")
                return path

            first = write_segment("first.csv", 0, 4)
            failing = write_segment("failing.csv", 4, 7)
            replay = write_segment("replay.csv", 4, 7)
            real_write = DataFilter.write_file
            calls = {"count": 0}

            def torn_second_write(data: np.ndarray, file_name: str, mode: str) -> None:
                calls["count"] += 1
                if calls["count"] == 2:
                    with open(file_name, "a", encoding="utf-8") as handle:
                        handle.write("4.0\t0.0\t0.")
                    raise OSError("disk full")
                real_write(data, file_name, mode)

            with mock.patch.object(capture_materialization_module.DataFilter, "write_file", side_effect=torn_second_write):
                summary = assemble_brainflow_csv(
                    [first, failing, replay],
                    session_dir / "brainflow_eeg.csv.gz",
                    metadata,
                    "torn",
                    board_id=board_id_for("muse-s"),
                    stream_name="default",
                )
            assembled = read_brainflow_file(session_dir / "brainflow_eeg.csv.gz")

        self.assertIn("disk full", str(metadata["errors"]))
        self.assertEqual(summary, {"row_count": 10, "sample_count": 70})
        self.assertEqual(assembled.shape, (10, 70))
        self.assertEqual(assembled[6, :].tolist(), (np.arange(70, dtype=np.float64) / 10).tolist())

    def test_complete_segment_paths_prefers_timestamp_order_over_index_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            segment_dir = session_dir / "segments" / "default"
            segment_dir.mkdir(parents=True)
            early = segment_dir / "brainflow_default_segment_000002.csv"
            late = segment_dir / "brainflow_default_segment_000001.csv"
            early.write_text("early", encoding="utf-8")
            late.write_text("late", encoding="utf-8")
            index = session_dir / "segments" / "segment_index.jsonl"
            rows = [
                {
                    "stream_kind": "default",
                    "session_id": session_dir.name,
                    "board_id": -1,
                    "segment_index": 1,
                    "relative_path": "segments/default/brainflow_default_segment_000001.csv",
                    "complete": True,
                    "first_brainflow_timestamp": 50.0,
                },
                {
                    "stream_kind": "default",
                    "session_id": session_dir.name,
                    "board_id": -1,
                    "segment_index": 2,
                    "relative_path": "segments/default/brainflow_default_segment_000002.csv",
                    "complete": True,
                    "first_brainflow_timestamp": 10.0,
                },
            ]
            index.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")

            paths = _complete_segment_paths(
                session_dir,
                {"session_id": session_dir.name, "board_id": -1},
            )

        self.assertEqual(paths["default"], [early.resolve(), late.resolve()])

    def test_complete_segment_paths_uses_segment_order_when_salvaging_orphan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            segment_dir = session_dir / "segments" / "default"
            segment_dir.mkdir(parents=True)
            indexed = segment_dir / "brainflow_default_segment_000001.csv"
            orphan = segment_dir / "brainflow_default_segment_000002.csv"
            indexed.write_text("indexed", encoding="utf-8")
            orphan.write_text("orphan", encoding="utf-8")
            row = {
                "session_id": session_dir.name,
                "board_id": -1,
                "stream_kind": "default",
                "segment_index": 1,
                "relative_path": str(indexed.relative_to(session_dir)),
                "complete": True,
                "first_brainflow_timestamp": 1_800_000_000.0,
            }
            (session_dir / "segments" / "segment_index.jsonl").write_text(
                json.dumps(row) + "\n", encoding="utf-8"
            )

            paths = _complete_segment_paths(
                session_dir,
                {"session_id": session_dir.name, "board_id": -1},
            )

        self.assertEqual(paths["default"], [indexed.resolve(), orphan.resolve()])

    def test_assemble_session_artifacts_repairs_segment_index_only_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            session_dir = _write_segment_index_only_session(store)

            result = assemble_session_artifacts_from_segments(store, "segment-only", reason="unit repair")
            second = assemble_session_artifacts_from_segments(store, "segment-only", reason="unit repair")
            session = store.get_session("segment-only")
            metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
            manifest = json.loads((session_dir / "manifest.json").read_text(encoding="utf-8"))
            artifact_kinds = [artifact["kind"] for artifact in session["artifacts"]]
            files_exist = {
                "eeg": (session_dir / "brainflow_eeg.csv.gz").exists(),
                "imu": (session_dir / "brainflow_imu.csv.gz").exists(),
                "ancillary": (session_dir / "brainflow_ancillary.csv.gz").exists(),
                "edf": (session_dir / "eeg.edf").exists(),
            }

        self.assertEqual(session["status"], "failed")
        self.assertEqual(result["session_status"], "failed")
        self.assertIn("brainflow_eeg_csv", result["files"])
        self.assertIn("brainflow_imu_csv", result["files"])
        self.assertIn("brainflow_ancillary_csv", result["files"])
        self.assertIn("eeg_edf", result["files"])
        self.assertIn("signal_quality_json", result["files"])
        self.assertEqual(second["files"]["brainflow_eeg_csv"], "brainflow_eeg.csv.gz")
        self.assertEqual(metadata["files"]["brainflow_eeg_csv"], "brainflow_eeg.csv.gz")
        self.assertEqual(metadata["data_summary"]["default"]["sample_count"], 512)
        self.assertEqual(files_exist, {"eeg": True, "imu": True, "ancillary": True, "edf": True})
        self.assertEqual(artifact_kinds.count("brainflow_eeg_csv"), 1)
        self.assertEqual(artifact_kinds.count("eeg_edf"), 1)
        self.assertIn("brainflow_eeg_csv", {artifact["kind"] for artifact in manifest["session"]["artifacts"]})

    def test_assemble_session_cli_repairs_segment_index_only_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            session_dir = _write_segment_index_only_session(store, "cli-segment-only")
            stdout = io.StringIO()

            with contextlib.redirect_stdout(stdout):
                code = assemble_session_cli(["cli-segment-only", "--recordings-dir", str(store.base_dir)])

            payload = json.loads(stdout.getvalue())
            metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
            signal_quality_exists = (session_dir / "signal_quality.json").exists()

        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "done")
        self.assertEqual(payload["session_id"], "cli-segment-only")
        self.assertEqual(metadata["files"]["brainflow_eeg_csv"], "brainflow_eeg.csv.gz")
        self.assertTrue(signal_quality_exists)

    def test_optional_derived_artifact_failures_keep_root_eeg_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            session_id = "optional-derived-failures"
            session_dir = store.base_dir / session_id
            board_id = board_id_for("synthetic")
            started_at = "2026-06-10T05:00:00+00:00"
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="synthetic",
                board_id=board_id,
                preset=None,
                output_dir=session_dir,
                requested_duration_s=2,
                started_at=started_at,
                status="recording",
            )
            t = np.arange(512, dtype=np.float64) / 256
            eeg_data = np.zeros((10, 512), dtype=np.float64)
            eeg_data[1, :] = 20 * np.sin(2 * np.pi * 10 * t)
            eeg_data[2, :] = 18 * np.sin(2 * np.pi * 8 * t)
            eeg_data[3, :] = 15 * np.sin(2 * np.pi * 6 * t)
            eeg_data[4, :] = 12 * np.sin(2 * np.pi * 12 * t)
            eeg_data[9, :] = t
            metadata = {
                "started_at_iso": started_at,
                "channel_map": channel_map(board_id),
                "errors": [],
            }
            config = RecorderConfig(session_id=session_id, label="sleep", board="synthetic", output_dir=store.base_dir)

            real_materialization_fsync = capture_materialization_module._fsync_directory

            def fail_edf_directory_fsync(directory: Path) -> None:
                if directory == session_dir:
                    raise OSError("edf directory fsync failed")
                real_materialization_fsync(directory)

            with (
                mock.patch("muse_sleep_lab.recording.build_signal_quality_summary", side_effect=RuntimeError("quality unavailable")),
                mock.patch.object(
                    capture_materialization_module,
                    "_fsync_directory",
                    side_effect=fail_edf_directory_fsync,
                ),
            ):
                files = _write_recording_artifacts(
                    config,
                    store,
                    session_dir,
                    metadata,
                    board_id,
                    eeg_data,
                    np.empty((0, 0)),
                    np.empty((0, 0)),
                )
            artifact_kinds = {artifact["kind"] for artifact in store.get_session(session_id)["artifacts"]}
            error_stages = [item["stage"] for item in metadata["errors"]]
            eeg_csv_exists = (session_dir / "brainflow_eeg.csv.gz").exists()
            incomplete_edf_exists = (session_dir / ".eeg.tmp.edf").exists()
            published_edf_exists = (session_dir / "eeg.edf").exists()

            outside_edf = Path(tmp) / "outside.edf"
            outside_edf.write_bytes(b"must-not-change")
            (session_dir / "eeg.edf").symlink_to(outside_edf)
            outside_quality = Path(tmp) / "outside-quality.json"
            outside_quality.write_text("must-not-change", encoding="utf-8")
            (session_dir / "signal_quality.json").symlink_to(outside_quality)
            symlink_files = _write_recording_artifacts(
                config,
                store,
                session_dir,
                metadata,
                board_id,
                eeg_data,
                np.empty((0, 0)),
                np.empty((0, 0)),
            )
            outside_edf_contents = outside_edf.read_bytes()
            outside_quality_contents = outside_quality.read_text(encoding="utf-8")

        self.assertEqual(files["brainflow_eeg_csv"], "brainflow_eeg.csv.gz")
        self.assertNotIn("signal_quality_json", files)
        self.assertNotIn("eeg_edf", files)
        self.assertIn("signal_quality", error_stages)
        self.assertIn("export_eeg_edf", error_stages)
        self.assertEqual(artifact_kinds, {"brainflow_eeg_csv"})
        self.assertTrue(eeg_csv_exists)
        self.assertFalse(incomplete_edf_exists)
        self.assertFalse(published_edf_exists)
        self.assertNotIn("eeg_edf", symlink_files)
        self.assertNotIn("signal_quality_json", symlink_files)
        self.assertEqual(outside_edf_contents, b"must-not-change")
        self.assertEqual(outside_quality_contents, "must-not-change")

    def test_append_board_data_keeps_post_stop_tail(self) -> None:
        initial = np.ones((4, 3))
        tail = np.full((4, 2), 2.0)

        combined = _append_board_data(initial, tail)

        self.assertEqual(combined.shape, (4, 5))
        self.assertEqual(combined[0].tolist(), [1, 1, 1, 2, 2])

    def test_checkpoint_segment_file_and_manifest_registration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            session_dir = Path(tmp) / "session"
            store.create_session(
                session_id="session",
                label="sleep",
                board="synthetic",
                board_id=-1,
                preset=None,
                output_dir=session_dir,
                requested_duration_s=60,
                started_at="2026-05-27T18:00:00+00:00",
            )

            checkpoint = _write_checkpoint_segment(
                np.ones((4, 10)),
                session_dir=session_dir,
                session_id="session",
                store=store,
                segment_index=3,
                elapsed=12.5,
                duration_s=60,
                sfreq=10,
                board_id=-1,
                source="unit",
            )

            self.assertEqual(checkpoint, checkpoint_segment_path(session_dir, 3))
            self.assertEqual(checkpoint.name, "brainflow_eeg_checkpoint_000003.csv")
            self.assertTrue(checkpoint.exists())

            session = store.get_session("session")
            manifest = json.loads((session_dir / "manifest.json").read_text(encoding="utf-8"))
            session_artifacts = [
                item for item in session["artifacts"] if item["kind"] == CHECKPOINT_ARTIFACT_KIND
            ]
            manifest_artifacts = [
                item for item in manifest["session"]["artifacts"] if item["kind"] == CHECKPOINT_ARTIFACT_KIND
            ]

            self.assertEqual(len(session_artifacts), 1)
            self.assertEqual(len(manifest_artifacts), 1)
            self.assertEqual(session_artifacts[0]["metadata"]["segment_index"], 3)
            self.assertEqual(
                session_artifacts[0]["metadata"]["relative_path"],
                "checkpoints/brainflow_eeg_checkpoint_000003.csv",
            )
            self.assertEqual(manifest_artifacts[0]["metadata"]["sample_count"], 10)

    def test_signal_quality_summary_schema(self) -> None:
        t = np.arange(256) / 256
        data = np.vstack(
            [
                25 * np.sin(2 * np.pi * 10 * t),
                20 * np.sin(2 * np.pi * 8 * t),
                18 * np.sin(2 * np.pi * 6 * t),
                15 * np.sin(2 * np.pi * 12 * t),
            ]
        )

        payload = build_signal_quality_summary(data, ["TP9", "AF7", "AF8", "TP10"], session_id="session")

        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["sample_count"], 256)
        self.assertEqual(payload["overall"]["channel_count"], 4)
        self.assertEqual([row["channel"] for row in payload["channels"]], ["TP9", "AF7", "AF8", "TP10"])
        self.assertIn(payload["overall"]["quality"], {"good", "fair", "poor", "no_signal"})
        for key in ["rms", "peak_to_peak", "flatline", "saturation", "drift"]:
            self.assertIn(key, payload["channels"][0])

    def test_synthetic_recording_writes_signal_quality_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            config = RecorderConfig(
                session_id="synthetic-quality",
                label="quality",
                board="synthetic",
                minutes=0.035,
                output_dir=store.base_dir,
                synthetic=True,
                checkpoint_interval_s=1,
                checkpoint_window_s=1,
            )

            result = record_session(config, store)
            session_dir = Path(result["session_dir"])
            signal_quality = json.loads((session_dir / "signal_quality.json").read_text(encoding="utf-8"))
            session = store.get_session("synthetic-quality")

            self.assertEqual(result["files"][SIGNAL_QUALITY_ARTIFACT_KIND], "signal_quality.json")
            self.assertEqual(signal_quality["overall"]["channel_count"], 4)
            self.assertEqual(len(signal_quality["channels"]), 4)
            self.assertIsNotNone(session)
            self.assertIn(SIGNAL_QUALITY_ARTIFACT_KIND, [artifact["kind"] for artifact in session["artifacts"]])
            checkpoints = [
                artifact for artifact in session["artifacts"] if artifact["kind"] == CHECKPOINT_ARTIFACT_KIND
            ]
            self.assertGreaterEqual(len(checkpoints), 1)
            self.assertEqual(checkpoints[-1]["metadata"]["window_s"], 1.0)
            segment_index = session_dir / "segments" / "segment_index.jsonl"
            segment_rows = [json.loads(line) for line in segment_index.read_text(encoding="utf-8").splitlines()]
            self.assertGreaterEqual(len(segment_rows), 2)
            self.assertTrue(all(row["complete"] for row in segment_rows))
            self.assertTrue(all(row["source"] == "synthetic_stream" for row in segment_rows))
            self.assertEqual(session["status"], "finished")
            metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["segment_index"], "segments/segment_index.jsonl")
            self.assertEqual(metadata["data_summary"]["default"]["sample_count"], len(segment_rows) * 256)

    def test_synthetic_scenario_library_covers_nights_naps_and_anomalies(self) -> None:
        scenarios = set(available_profiles())

        self.assertIn("clean-adult-night", scenarios)
        self.assertIn("short-restorative-nap", scenarios)
        self.assertIn("soremp-nap-series", scenarios)
        self.assertIn("rem-onset-night", scenarios)
        self.assertIn("transport-chaos", scenarios)

    def test_scenario_muse_board_is_deterministic_and_stage_shaped(self) -> None:
        profile = get_profile("clean-adult-night", duration_s=4000)
        truth = build_truth(profile, seed=20260609, epoch_s=30)
        wake_a = ScenarioMuseBoard(truth, chunk_s=30, start_s=300).get_board_data(BrainFlowPresets.DEFAULT_PRESET)
        wake_b = ScenarioMuseBoard(truth, chunk_s=30, start_s=300).get_board_data(BrainFlowPresets.DEFAULT_PRESET)
        deep = ScenarioMuseBoard(truth, chunk_s=30, start_s=3000).get_board_data(BrainFlowPresets.DEFAULT_PRESET)

        self.assertEqual(wake_a.shape, (10, 30 * 256))
        self.assertTrue(np.array_equal(wake_a, wake_b))
        self.assertGreater(float(np.std(deep[1, :])), float(np.std(wake_a[1, :])))
        self.assertEqual(float(wake_a[9, 0]), 300.0)
        self.assertAlmostEqual(float(deep[9, -1]), 3000 + ((30 * 256) - 1) / 256)
        chaos_truth = build_truth(get_profile("transport-chaos", duration_s=2800), seed=7, epoch_s=30)
        gap = ScenarioMuseBoard(chaos_truth, chunk_s=30, start_s=2700).get_board_data(BrainFlowPresets.DEFAULT_PRESET)
        self.assertEqual(gap.shape[1], 0)

    def test_synthetic_full_night_runner_writes_truth_sidecars_and_segments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_synthetic_full_night(
                output_dir=Path(tmp),
                session_id="synthetic-scenario",
                scenario="rem-onset-night",
                duration_s=900,
                seed=42,
                drain_interval_s=30,
                export_edf=False,
            )
            session_dir = result.session_dir
            metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
            truth = json.loads((session_dir / "synthetic_truth.json").read_text(encoding="utf-8"))
            hypnogram_lines = (session_dir / "synthetic_truth_hypnogram.csv").read_text(encoding="utf-8").splitlines()
            segment_lines = (session_dir / "segments" / "segment_index.jsonl").read_text(encoding="utf-8").splitlines()
            eeg_csv_exists = (session_dir / "brainflow_eeg.csv.gz").exists()

        self.assertEqual(result.status, "finished")
        self.assertIsNone(result.error)
        self.assertEqual(result.capture_summary["sample_count"], 900 * 256)
        self.assertEqual(metadata["synthetic"]["scenario"], "rem-onset-night")
        self.assertEqual(truth["scenario"], "rem-onset-night")
        self.assertIn("REM", truth["stage_totals_s"])
        self.assertEqual(len(hypnogram_lines), 31)
        self.assertEqual(len(segment_lines), 90)
        self.assertEqual(result.files["synthetic_truth_json"], "synthetic_truth.json")
        self.assertTrue(eeg_csv_exists)

    def test_synthetic_full_night_fails_when_root_eeg_csv_assembly_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch(
                "scripts.synthetic_full_night.assemble_brainflow_csv",
                return_value={"row_count": 0, "sample_count": 0},
            ):
                result = run_synthetic_full_night(
                    output_dir=Path(tmp),
                    session_id="synthetic-final-csv-failure",
                    scenario="clean-adult-night",
                    duration_s=60,
                    drain_interval_s=30,
                    export_edf=False,
                )
            metadata = json.loads((result.session_dir / "metadata.json").read_text(encoding="utf-8"))

        self.assertEqual(result.status, "failed")
        self.assertNotIn("brainflow_eeg_csv", result.files)
        self.assertIn("final EEG CSV assembly", result.error or "")
        self.assertTrue(any(item.get("stage") == "synthetic_final_csv" for item in metadata["errors"]))

    def test_synthetic_capture_soak_fails_when_root_eeg_csv_assembly_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch(
                "scripts.synthetic_capture_soak.assemble_brainflow_csv",
                return_value={"row_count": 0, "sample_count": 0},
            ):
                result = run_synthetic_soak(
                    output_dir=Path(tmp),
                    session_id="synthetic-soak-final-csv-failure",
                    duration_s=60,
                    drain_interval_s=30,
                    export_edf=False,
                )
            metadata = json.loads((result.session_dir / "metadata.json").read_text(encoding="utf-8"))

        self.assertEqual(result.status, "failed")
        self.assertIn("final EEG CSV assembly", result.error or "")
        self.assertTrue(any(item.get("stage") == "synthetic_final_csv" for item in metadata["errors"]))

    def test_synthetic_full_night_cli_analyze_report_preserves_truth_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "synthetic-cli-analysis"
            session_dir.mkdir()
            (session_dir / "synthetic_truth.json").write_text(
                json.dumps({"limitations": "Synthetic truth is for pipeline tests only."}),
                encoding="utf-8",
            )
            (session_dir / "synthetic_truth_hypnogram.csv").write_text("epoch,stage\n0,WAKE\n", encoding="utf-8")
            captured_export_edf: list[bool] = []

            def fake_generate(**kwargs: object) -> SyntheticFullNightResult:
                captured_export_edf.append(bool(kwargs["export_edf"]))
                return SyntheticFullNightResult(
                    session_dir=session_dir,
                    status="finished",
                    error=None,
                    files={
                        "synthetic_truth_json": "synthetic_truth.json",
                        "synthetic_truth_hypnogram_csv": "synthetic_truth_hypnogram.csv",
                    },
                    capture_summary={"sample_count": 15360},
                    validation={"status": "ok"},
                )

            def fake_night_analysis(store: object, night_id: str, **kwargs: object) -> dict[str, object]:
                del store, night_id, kwargs
                (session_dir / "night_report.html").write_text(
                    "Not a clinical diagnosis. Research and personal-wellness evidence only.",
                    encoding="utf-8",
                )
                return {
                    "status": "done",
                    "whole_night_scoring": {"status": "done", "outputs": {"night_yasa_hypnogram_csv": str(session_dir / "night_yasa_hypnogram.csv")}},
                    "outputs": {"night_report_html": str(session_dir / "night_report.html")},
                }

            output = io.StringIO()
            with (
                mock.patch("scripts.synthetic_full_night.run_synthetic_full_night", side_effect=fake_generate),
                mock.patch("scripts.synthetic_full_night.run_night_analysis", side_effect=fake_night_analysis),
                contextlib.redirect_stdout(output),
            ):
                code = synthetic_full_night_main(
                    [
                        "--scenario",
                        "clean-adult-night",
                        "--duration-s",
                        "60",
                        "--drain-interval-s",
                        "30",
                        "--skip-edf",
                        "--analyze-report",
                        "--output-dir",
                        tmp,
                        "--session-id",
                        "synthetic-cli-analysis",
                    ]
                )
            payload = json.loads(output.getvalue())

        analysis = payload["analysis"]
        checks = analysis["research_only_checks"]
        self.assertEqual(code, 0)
        self.assertEqual(captured_export_edf, [True])
        self.assertEqual(analysis["status"], "done")
        self.assertTrue(checks["synthetic_truth_present"])
        self.assertTrue(checks["truth_not_used_as_scorer"])
        self.assertTrue(checks["report_has_nonclinical_disclaimer"])

    def test_synthetic_scenario_matrix_writes_summary_for_multiple_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            summary = run_synthetic_scenario_matrix(
                output_dir=Path(tmp),
                scenarios=["clean-adult-night", "short-restorative-nap"],
                duration_s=60,
                seed=20260609,
                drain_interval_s=30,
                export_edf=False,
                session_prefix="matrix-test",
            )
            summary_path = Path(str(summary["summary_file"]))
            summary_path_exists = summary_path.exists()
            written = json.loads(summary_path.read_text(encoding="utf-8"))

        self.assertEqual(summary["status"], "finished")
        self.assertEqual(summary["scenario_count"], 2)
        self.assertEqual(summary["finished_count"], 2)
        self.assertEqual(summary["failed_count"], 0)
        self.assertIn("not hardware acceptance evidence", summary["limitations"])
        self.assertEqual([run["scenario"] for run in summary["scenarios"]], ["clean-adult-night", "short-restorative-nap"])
        self.assertEqual([run["seed"] for run in summary["scenarios"]], [20260609, 20260710])
        self.assertTrue(summary_path_exists)
        self.assertEqual(written["summary_file"], str(summary_path))
        self.assertTrue(all("synthetic_truth_json" in run["files"] for run in summary["scenarios"]))
        self.assertTrue(all(run["capture_summary"]["sample_count"] == 60 * 256 for run in summary["scenarios"]))

    def test_synthetic_scenario_matrix_analyze_report_summarizes_each_scenario(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp)
            captured_export_edf: list[bool] = []

            def fake_generate(**kwargs: object) -> SyntheticFullNightResult:
                captured_export_edf.append(bool(kwargs["export_edf"]))
                session_dir = output_dir / str(kwargs["session_id"])
                return SyntheticFullNightResult(
                    session_dir=session_dir,
                    status="finished",
                    error=None,
                    files={"synthetic_truth_json": "synthetic_truth.json"},
                    capture_summary={"sample_count": 15360},
                    validation={"duration_s": 60.0},
                )

            with (
                mock.patch("scripts.synthetic_scenario_matrix.run_synthetic_full_night", side_effect=fake_generate),
                mock.patch(
                    "scripts.synthetic_scenario_matrix.run_synthetic_analysis_report_summary",
                    return_value={
                        "status": "done",
                        "analysis_status": "done",
                        "research_only_checks": {
                            "synthetic_truth_present": True,
                            "truth_not_used_as_scorer": True,
                            "report_has_nonclinical_disclaimer": True,
                        },
                    },
                ) as analysis_runner,
            ):
                summary = run_synthetic_scenario_matrix(
                    output_dir=output_dir,
                    scenarios=["clean-adult-night", "short-restorative-nap"],
                    duration_s=60,
                    seed=20260609,
                    drain_interval_s=30,
                    export_edf=False,
                    analyze_report=True,
                    session_prefix="matrix-analysis",
                )

        self.assertEqual(summary["status"], "finished")
        self.assertTrue(summary["analyze_report"])
        self.assertEqual(summary["analysis_done_count"], 2)
        self.assertEqual(summary["analysis_failed_count"], 0)
        self.assertEqual(captured_export_edf, [True, True])
        self.assertEqual(analysis_runner.call_count, 2)
        self.assertEqual(summary["scenarios"][0]["overall_status"], "finished")
        self.assertEqual(summary["scenarios"][0]["analysis_status"], "done")
        self.assertEqual(summary["scenarios"][0]["analysis"]["status"], "done")
        self.assertTrue(summary["scenarios"][1]["analysis"]["research_only_checks"]["truth_not_used_as_scorer"])

    def test_synthetic_scenario_matrix_analysis_failure_fails_matrix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp)

            def fake_generate(**kwargs: object) -> SyntheticFullNightResult:
                return SyntheticFullNightResult(
                    session_dir=output_dir / str(kwargs["session_id"]),
                    status="finished",
                    error=None,
                    files={},
                    capture_summary={},
                    validation={},
                )

            with (
                mock.patch("scripts.synthetic_scenario_matrix.run_synthetic_full_night", side_effect=fake_generate),
                mock.patch(
                    "scripts.synthetic_scenario_matrix.run_synthetic_analysis_report_summary",
                    return_value={"status": "failed", "research_only_checks": {"truth_not_used_as_scorer": False}},
                ),
            ):
                summary = run_synthetic_scenario_matrix(
                    output_dir=output_dir,
                    scenarios=["clean-adult-night"],
                    duration_s=60,
                    analyze_report=True,
                )

        self.assertEqual(summary["status"], "failed")
        self.assertEqual(summary["failed_count"], 1)
        self.assertEqual(summary["recording_finished_count"], 1)
        self.assertEqual(summary["analysis_failed_count"], 1)
        self.assertEqual(summary["scenarios"][0]["status"], "finished")
        self.assertEqual(summary["scenarios"][0]["overall_status"], "failed")
        self.assertEqual(summary["scenarios"][0]["analysis_status"], "failed")
        self.assertEqual(summary["scenarios"][0]["analysis"]["status"], "failed")
        self.assertIn("sanity checks failed", summary["scenarios"][0]["analysis_error"])

    def test_synthetic_scenario_matrix_analysis_exception_preserves_capture_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp)

            def fake_generate(**kwargs: object) -> SyntheticFullNightResult:
                return SyntheticFullNightResult(
                    session_dir=output_dir / str(kwargs["session_id"]),
                    status="finished",
                    error=None,
                    files={"brainflow_eeg_csv": "brainflow_eeg.csv.gz"},
                    capture_summary={"sample_count": 15360},
                    validation={"duration_s": 60.0},
                )

            with (
                mock.patch("scripts.synthetic_scenario_matrix.run_synthetic_full_night", side_effect=fake_generate),
                mock.patch("scripts.synthetic_scenario_matrix.run_synthetic_analysis_report_summary", side_effect=RuntimeError("analysis exploded")),
            ):
                summary = run_synthetic_scenario_matrix(
                    output_dir=output_dir,
                    scenarios=["clean-adult-night"],
                    duration_s=60,
                    analyze_report=True,
                )

        run = summary["scenarios"][0]
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(summary["recording_finished_count"], 1)
        self.assertEqual(summary["analysis_failed_count"], 1)
        self.assertEqual(run["status"], "finished")
        self.assertEqual(run["overall_status"], "failed")
        self.assertEqual(run["analysis_status"], "failed")
        self.assertEqual(run["files"]["brainflow_eeg_csv"], "brainflow_eeg.csv.gz")
        self.assertEqual(run["capture_summary"]["sample_count"], 15360)
        self.assertIn("analysis exploded", run["analysis_error"])

    def test_synthetic_scenario_matrix_cli_outputs_json_contract(self) -> None:
        list_output = io.StringIO()
        with contextlib.redirect_stdout(list_output):
            list_code = synthetic_scenario_matrix_main(["--list-scenarios"])
        listed = json.loads(list_output.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = synthetic_scenario_matrix_main(
                    [
                        "--scenario",
                        "clean-adult-night",
                        "--scenario",
                        "short-restorative-nap",
                        "--duration-s",
                        "30",
                        "--drain-interval-s",
                        "30",
                        "--output-dir",
                        tmp,
                        "--session-prefix",
                        "matrix-cli",
                    ]
                )
            payload = json.loads(output.getvalue())
            summary_path = Path(payload["summary_file"])
            summary_path_exists = summary_path.exists()

        self.assertEqual(list_code, 0)
        self.assertIn("clean-adult-night", listed["scenarios"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "finished")
        self.assertEqual(payload["scenario_count"], 2)
        self.assertEqual(payload["finished_count"], 2)
        self.assertTrue(summary_path_exists)
        self.assertIn("not hardware acceptance evidence", payload["limitations"])

    def test_synthetic_scenario_matrix_cli_accepts_analysis_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = io.StringIO()
            ok_result = SyntheticFullNightResult(
                session_dir=Path(tmp) / "matrix-cli-analysis-01-clean-adult-night-10",
                status="finished",
                error=None,
                files={},
                capture_summary={},
                validation={},
            )
            with (
                mock.patch("scripts.synthetic_scenario_matrix.run_synthetic_full_night", return_value=ok_result) as generator,
                mock.patch(
                    "scripts.synthetic_scenario_matrix.run_synthetic_analysis_report_summary",
                    return_value={"status": "done", "research_only_checks": {"truth_not_used_as_scorer": True}},
                ) as analysis_runner,
                contextlib.redirect_stdout(output),
            ):
                code = synthetic_scenario_matrix_main(
                    [
                        "--scenario",
                        "clean-adult-night",
                        "--duration-s",
                        "60",
                        "--drain-interval-s",
                        "30",
                        "--output-dir",
                        tmp,
                        "--session-prefix",
                        "matrix-cli-analysis",
                        "--analyze-report",
                        "--eeg",
                        "AF8",
                    ]
                )
            payload = json.loads(output.getvalue())

        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "finished")
        self.assertTrue(payload["analyze_report"])
        self.assertTrue(generator.call_args.kwargs["export_edf"])
        self.assertEqual(analysis_runner.call_args.kwargs["eeg_name"], "AF8")

    def test_synthetic_scenario_matrix_aggregates_failed_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ok_dir = Path(tmp) / "matrix-failure-01-clean-adult-night-10"
            ok_result = SyntheticFullNightResult(
                session_dir=ok_dir,
                status="finished",
                error=None,
                files={"synthetic_truth_json": "synthetic_truth.json"},
                capture_summary={"sample_count": 15360},
                validation={"duration_s": 60.0},
            )
            with mock.patch(
                "scripts.synthetic_scenario_matrix.run_synthetic_full_night",
                side_effect=[ok_result, RuntimeError("simulated profile failure")],
            ):
                summary = run_synthetic_scenario_matrix(
                    output_dir=Path(tmp),
                    scenarios=["clean-adult-night", "transport-chaos"],
                    duration_s=60,
                    seed=10,
                    drain_interval_s=30,
                    session_prefix="matrix-failure",
                )
            written = json.loads(Path(str(summary["summary_file"])).read_text(encoding="utf-8"))

        self.assertEqual(summary["status"], "failed")
        self.assertEqual(summary["finished_count"], 1)
        self.assertEqual(summary["failed_count"], 1)
        self.assertEqual(summary["scenarios"][0]["status"], "finished")
        self.assertEqual(summary["scenarios"][1]["status"], "failed")
        self.assertIn("simulated profile failure", summary["scenarios"][1]["error"])
        self.assertEqual(written["failed_count"], 1)
        self.assertIn("do not establish clinical ground truth", written["limitations"])

    def test_synthetic_scenario_matrix_cli_returns_nonzero_on_failed_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = io.StringIO()
            with (
                mock.patch(
                    "scripts.synthetic_scenario_matrix.run_synthetic_full_night",
                    side_effect=RuntimeError("simulated cli profile failure"),
                ),
                contextlib.redirect_stdout(output),
            ):
                code = synthetic_scenario_matrix_main(
                    [
                        "--scenario",
                        "clean-adult-night",
                        "--duration-s",
                        "60",
                        "--drain-interval-s",
                        "30",
                        "--output-dir",
                        tmp,
                        "--session-prefix",
                        "matrix-cli-failure",
                    ]
                )
            payload = json.loads(output.getvalue())

        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["failed_count"], 1)
        self.assertIn("simulated cli profile failure", payload["scenarios"][0]["error"])

    def test_float_payload_allows_null_defaults_and_zero(self) -> None:
        self.assertEqual(_float_payload({}, "value", 60.0), 60.0)
        self.assertEqual(_float_payload({"value": None}, "value", 60.0), 60.0)
        self.assertEqual(_float_payload({"value": 0}, "value", 60.0), 0.0)
        self.assertIsNone(_float_payload({"value": None}, "value", None))

    def test_synthetic_soak_harness_completes_accelerated_capture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_synthetic_soak(
                output_dir=Path(tmp),
                session_id="soak-ok",
                duration_s=120,
                drain_interval_s=10,
                export_edf=False,
            )

            metadata = json.loads((result.session_dir / "metadata.json").read_text(encoding="utf-8"))

        self.assertEqual(result.status, "finished")
        self.assertIsNone(result.error)
        self.assertEqual(result.segment_counts["default"], 12)
        self.assertGreater(result.capture_summary["coverage_fraction"], 0.99)
        self.assertEqual(metadata["data_summary"]["default"]["sample_count"], 120 * 256)

    def test_synthetic_soak_harness_records_transient_drain_exception(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_synthetic_soak(
                output_dir=Path(tmp),
                session_id="soak-drain-exception",
                duration_s=120,
                drain_interval_s=10,
                drain_exception_at_s=20,
                export_edf=False,
            )

            metadata = json.loads((result.session_dir / "metadata.json").read_text(encoding="utf-8"))
            drain_errors = [
                item
                for item in metadata["errors"]
                if isinstance(item, dict) and item.get("stage") == "get_board_data:default_durable_drain"
            ]

        self.assertEqual(result.status, "finished")
        self.assertIsNone(result.error)
        self.assertEqual(result.segment_counts["drain_errors"], 1)
        self.assertEqual(result.segment_counts["default"], 11)
        self.assertIn("Synthetic default drain exception", drain_errors[0]["error"])

    def test_synthetic_capture_soak_cli_reports_drain_exception_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = synthetic_capture_main(
                    [
                        "--duration-s",
                        "120",
                        "--drain-interval-s",
                        "10",
                        "--drain-exception-at-s",
                        "20",
                        "--skip-edf",
                        "--output-dir",
                        tmp,
                        "--session-id",
                        "soak-drain-exception-cli",
                    ]
                )
            payload = json.loads(output.getvalue())

        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "finished")
        self.assertEqual(payload["segment_counts"]["drain_errors"], 1)
        self.assertEqual(payload["segment_counts"]["default"], 11)

    def test_synthetic_soak_harness_recovers_persistent_drain_exception(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_synthetic_soak(
                output_dir=Path(tmp),
                session_id="soak-persistent-drain-exception",
                duration_s=600,
                drain_interval_s=10,
                drain_exception_at_s=30,
                persistent_drain_exception=True,
                export_edf=False,
            )

            metadata = json.loads((result.session_dir / "metadata.json").read_text(encoding="utf-8"))
            stages = [item.get("stage") for item in metadata["errors"] if isinstance(item, dict)]

        self.assertEqual(result.status, "finished")
        self.assertIsNone(result.error)
        self.assertGreaterEqual(result.segment_counts["drain_errors"], 2)
        self.assertGreaterEqual(result.segment_counts["recoveries"], 1)
        self.assertIn("get_board_data:default_durable_drain", stages)
        self.assertIn("stream_stall", stages)

    def test_synthetic_capture_soak_cli_fails_persistent_drain_exception_without_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = synthetic_capture_main(
                    [
                        "--duration-s",
                        "600",
                        "--drain-interval-s",
                        "10",
                        "--drain-exception-at-s",
                        "30",
                        "--persistent-drain-exception",
                        "--no-recover",
                        "--skip-edf",
                        "--output-dir",
                        tmp,
                        "--session-id",
                        "soak-persistent-drain-exception-cli",
                    ]
                )
            payload = json.loads(output.getvalue())

        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "failed")
        self.assertIn("stalled", payload["error"] or "")
        self.assertGreaterEqual(payload["segment_counts"]["drain_errors"], 2)

    def test_synthetic_soak_harness_catches_repeated_timestamp_stall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_synthetic_soak(
                output_dir=Path(tmp),
                session_id="soak-repeat",
                duration_s=600,
                drain_interval_s=10,
                repeat_after_s=30,
                recover_on_stall=False,
                export_edf=False,
            )

            metadata = json.loads((result.session_dir / "metadata.json").read_text(encoding="utf-8"))

        self.assertEqual(result.status, "failed")
        self.assertIn("stalled", result.error or "")
        self.assertEqual(metadata["errors"][-1]["stage"], "stream_stall")

    def test_synthetic_soak_harness_recovers_repeated_timestamp_stall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_synthetic_soak(
                output_dir=Path(tmp),
                session_id="soak-recover",
                duration_s=600,
                drain_interval_s=10,
                repeat_after_s=30,
                export_edf=False,
            )

            metadata = json.loads((result.session_dir / "metadata.json").read_text(encoding="utf-8"))

        self.assertEqual(result.status, "finished")
        self.assertIsNone(result.error)
        self.assertGreaterEqual(result.segment_counts["recoveries"], 1)
        self.assertGreater(result.capture_summary["coverage_fraction"], 0.7)
        self.assertGreaterEqual(len(metadata["stream_recoveries"]), 1)

    def test_synthetic_soak_harness_recovers_backward_timestamp_stall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_synthetic_soak(
                output_dir=Path(tmp),
                session_id="soak-backward-timestamp",
                duration_s=600,
                drain_interval_s=10,
                backward_timestamp_after_s=30,
                backward_timestamp_offset_s=120,
                export_edf=False,
            )

            metadata = json.loads((result.session_dir / "metadata.json").read_text(encoding="utf-8"))

        self.assertEqual(result.status, "finished")
        self.assertIsNone(result.error)
        self.assertGreaterEqual(result.segment_counts["recoveries"], 1)
        self.assertTrue(any(item.get("stage") == "stream_stall" for item in metadata["errors"]))
        self.assertGreaterEqual(len(metadata["stream_recoveries"]), 1)

    def test_synthetic_capture_soak_cli_fails_backward_timestamp_without_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = synthetic_capture_main(
                    [
                        "--duration-s",
                        "600",
                        "--drain-interval-s",
                        "10",
                        "--backward-timestamp-after-s",
                        "30",
                        "--backward-timestamp-offset-s",
                        "120",
                        "--no-recover",
                        "--skip-edf",
                        "--output-dir",
                        tmp,
                        "--session-id",
                        "soak-backward-timestamp-cli",
                    ]
                )
            payload = json.loads(output.getvalue())

        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "failed")
        self.assertIn("stalled", payload["error"] or "")

    def test_synthetic_soak_harness_recovers_forward_timestamp_jump(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_synthetic_soak(
                output_dir=Path(tmp),
                session_id="soak-forward-timestamp",
                duration_s=600,
                drain_interval_s=10,
                forward_timestamp_after_s=30,
                forward_timestamp_offset_s=120,
                export_edf=False,
            )

            metadata = json.loads((result.session_dir / "metadata.json").read_text(encoding="utf-8"))

        self.assertEqual(result.status, "finished")
        self.assertIsNone(result.error)
        self.assertGreaterEqual(result.segment_counts["recoveries"], 1)
        self.assertEqual(result.segment_counts["timestamp_discontinuities"], 1)
        self.assertTrue(any(item.get("stage") == "timestamp_discontinuity" for item in metadata["errors"]))
        self.assertGreaterEqual(len(metadata["stream_recoveries"]), 1)

    def test_synthetic_capture_soak_cli_fails_forward_timestamp_jump_without_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = synthetic_capture_main(
                    [
                        "--duration-s",
                        "600",
                        "--drain-interval-s",
                        "10",
                        "--forward-timestamp-after-s",
                        "30",
                        "--forward-timestamp-offset-s",
                        "120",
                        "--no-recover",
                        "--skip-edf",
                        "--output-dir",
                        tmp,
                        "--session-id",
                        "soak-forward-timestamp-cli",
                    ]
                )
            payload = json.loads(output.getvalue())

        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "failed")
        self.assertIn("timestamp jumped forward", payload["error"] or "")
        self.assertEqual(payload["segment_counts"]["timestamp_discontinuities"], 1)

    def test_synthetic_soak_harness_recovers_board_not_ready_after_disconnect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_synthetic_soak(
                output_dir=Path(tmp),
                session_id="soak-board-not-ready",
                duration_s=600,
                drain_interval_s=10,
                board_not_ready_after_s=30,
                export_edf=False,
            )

            metadata = json.loads((result.session_dir / "metadata.json").read_text(encoding="utf-8"))
            error_messages = [str(item.get("error") or "") for item in metadata["errors"] if isinstance(item, dict)]

        self.assertEqual(result.status, "finished")
        self.assertIsNone(result.error)
        self.assertGreaterEqual(result.segment_counts["board_not_ready_errors"], 2)
        self.assertGreaterEqual(result.segment_counts["recoveries"], 1)
        self.assertTrue(any("BOARD_NOT_READY_ERROR:7" in message for message in error_messages))

    def test_synthetic_capture_soak_cli_fails_board_not_ready_without_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = synthetic_capture_main(
                    [
                        "--duration-s",
                        "600",
                        "--drain-interval-s",
                        "10",
                        "--board-not-ready-after-s",
                        "30",
                        "--no-recover",
                        "--skip-edf",
                        "--output-dir",
                        tmp,
                        "--session-id",
                        "soak-board-not-ready-cli",
                    ]
                )
            payload = json.loads(output.getvalue())

        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "failed")
        self.assertIn("stalled", payload["error"] or "")
        self.assertGreaterEqual(payload["segment_counts"]["board_not_ready_errors"], 2)

    def test_supervised_synthetic_process_soak_restarts_after_child_recovery_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_supervised_synthetic_process_soak(
                output_dir=Path(tmp),
                root_session_id="supervised-soak",
                duration_s=180,
                drain_interval_s=5,
                fail_parts=1,
                part_capture_s=20,
                export_edf=False,
            )
            first_dir = Path(tmp) / result.sessions[0]
            first_metadata = json.loads((first_dir / "metadata.json").read_text(encoding="utf-8"))
            first_chain = (first_dir / "capture_chain.jsonl").read_text(encoding="utf-8").splitlines()
            second_metadata = json.loads(((Path(tmp) / result.sessions[1]) / "metadata.json").read_text(encoding="utf-8"))

        self.assertEqual(len(result.sessions), 2)
        self.assertEqual(result.statuses[result.sessions[0]], "failed")
        self.assertEqual(result.statuses[result.sessions[1]], "finished")
        self.assertEqual(result.restarted_as[result.sessions[0]], result.sessions[1])
        self.assertEqual(first_metadata["files"]["brainflow_eeg_csv"], "brainflow_eeg.csv.gz")
        self.assertEqual(first_metadata["files"]["brainflow_imu_csv"], "brainflow_imu.csv.gz")
        self.assertEqual(first_metadata["files"]["brainflow_ancillary_csv"], "brainflow_ancillary.csv.gz")
        self.assertTrue(any(item.get("stage") == PARENT_RECOVERY_STAGE for item in first_metadata["errors"]))
        self.assertEqual(json.loads(first_chain[-1])["restarted_as"], result.sessions[1])
        self.assertIn(result.sessions[0], result.restart_timing)
        self.assertIn("session_started_to_failure_s", result.restart_timing[result.sessions[0]])
        self.assertIn(
            "parent_recovery_request_to_parent_handled_s",
            result.restart_timing[result.sessions[0]],
        )
        self.assertLess(result.restart_timing[result.sessions[0]]["failure_to_replacement_launch_s"], 2.0)
        self.assertEqual(second_metadata["files"]["brainflow_eeg_csv"], "brainflow_eeg.csv.gz")

    def test_supervised_synthetic_process_soak_restarts_after_noncanonical_child_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_supervised_synthetic_process_soak(
                output_dir=Path(tmp),
                root_session_id="supervised-soak-exit-one",
                duration_s=180,
                drain_interval_s=5,
                fail_parts=1,
                part_capture_s=20,
                export_edf=False,
                recovery_exit_code=1,
            )
            store = LabStore(Path(tmp))
            first_session = store.get_session(result.sessions[0])
            first_job = next(job for job in first_session["jobs"] if job["id"] == f"{result.sessions[0]}:record")
            first_chain = ((Path(tmp) / result.sessions[0]) / "capture_chain.jsonl").read_text(encoding="utf-8").splitlines()
            chain_event = json.loads(first_chain[-1])

        self.assertEqual(len(result.sessions), 2)
        self.assertEqual(result.statuses[result.sessions[0]], "failed")
        self.assertEqual(result.statuses[result.sessions[1]], "finished")
        self.assertEqual(result.restarted_as[result.sessions[0]], result.sessions[1])
        self.assertEqual(first_job["result"]["child_returncode"], 1)
        self.assertEqual(first_job["result"]["timing"], result.restart_timing[result.sessions[0]])
        self.assertEqual(chain_event["child_returncode"], 1)
        self.assertEqual(chain_event["restarted_as"], result.sessions[1])
        self.assertEqual(chain_event["timing"], result.restart_timing[result.sessions[0]])

    def test_supervised_synthetic_process_soak_restarts_after_board_not_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_supervised_synthetic_process_soak(
                output_dir=Path(tmp),
                root_session_id="supervised-board-not-ready",
                duration_s=180,
                drain_interval_s=5,
                failure_modes=[BOARD_NOT_READY_FAILURE],
                part_capture_s=40,
                export_edf=False,
            )
            first_dir = Path(tmp) / result.sessions[0]
            first_metadata = json.loads((first_dir / "metadata.json").read_text(encoding="utf-8"))
            first_chain = (first_dir / "capture_chain.jsonl").read_text(encoding="utf-8").splitlines()
            first_chain_event = json.loads(first_chain[-1])
            second_metadata = json.loads(((Path(tmp) / result.sessions[1]) / "metadata.json").read_text(encoding="utf-8"))
            first_errors = [
                str(item.get("error") or "")
                for item in first_metadata.get("errors", [])
                if isinstance(item, dict)
            ]

        self.assertEqual(len(result.sessions), 2)
        self.assertEqual(result.statuses[result.sessions[0]], "failed")
        self.assertEqual(result.statuses[result.sessions[1]], "finished")
        self.assertEqual(result.restarted_as[result.sessions[0]], result.sessions[1])
        self.assertTrue(any("BOARD_NOT_READY_ERROR:7" in error for error in first_errors))
        self.assertTrue(any(item.get("stage") == PARENT_RECOVERY_STAGE for item in first_metadata["errors"]))
        self.assertEqual(first_chain_event["restarted_as"], result.sessions[1])
        self.assertEqual(first_chain_event["metadata_stage"], "parent_recovery_child_exit")
        self.assertEqual(first_chain_event["child_returncode"], PARENT_RECOVERY_EXIT_CODE)
        self.assertEqual(first_chain_event["timing"], result.restart_timing[result.sessions[0]])
        self.assertIn("session_started_to_failure_s", result.restart_timing[result.sessions[0]])
        self.assertIn("parent_recovery_request_to_parent_handled_s", result.restart_timing[result.sessions[0]])
        self.assertIn("brainflow_eeg_csv", first_metadata["files"])
        self.assertIn("brainflow_eeg_csv", second_metadata["files"])

    def test_supervised_synthetic_process_soak_restarts_after_startup_wedge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_supervised_synthetic_process_soak(
                output_dir=Path(tmp),
                root_session_id="supervised-startup-wedge",
                duration_s=180,
                drain_interval_s=5,
                failure_modes=[STARTUP_WEDGE_FAILURE],
                part_capture_s=20,
                export_edf=False,
                watchdog_timeout_s=2.0,
                watchdog_interval_s=0.05,
                terminate_grace_s=0.1,
                startup_wedge_sleep_s=5.0,
                startup_wedge_log_interval_s=0.05,
            )
            first_dir = Path(tmp) / result.sessions[0]
            first_metadata = json.loads((first_dir / "metadata.json").read_text(encoding="utf-8"))
            first_log = (first_dir / "record_worker.log").read_text(encoding="utf-8")
            first_chain = (first_dir / "capture_chain.jsonl").read_text(encoding="utf-8").splitlines()
            first_chain_event = json.loads(first_chain[-1])

        self.assertEqual(len(result.sessions), 2)
        self.assertEqual(result.statuses[result.sessions[0]], "failed")
        self.assertEqual(result.statuses[result.sessions[1]], "finished")
        self.assertEqual(result.restarted_as[result.sessions[0]], result.sessions[1])
        self.assertEqual(first_metadata.get("files"), {})
        self.assertTrue(any(item.get("stage") == "record_process_watchdog" for item in first_metadata["errors"]))
        self.assertIn("Found Muse device", first_log)
        self.assertIn("connect handshake still pending", first_log)
        self.assertNotIn("Connected to Muse Device", first_log)
        self.assertEqual(first_chain_event["restarted_as"], result.sessions[1])
        self.assertEqual(first_chain_event["metadata_stage"], "record_process_watchdog")
        self.assertIn(result.sessions[0], result.restart_timing)
        self.assertGreaterEqual(result.restart_timing[result.sessions[0]]["watchdog_elapsed_s"], 2.0)
        self.assertGreaterEqual(result.restart_timing[result.sessions[0]]["seconds_since_last_default_progress"], 2.0)
        self.assertFalse(result.restart_timing[result.sessions[0]]["has_default_segments"])

    def test_supervised_synthetic_process_soak_models_mixed_june1_failure_chain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_supervised_synthetic_process_soak(
                output_dir=Path(tmp),
                root_session_id="supervised-mixed-chain",
                duration_s=240,
                drain_interval_s=5,
                failure_modes=[
                    PARENT_RECOVERY_FAILURE,
                    STARTUP_WEDGE_FAILURE,
                    STARTUP_WEDGE_FAILURE,
                    PARENT_RECOVERY_FAILURE,
                ],
                part_capture_s=20,
                export_edf=False,
                watchdog_timeout_s=2.0,
                watchdog_interval_s=0.05,
                terminate_grace_s=0.1,
            )
            first_metadata = json.loads(((Path(tmp) / result.sessions[0]) / "metadata.json").read_text(encoding="utf-8"))
            second_metadata = json.loads(((Path(tmp) / result.sessions[1]) / "metadata.json").read_text(encoding="utf-8"))
            third_metadata = json.loads(((Path(tmp) / result.sessions[2]) / "metadata.json").read_text(encoding="utf-8"))
            fourth_metadata = json.loads(((Path(tmp) / result.sessions[3]) / "metadata.json").read_text(encoding="utf-8"))

        self.assertEqual(len(result.sessions), 5)
        self.assertEqual([result.statuses[session_id] for session_id in result.sessions[:-1]], ["failed"] * 4)
        self.assertEqual(result.statuses[result.sessions[-1]], "finished")
        self.assertIn("brainflow_eeg_csv", first_metadata["files"])
        self.assertEqual(second_metadata["files"], {})
        self.assertEqual(third_metadata["files"], {})
        self.assertIn("brainflow_eeg_csv", fourth_metadata["files"])
        self.assertEqual(result.restarted_as[result.sessions[0]], result.sessions[1])
        self.assertEqual(result.restarted_as[result.sessions[1]], result.sessions[2])
        self.assertEqual(result.restarted_as[result.sessions[2]], result.sessions[3])
        self.assertEqual(result.restarted_as[result.sessions[3]], result.sessions[4])
        self.assertEqual(set(result.restart_timing), set(result.sessions[:-1]))

    def test_stalled_process_launches_replacement_before_partial_artifact_assembly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_id = "restart-before-assembly"
            session_dir = store.base_dir / session_id
            started_at = datetime.now(timezone.utc).isoformat()
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=session_dir,
                requested_duration_s=7200,
                started_at=started_at,
                status="recording",
            )
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "session_id": session_id,
                        "started_at_iso": started_at,
                        "requested_duration_s": 7200,
                        "board": "muse-s",
                        "board_id": board_id_for("muse-s"),
                        "preset": "p61",
                        "files": {},
                        "errors": [],
                    }
                ),
                encoding="utf-8",
            )
            order: list[str] = []

            def capture_restart(config: RecorderConfig, *, root_session_id: str | None = None) -> None:
                del config, root_session_id
                order.append("start")

            def capture_finalize(*args: object, **kwargs: object) -> dict[str, object]:
                del args, kwargs
                order.append("finalize")
                return {"files": {}, "data_summary": {}, "capture_summary": {}}

            process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            try:
                with (
                    mock.patch.object(runtime, "_start_record_process", side_effect=capture_restart),
                    mock.patch(
                        "muse_sleep_lab.server.finalize_partial_recording_from_segments",
                        side_effect=capture_finalize,
                    ),
                ):
                    runtime._fail_stalled_record_process(
                        RecorderConfig(
                            session_id=session_id,
                            label="sleep",
                            board="muse-s",
                            minutes=120,
                            output_dir=store.base_dir,
                            preset="p61",
                        ),
                        process,
                        "synthetic transport loss",
                        restart_allowed=True,
                    )
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
            session = store.get_session(session_id)
            job = next(job for job in session["jobs"] if job["id"] == f"{session_id}:record")

        self.assertEqual(order, ["start", "finalize"])
        self.assertIn("failure_to_replacement_launch_s", job["result"]["timing"])

    def test_failed_part_finalization_error_keeps_replacement_lineage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            runtime = LabRuntime(store, LiveHub())
            session_id = "restart-finalization-failure"
            session_dir = store.base_dir / session_id
            started_at = datetime.now(timezone.utc).isoformat()
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=session_dir,
                requested_duration_s=7200,
                started_at=started_at,
                status="recording",
            )
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "session_id": session_id,
                        "started_at_iso": started_at,
                        "requested_duration_s": 7200,
                        "board": "muse-s",
                        "board_id": board_id_for("muse-s"),
                        "preset": "p61",
                        "files": {},
                        "errors": [],
                    }
                ),
                encoding="utf-8",
            )
            started_configs: list[RecorderConfig] = []

            def capture_restart(config: RecorderConfig, *, root_session_id: str | None = None) -> str:
                del root_session_id
                started_configs.append(config)
                return utc_now_iso()

            process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            try:
                with (
                    mock.patch.object(runtime, "_start_record_process", side_effect=capture_restart),
                    mock.patch(
                        "muse_sleep_lab.server.finalize_partial_recording_from_segments",
                        side_effect=RuntimeError("synthetic assembly failure"),
                    ),
                ):
                    runtime._fail_stalled_record_process(
                        RecorderConfig(
                            session_id=session_id,
                            label="sleep",
                            board="muse-s",
                            minutes=120,
                            output_dir=store.base_dir,
                            preset="p61",
                        ),
                        process,
                        "synthetic transport loss",
                        restart_allowed=True,
                    )
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
            session = store.get_session(session_id)
            job = next(job for job in session["jobs"] if job["id"] == f"{session_id}:record")

        self.assertEqual(job["result"]["restarted_as"], started_configs[0].session_id)
        self.assertTrue(job["result"]["repair_needed"])
        self.assertIn("synthetic assembly failure", job["result"]["partial_finalization_error"])

    def test_bounded_night_recovery_is_not_abandoned_at_legacy_24_restart_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            runtime = LabRuntime(store, LiveHub())
            session_id = "bounded-night-root"
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=store.base_dir / session_id,
                requested_duration_s=43200,
                started_at=datetime.now(timezone.utc).isoformat(),
                status="recording",
            )
            runtime._restart_counts[session_id] = 24
            restart = runtime._restart_config_after_stall(
                RecorderConfig(
                    session_id=session_id,
                    label="sleep",
                    board="muse-s",
                    output_dir=store.base_dir,
                    safety_cap_s=43200,
                    preset="p61",
                ),
                restart_allowed=True,
            )
            runtime._restart_counts[session_id] = 95
            last_allowed = runtime._restart_config_after_stall(
                RecorderConfig(
                    session_id=session_id,
                    label="sleep",
                    board="muse-s",
                    output_dir=store.base_dir,
                    safety_cap_s=43200,
                    preset="p61",
                ),
                restart_allowed=True,
            )
            exhausted = runtime._restart_config_after_stall(
                RecorderConfig(
                    session_id=session_id,
                    label="sleep",
                    board="muse-s",
                    output_dir=store.base_dir,
                    safety_cap_s=43200,
                    preset="p61",
                ),
                restart_allowed=True,
            )

        self.assertIsNotNone(restart)
        self.assertIsNotNone(last_allowed)
        self.assertIsNone(exhausted)

    def test_shutdown_inhibits_replacement_process_launch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = LabRuntime(LabStore(Path(tmp)), LiveHub())
            with runtime._lock:
                runtime._shutting_down = True
            with mock.patch("muse_sleep_lab.server.subprocess.Popen") as popen:
                with self.assertRaisesRegex(RuntimeError, "shutdown is in progress"):
                    runtime._start_record_process(
                        RecorderConfig(
                            session_id="shutdown-replacement",
                            label="sleep",
                            board="muse-s",
                            output_dir=Path(tmp),
                            preset="p61",
                        )
                    )

        popen.assert_not_called()

    def test_supervised_synthetic_stop_wedge_finalizes_partial_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = run_supervised_synthetic_stop_wedge(
                output_dir=Path(tmp),
                session_id="synthetic-stop-wedge",
                duration_s=120,
                part_capture_s=20,
                drain_interval_s=5,
                export_edf=False,
                stop_grace_s=0.2,
                terminate_grace_s=0.1,
            )
            metadata = json.loads(((Path(tmp) / result.session_id) / "metadata.json").read_text(encoding="utf-8"))

        self.assertEqual(result.status, "failed")
        self.assertIn("Stop requested", result.error or "")
        self.assertIn("brainflow_eeg_csv", result.files)
        self.assertIn("brainflow_imu_csv", result.files)
        self.assertIn("brainflow_ancillary_csv", result.files)
        self.assertEqual(result.child_returncode, -signal.SIGKILL)
        self.assertTrue(any(item.get("stage") == "parent_partial_finalize" for item in metadata["errors"]))

    def test_supervised_stop_wedge_cli_returns_json_failure_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = io.StringIO()
            mocked = SupervisedStopWedgeResult(
                session_id="cli-stop-wedge",
                status="failed",
                error="Stop request ignored by child process.",
                files={"brainflow_eeg_csv": "brainflow_eeg.csv.gz"},
                child_returncode=-9,
            )
            with (
                mock.patch(
                    "scripts.synthetic_capture_soak.run_supervised_synthetic_stop_wedge",
                    return_value=mocked,
                ) as stop_wedge_mock,
                contextlib.redirect_stdout(output),
            ):
                code = synthetic_capture_main(
                    [
                        "--supervised-stop-wedge",
                        "--session-id",
                        "cli-stop-wedge",
                        "--duration-s",
                        "120",
                        "--part-capture-s",
                        "20",
                        "--drain-interval-s",
                        "5",
                        "--skip-edf",
                        "--stop-grace-s",
                        "0.2",
                        "--terminate-grace-s",
                        "0.1",
                        "--output-dir",
                        tmp,
                    ]
                )
            payload = json.loads(output.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual(payload["root_session_id"], "cli-stop-wedge")
        self.assertEqual(payload["sessions"], ["cli-stop-wedge"])
        self.assertEqual(payload["statuses"], {"cli-stop-wedge": "failed"})
        self.assertEqual(payload["error"], "Stop request ignored by child process.")
        self.assertEqual(payload["files"], {"brainflow_eeg_csv": "brainflow_eeg.csv.gz"})
        self.assertEqual(payload["child_returncode"], -9)
        self.assertIn("restarted_as", payload)
        stop_wedge_mock.assert_called_once()
        call_kwargs = stop_wedge_mock.call_args.kwargs
        self.assertEqual(call_kwargs["output_dir"], Path(tmp))
        self.assertEqual(call_kwargs["session_id"], "cli-stop-wedge")
        self.assertEqual(call_kwargs["duration_s"], 120.0)
        self.assertEqual(call_kwargs["part_capture_s"], 20.0)
        self.assertEqual(call_kwargs["drain_interval_s"], 5.0)
        self.assertFalse(call_kwargs["export_edf"])
        self.assertEqual(call_kwargs["stop_grace_s"], 0.2)
        self.assertEqual(call_kwargs["terminate_grace_s"], 0.1)

    def test_supervised_stop_wedge_cli_success_status_maps_to_zero_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = io.StringIO()
            mocked = SupervisedStopWedgeResult(
                session_id="cli-stop-wedge-ok",
                status="finished",
                error=None,
                files={"brainflow_eeg_csv": "brainflow_eeg.csv"},
                child_returncode=0,
            )
            with (
                mock.patch(
                    "scripts.synthetic_capture_soak.run_supervised_synthetic_stop_wedge",
                    return_value=mocked,
                ) as stop_wedge_mock,
                contextlib.redirect_stdout(output),
            ):
                code = synthetic_capture_main(
                    [
                        "--supervised-stop-wedge",
                        "--session-id",
                        "cli-stop-wedge-ok",
                        "--duration-s",
                        "90",
                        "--part-capture-s",
                        "15",
                        "--output-dir",
                        tmp,
                    ]
                )
            payload = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(payload["statuses"]["cli-stop-wedge-ok"], "finished")
        self.assertIsNone(payload["error"])
        stop_wedge_mock.assert_called_once()


class ScoringHelperTests(unittest.TestCase):
    def test_scorer_result_schema_validates_required_keys(self) -> None:
        result = build_scorer_result(
            scorer="yasa_baseline",
            scorer_version="0.7.0",
            scorer_kind="baseline",
            started_at="2026-05-27T18:00:00+00:00",
            session_dir="recordings/demo",
            edf_file="recordings/demo/eeg.edf",
            channels=["AF7", "AF8"],
            primary_channel="AF7",
            epoch_count=2,
            stage_counts={"WAKE": 1, "N1": 1},
            confidence={"mean": 0.72, "median": 0.74, "low_confidence_epochs": 0, "epoch_count": 2},
            quality_flags={"low_confidence_epoch_count": 0, "review_needed_epoch_count": 0, "artifact_epoch_count": 0},
            outputs={"hypnogram_csv": "recordings/demo/hypnogram.csv"},
        )

        validate_scorer_result(result)
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["analysis_type"], "sleep_stage_scorer")
        self.assertEqual(result["input"]["primary_channel"], "AF7")

    def test_scorer_result_schema_rejects_missing_key(self) -> None:
        result = build_scorer_result(
            scorer="advanced_external",
            scorer_version="dev",
            scorer_kind="advanced_external",
            started_at="2026-05-27T18:00:00+00:00",
        )
        del result["quality_flags"]

        with self.assertRaises(ValueError):
            validate_scorer_result(result)

class SessionAnalysisRunnerTests(unittest.TestCase):
    def _write_active_durable_segment(self, session_dir: Path, *, seconds: int = 31) -> None:
        from brainflow.data_filter import DataFilter

        sfreq = 256
        sample_count = seconds * sfreq
        timestamps = np.arange(sample_count, dtype=np.float64) / sfreq
        data = np.zeros((10, sample_count), dtype=np.float64)
        data[1, :] = 20 * np.sin(2 * np.pi * 10 * timestamps)
        data[2, :] = 18 * np.sin(2 * np.pi * 8 * timestamps)
        data[3, :] = 16 * np.sin(2 * np.pi * 6 * timestamps)
        data[4, :] = 14 * np.sin(2 * np.pi * 12 * timestamps)
        data[9, :] = timestamps
        segment = session_dir / "segments" / "default" / "brainflow_default_segment_000001.csv"
        segment.parent.mkdir(parents=True, exist_ok=True)
        DataFilter.write_file(data, str(segment), "w")
        (session_dir / "segments").mkdir(parents=True, exist_ok=True)
        (session_dir / "segments" / "segment_index.jsonl").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "session_id": "active",
                    "board_id": board_id_for("synthetic"),
                    "stream_kind": "default",
                    "segment_index": 1,
                    "relative_path": "segments/default/brainflow_default_segment_000001.csv",
                    "complete": True,
                    "sample_count": sample_count,
                    "row_count": 10,
                },
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        (session_dir / "metadata.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "session_id": "active",
                    "started_at_iso": "2026-05-28T01:00:00+00:00",
                    "requested_duration_s": 7200,
                    "board": "synthetic",
                    "board_id": board_id_for("synthetic"),
                    "channel_map": channel_map(board_id_for("synthetic")),
                    "files": {},
                    "errors": [],
                }
            ),
            encoding="utf-8",
        )
        (session_dir / "manifest.json").write_text(
            json.dumps({"session": {"id": "active", "status": "recording", "output_dir": str(session_dir)}}),
            encoding="utf-8",
        )

    def test_materialize_capture_for_analysis_uses_completed_segments_without_root_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            self._write_active_durable_segment(session_dir)
            source_files = [
                session_dir / "metadata.json",
                session_dir / "manifest.json",
                session_dir / "segments" / "segment_index.jsonl",
            ]
            before = {path: path.read_bytes() for path in source_files}

            snapshot = materialize_capture_for_analysis(session_dir, run_id="unit-test")
            snapshot_metadata = json.loads((snapshot.path / "metadata.json").read_text(encoding="utf-8"))

            self.assertTrue(snapshot.path.is_relative_to((session_dir / "partial_analysis").resolve()))
            self.assertEqual(snapshot.sample_count, 31 * 256)
            self.assertEqual(snapshot.segment_counts["default"], 1)
            self.assertEqual(snapshot_metadata["analysis_scope"], "partial_in_progress")
            self.assertEqual(snapshot_metadata["materialization"]["kind"], "analysis_snapshot")
            self.assertTrue(snapshot_metadata["materialization"]["indexed_complete_segments_only"])
            self.assertEqual(snapshot_metadata["materialization"]["source_status"], "recording")
            self.assertIsNone(snapshot_metadata["materialization"]["source_stopped_at_iso"])
            self.assertNotIn("stopped_at_iso", snapshot_metadata)
            self.assertEqual(snapshot_metadata["actual_duration_s"], 31.0)
            cutoff = snapshot_metadata["materialization"]["segment_cutoff"]["default"]
            self.assertEqual(cutoff["count"], 1)
            self.assertEqual(len(cutoff["paths_sha256"]), 64)
            self.assertTrue((snapshot.path / "brainflow_eeg.csv.gz").exists())
            self.assertTrue((snapshot.path / "eeg.edf").exists())
            self.assertFalse((session_dir / "brainflow_eeg.csv.gz").exists())
            self.assertFalse((session_dir / "eeg.edf").exists())
            self.assertEqual({path: path.read_bytes() for path in source_files}, before)

    def test_materialize_capture_for_analysis_excludes_incomplete_and_unindexed_segments(self) -> None:
        from brainflow.data_filter import DataFilter

        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            self._write_active_durable_segment(session_dir)
            ignored = session_dir / "segments" / "default" / "brainflow_default_segment_000002.csv"
            DataFilter.write_file(np.ones((10, 128), dtype=np.float64), str(ignored), "w")
            with (session_dir / "segments" / "segment_index.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "stream_kind": "default",
                            "segment_index": 2,
                            "relative_path": "segments/default/brainflow_default_segment_000002.csv",
                            "complete": False,
                        }
                    )
                    + "\n"
                )

            with mock.patch("muse_sleep_lab.recording.export_eeg_edf", side_effect=RuntimeError("skip EDF")):
                snapshot = materialize_capture_for_analysis(session_dir, run_id="indexed-only")

        self.assertEqual(snapshot.segment_counts["default"], 1)
        self.assertEqual(snapshot.sample_count, 31 * 256)

    def test_materialize_capture_for_analysis_keeps_raw_eeg_when_derived_artifacts_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            self._write_active_durable_segment(session_dir)

            with (
                mock.patch.object(
                    capture_materialization_module,
                    "_write_signal_quality",
                    side_effect=RuntimeError("quality unavailable"),
                ),
                mock.patch.object(
                    capture_materialization_module,
                    "publish_edf_atomically",
                    side_effect=RuntimeError("EDF publication unavailable"),
                ),
            ):
                snapshot = materialize_capture_for_analysis(session_dir, run_id="derived-failures")
            snapshot_metadata = json.loads((snapshot.path / "metadata.json").read_text(encoding="utf-8"))
            raw_eeg_exists = (snapshot.path / "brainflow_eeg.csv.gz").is_file()
            incomplete_edf_exists = any(snapshot.path.glob("*eeg*.edf"))

        self.assertTrue(raw_eeg_exists)
        self.assertFalse(incomplete_edf_exists)
        self.assertNotIn("signal_quality_json", snapshot.outputs)
        self.assertNotIn("eeg_edf", snapshot.outputs)
        error_stages = {entry.get("stage") for entry in snapshot_metadata["errors"] if isinstance(entry, dict)}
        self.assertIn("analysis_snapshot_signal_quality", error_stages)
        self.assertIn("analysis_snapshot_export_eeg_edf", error_stages)

    def test_materialize_capture_for_analysis_removes_unpublished_staging_directory_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            self._write_active_durable_segment(session_dir)

            with (
                mock.patch.object(
                    capture_materialization_module,
                    "assemble_brainflow_csv",
                    return_value={"row_count": 0, "sample_count": 0},
                ),
                self.assertRaisesRegex(RuntimeError, "could not be assembled"),
            ):
                materialize_capture_for_analysis(session_dir, run_id="raw-failure")

            published = list((session_dir / "partial_analysis").iterdir())

            real_fsync_directory = capture_materialization_module._fsync_directory

            def fail_snapshot_root_fsync(directory: Path) -> None:
                if directory.name == "partial_analysis":
                    raise OSError("snapshot parent fsync failed")
                real_fsync_directory(directory)

            with (
                mock.patch.object(
                    capture_materialization_module,
                    "_fsync_directory",
                    side_effect=fail_snapshot_root_fsync,
                ),
                self.assertRaisesRegex(OSError, "snapshot parent fsync failed"),
            ):
                materialize_capture_for_analysis(session_dir, run_id="publish-failure")

            published_after_fsync_failure = list((session_dir / "partial_analysis").iterdir())

        self.assertEqual(published, [])
        self.assertEqual(published_after_fsync_failure, [])

    def test_materialize_capture_for_analysis_rejects_symlinked_snapshot_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            self._write_active_durable_segment(session_dir)
            redirected = session_dir / "redirected"
            redirected.mkdir()
            (session_dir / "partial_analysis").symlink_to(redirected, target_is_directory=True)

            with self.assertRaisesRegex(RuntimeError, "cannot be a symbolic link"):
                materialize_capture_for_analysis(session_dir, run_id="symlink-root")

    def test_materialize_capture_for_analysis_rejects_noncanonical_complete_rows(self) -> None:
        invalid_paths = [
            "metadata.json",
            "segments/auxiliary/brainflow_auxiliary_segment_000001.csv",
        ]
        for invalid_path in invalid_paths:
            with self.subTest(relative_path=invalid_path), tempfile.TemporaryDirectory() as tmp:
                session_dir = Path(tmp)
                self._write_active_durable_segment(session_dir)
                index_path = session_dir / "segments" / "segment_index.jsonl"
                row = json.loads(index_path.read_text(encoding="utf-8"))
                row["relative_path"] = invalid_path
                index_path.write_text(json.dumps(row) + "\n", encoding="utf-8")

                with self.assertRaisesRegex(RuntimeError, "canonical default segment path"):
                    materialize_capture_for_analysis(session_dir, run_id="noncanonical")

    def test_materialize_capture_for_analysis_rejects_symlinked_segment_ancestor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            self._write_active_durable_segment(session_dir)
            default_dir = session_dir / "segments" / "default"
            redirected = session_dir / "redirected-default"
            default_dir.rename(redirected)
            default_dir.symlink_to(redirected, target_is_directory=True)

            with self.assertRaisesRegex(RuntimeError, "traverses a symbolic link"):
                materialize_capture_for_analysis(session_dir, run_id="ancestor-symlink")

    def test_materialize_capture_for_analysis_rejects_malformed_complete_segment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            self._write_active_durable_segment(session_dir)
            segment = session_dir / "segments" / "default" / "brainflow_default_segment_000001.csv"
            segment.write_text("not a BrainFlow CSV\n", encoding="utf-8")

            with self.assertRaisesRegex(RuntimeError, "Could not materialize complete default segment"):
                materialize_capture_for_analysis(session_dir, run_id="malformed")
            published = list((session_dir / "partial_analysis").iterdir())

        self.assertEqual(published, [])

class BackendLifecycleTests(unittest.TestCase):
    def test_backend_projects_and_streams_only_cataloged_session_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = LabStore(root / "recordings")
            session_id = "session detail"
            session_dir = store.base_dir / session_id
            store.create_session(
                session_id=session_id,
                label="artifact review",
                board="synthetic",
                board_id=-1,
                preset=None,
                output_dir=session_dir,
                requested_duration_s=60,
                started_at="2026-05-27T18:00:00+00:00",
            )
            eeg_path = session_dir / "EEG sample.csv"
            eeg_bytes = b"timestamp,TP9\n1,2\n"
            eeg_path.write_bytes(eeg_bytes)
            store.add_artifact(
                session_id,
                Artifact(
                    "brainflow_eeg_csv",
                    str(eeg_path),
                    {"source": str(eeg_path), "outside": str(root / "private" / "source.csv")},
                ),
            )
            missing_path = session_dir / "missing.json"
            store.add_artifact(session_id, Artifact("missing_json", str(missing_path)))
            directory_path = session_dir / "directory"
            directory_path.mkdir()
            store.add_artifact(session_id, Artifact("directory", str(directory_path)))
            outside_path = root / "outside.txt"
            outside_path.write_text("outside", encoding="utf-8")
            store.add_artifact(session_id, Artifact("outside", str(outside_path)))
            symlink_path = session_dir / "outside-link.txt"
            symlink_path.symlink_to(outside_path)
            store.add_artifact(session_id, Artifact("symlink", str(symlink_path)))
            large_path = session_dir / "large.bin"
            with large_path.open("wb") as handle:
                handle.truncate(MAX_FILE_RESPONSE_BYTES + 1)
            store.add_artifact(session_id, Artifact("large_binary", str(large_path)))

            other_dir = store.base_dir / "other"
            store.create_session(
                session_id="other",
                label="other",
                board="synthetic",
                board_id=-1,
                preset=None,
                output_dir=other_dir,
                requested_duration_s=60,
                started_at="2026-05-27T18:01:00+00:00",
            )
            store.upsert_job(
                job_id=f"{session_id}:analysis",
                session_id=session_id,
                kind="analysis",
                lane="analysis",
                title="Artifact projection test",
                status="done",
                progress=1.0,
                result={"private_output": str(eeg_path)},
                error=f"Missing EDF file: {eeg_path}",
            )

            catalog = store.get_session(session_id)
            artifact_ids = {artifact["kind"]: artifact["id"] for artifact in catalog["artifacts"]}
            self.assertIsNone(store.get_artifact("other", artifact_ids["brainflow_eeg_csv"]))

            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime, local_token="artifact-token")
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            encoded_session_id = quote(session_id, safe="")
            detail_url = f"{base_url}/api/sessions/{encoded_session_id}"
            cookie = _local_token_cookie(detail_url)

            try:
                with urlopen(Request(detail_url, headers={"Cookie": cookie}), timeout=10) as response:
                    detail_payload = json.loads(response.read().decode("utf-8"))["session"]
                with urlopen(Request(f"{base_url}/api/sessions", headers={"Cookie": cookie}), timeout=10) as response:
                    catalog_payload = json.loads(response.read().decode("utf-8"))
                with urlopen(Request(f"{base_url}/api/jobs", headers={"Cookie": cookie}), timeout=10) as response:
                    jobs_payload = json.loads(response.read().decode("utf-8"))

                initial_detail_revision = detail_payload["artifact_revision"]
                initial_catalog_revision = next(
                    session["artifact_revision"]
                    for session in catalog_payload["sessions"]
                    if session["id"] == session_id
                )
                late_path = session_dir / "late-metadata.json"
                late_path.write_text("{}\n", encoding="utf-8")
                store.add_artifact(session_id, Artifact("metadata", str(late_path)))
                with urlopen(Request(detail_url, headers={"Cookie": cookie}), timeout=10) as response:
                    late_detail_payload = json.loads(response.read().decode("utf-8"))["session"]
                with urlopen(Request(f"{base_url}/api/sessions", headers={"Cookie": cookie}), timeout=10) as response:
                    late_catalog_payload = json.loads(response.read().decode("utf-8"))
                late_catalog_revision = next(
                    session["artifact_revision"]
                    for session in late_catalog_payload["sessions"]
                    if session["id"] == session_id
                )
                self.assertEqual(detail_payload["status"], late_detail_payload["status"])
                self.assertGreater(late_detail_payload["artifact_revision"], initial_detail_revision)
                self.assertGreater(late_catalog_revision, initial_catalog_revision)

                artifacts = {artifact["kind"]: artifact for artifact in detail_payload["artifacts"]}
                download_url = artifacts["brainflow_eeg_csv"]["downloadUrl"]
                with urlopen(Request(f"{base_url}{download_url}", headers={"Cookie": cookie}), timeout=10) as response:
                    downloaded = response.read()
                    download_headers = response.headers

                large_url = artifacts["large_binary"]["downloadUrl"]
                with urlopen(Request(f"{base_url}{large_url}", headers={"Cookie": cookie}), timeout=10) as response:
                    large_status = response.status
                    large_length = int(response.headers["Content-Length"])
                    self.assertEqual(len(response.read(64)), 64)

                rejected_codes = []
                rejected_urls = [
                    f"{base_url}/api/sessions/other/artifacts/{artifact_ids['brainflow_eeg_csv']}/download",
                    f"{base_url}/api/sessions/{encoded_session_id}/artifacts/{artifact_ids['missing_json']}/download",
                    f"{base_url}/api/sessions/{encoded_session_id}/artifacts/{artifact_ids['directory']}/download",
                    f"{base_url}/api/sessions/{encoded_session_id}/artifacts/{artifact_ids['outside']}/download",
                    f"{base_url}/api/sessions/{encoded_session_id}/artifacts/{artifact_ids['symlink']}/download",
                    f"{base_url}/api/sessions/{encoded_session_id}/artifacts/999999/download",
                ]
                for rejected_url in rejected_urls:
                    with self.assertRaises(HTTPError) as rejected:
                        urlopen(Request(rejected_url, headers={"Cookie": cookie}), timeout=10)
                    rejected_codes.append(rejected.exception.code)
                with self.assertRaises(HTTPError) as unauthenticated:
                    urlopen(Request(f"{base_url}{download_url}"), timeout=10)
                with self.assertRaises(HTTPError) as broad_recordings_route:
                    urlopen(
                        Request(
                            f"{base_url}/recordings/{encoded_session_id}/{quote(eeg_path.name)}",
                            headers={"Cookie": cookie},
                        ),
                        timeout=10,
                    )
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        serialized_detail = json.dumps(detail_payload, sort_keys=True)
        self.assertNotIn("output_dir", detail_payload)
        self.assertNotIn("manifest_path", detail_payload)
        self.assertNotIn(str(root), serialized_detail)
        self.assertNotIn(str(root), json.dumps(catalog_payload, sort_keys=True))
        self.assertNotIn(str(root), json.dumps(jobs_payload, sort_keys=True))
        self.assertNotIn("output_dir", json.dumps(catalog_payload, sort_keys=True))
        self.assertNotIn("manifest_path", json.dumps(catalog_payload, sort_keys=True))
        self.assertNotIn("private_output", json.dumps(jobs_payload, sort_keys=True))
        self.assertIn("Missing EDF file: [local data]", json.dumps(jobs_payload, sort_keys=True))
        self.assertNotIn("report_url", detail_payload)
        projected_summary = next(session for session in catalog_payload["sessions"] if session["id"] == session_id)
        self.assertNotIn("report_url", projected_summary)
        self.assertEqual(artifacts["brainflow_eeg_csv"]["fileName"], "EEG sample.csv")
        self.assertEqual(artifacts["brainflow_eeg_csv"]["relativePath"], "EEG sample.csv")
        self.assertEqual(artifacts["brainflow_eeg_csv"]["sizeBytes"], len(downloaded))
        self.assertEqual(artifacts["brainflow_eeg_csv"]["contentType"], "text/csv")
        self.assertTrue(artifacts["brainflow_eeg_csv"]["modifiedAt"].endswith("+00:00"))
        self.assertEqual(artifacts["brainflow_eeg_csv"]["metadata"]["source"], "EEG sample.csv")
        self.assertEqual(artifacts["brainflow_eeg_csv"]["metadata"]["outside"], "[redacted path]")
        self.assertTrue(artifacts["brainflow_eeg_csv"]["available"])
        self.assertIsNone(artifacts["missing_json"]["downloadUrl"])
        self.assertFalse(artifacts["outside"]["available"])
        self.assertEqual(downloaded, eeg_bytes)
        self.assertEqual(download_headers.get("Cache-Control"), "no-store")
        self.assertEqual(download_headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn("attachment", download_headers.get("Content-Disposition", ""))
        self.assertIn("EEG%20sample.csv", download_headers.get("Content-Disposition", ""))
        self.assertEqual(large_status, 200)
        self.assertEqual(large_length, MAX_FILE_RESPONSE_BYTES + 1)
        self.assertEqual(rejected_codes, [404] * len(rejected_codes))
        self.assertEqual(unauthenticated.exception.code, 401)
        self.assertIsNone(unauthenticated.exception.headers.get("Set-Cookie"))
        self.assertEqual(broad_recordings_route.exception.code, 404)

    def test_backend_rejects_invalid_file_transfer_capacity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            with self.assertRaisesRegex(ValueError, "at least 1"):
                LabHTTPServer(("127.0.0.1", 0), store, hub, runtime, max_concurrent_file_transfers=0)

    def test_static_server_rejects_escape_and_missing_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            static_dir = root / "static"
            sibling = root / "static-private"
            static_dir.mkdir()
            sibling.mkdir()
            (static_dir / "index.html").write_text("app shell", encoding="utf-8")
            (sibling / "secret.txt").write_text("must stay private", encoding="utf-8")
            store = LabStore(root / "recordings")
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            with mock.patch("muse_sleep_lab.server.STATIC_DIR", static_dir):
                server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime)
                thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
                thread.start()
                base_url = f"http://127.0.0.1:{server.server_address[1]}"

                try:
                    with socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=10) as client:
                        client.sendall(
                            (
                                "GET /../static-private/secret.txt HTTP/1.1\r\n"
                                f"Host: 127.0.0.1:{server.server_address[1]}\r\n"
                                "Connection: close\r\n\r\n"
                            ).encode("ascii")
                        )
                        chunks = []
                        while chunk := client.recv(4096):
                            chunks.append(chunk)
                        escaped_response = b"".join(chunks)
                    with self.assertRaises(HTTPError) as missing_asset:
                        urlopen(Request(f"{base_url}/assets/missing.js"), timeout=10)
                    with urlopen(Request(f"{base_url}/archive"), timeout=10) as response:
                        spa_fallback = response.read().decode("utf-8")
                finally:
                    runtime.stop_all_recorders(timeout_s=2)
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=2)

        self.assertIn(b" 404 ", escaped_response.split(b"\r\n", 1)[0])
        self.assertNotIn(b"must stay private", escaped_response)
        self.assertEqual(missing_asset.exception.code, 404)
        self.assertEqual(spa_fallback, "app shell")

    def test_backend_serves_every_asset_referenced_by_installed_ui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"

            try:
                with urlopen(Request(f"{base_url}/"), timeout=10) as response:
                    index_html = response.read().decode("utf-8")
                asset_paths = re.findall(r'(?:src|href)="(/assets/[^"]+)"', index_html)
                served_assets: list[tuple[str, int, str]] = []
                for asset_path in asset_paths:
                    with urlopen(Request(f"{base_url}{asset_path}"), timeout=10) as response:
                        served_assets.append(
                            (
                                asset_path,
                                len(response.read()),
                                response.headers.get_content_type(),
                            )
                        )
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        self.assertGreaterEqual(len(served_assets), 2)
        self.assertTrue(all(size > 0 for _, size, _ in served_assets))
        self.assertIn("text/css", {content_type for _, _, content_type in served_assets})
        self.assertIn("text/javascript", {content_type for _, _, content_type in served_assets})

    def test_backend_served_ui_runtime_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime, local_token="runtime-smoke-token")
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            host, port = server.server_address
            base_url = f"http://{host}:{port}"

            try:
                with urlopen(Request(f"{base_url}/"), timeout=10) as response:
                    index_html = response.read().decode("utf-8")
                    cookie = (response.headers.get("Set-Cookie") or "").split(";", 1)[0]
                    root_cache_control = response.headers.get("Cache-Control")

                asset_paths = re.findall(r'(?:src|href)="(/assets/[^"]+)"', index_html)
                asset_types = set()
                asset_cache_controls = set()
                for asset_path in asset_paths:
                    with urlopen(Request(f"{base_url}{asset_path}"), timeout=10) as response:
                        self.assertGreater(len(response.read()), 0)
                        asset_types.add(response.headers.get_content_type())
                        asset_cache_controls.add(response.headers.get("Cache-Control"))

                api_payloads = {}
                api_cache_controls = set()
                for route in ("preflight", "sessions", "jobs"):
                    request = Request(f"{base_url}/api/{route}", headers={"Cookie": cookie})
                    with urlopen(request, timeout=10) as response:
                        api_payloads[route] = json.loads(response.read().decode("utf-8"))
                        api_cache_controls.add(response.headers.get("Cache-Control"))

                with socket.create_connection((host, port), timeout=10) as client:
                    client.settimeout(10)
                    client.sendall(
                        (
                            "GET /ws/live HTTP/1.1\r\n"
                            f"Host: {host}:{port}\r\n"
                            f"Origin: {base_url}\r\n"
                            "Upgrade: websocket\r\n"
                            "Connection: Upgrade\r\n"
                            "Sec-WebSocket-Version: 13\r\n"
                            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"  # gitleaks:allow -- RFC 6455 sample nonce
                            f"Cookie: {cookie}\r\n\r\n"
                        ).encode("ascii")
                    )
                    response_bytes = bytearray()
                    while b"\r\n\r\n" not in response_bytes:
                        response_bytes.extend(client.recv(4096))
                    response_headers, frame_bytes = bytes(response_bytes).split(b"\r\n\r\n", 1)
                    while len(frame_bytes) < 2:
                        frame_bytes += client.recv(4096)
                    length_code = frame_bytes[1] & 0x7F
                    offset = 2
                    if length_code == 126:
                        while len(frame_bytes) < 4:
                            frame_bytes += client.recv(4096)
                        payload_length = int.from_bytes(frame_bytes[2:4], "big")
                        offset = 4
                    elif length_code == 127:
                        while len(frame_bytes) < 10:
                            frame_bytes += client.recv(4096)
                        payload_length = int.from_bytes(frame_bytes[2:10], "big")
                        offset = 10
                    else:
                        payload_length = length_code
                    while len(frame_bytes) < offset + payload_length:
                        frame_bytes += client.recv(4096)
                    live_event = json.loads(frame_bytes[offset : offset + payload_length].decode("utf-8"))
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        self.assertIn("muse_sleep_lab_token=runtime-smoke-token", cookie)
        self.assertGreaterEqual(len(asset_paths), 2)
        self.assertIn("text/css", asset_types)
        self.assertIn("text/javascript", asset_types)
        self.assertEqual(root_cache_control, "no-cache")
        self.assertEqual(asset_cache_controls, {"public, max-age=31536000, immutable"})
        self.assertEqual(api_cache_controls, {"no-store"})
        self.assertIn("preflight", api_payloads["preflight"])
        self.assertIn("sessions", api_payloads["sessions"])
        self.assertIn("nights", api_payloads["sessions"])
        self.assertIn("jobs", api_payloads["jobs"])
        self.assertIn(b" 101 ", response_headers.split(b"\r\n", 1)[0])
        self.assertEqual(frame_bytes[0], 0x81)
        self.assertEqual(live_event["type"], "hello")

    def test_recording_safety_payload_is_explicit(self) -> None:
        self.assertEqual(_recording_safety_from_payload({}), (True, None))
        self.assertEqual(_recording_safety_from_payload({"run_until_stopped": False, "safety_cap_s": "1"}), (False, 3.0))
        self.assertEqual(_recording_safety_from_payload({"run_until_stopped": False, "safety_cap_s": 90000}), (False, 43200))
        self.assertEqual(_recording_safety_from_payload({"run_until_stopped": True, "safety_cap_s": "abc"}), (True, None))
        with self.assertRaises(ValueError):
            _recording_safety_from_payload({"minutes": 30})
        with self.assertRaises(ValueError):
            _recording_safety_from_payload({"run_until_stopped": False})

    def test_backend_api_rejects_legacy_minutes_payload_as_bad_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"

            try:
                with self.assertRaises(HTTPError) as caught:
                    _json_request(f"{base_url}/api/sessions/start", {"label": "legacy", "board": "synthetic", "minutes": 1})
                body = json.loads(caught.exception.read().decode("utf-8"))
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        self.assertEqual(caught.exception.code, 400)
        self.assertIn("safety_cap_s", body["error"])

    def test_backend_requires_local_token_for_api_and_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime, local_token="test-token")
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"

            try:
                root_request = Request(f"{base_url}/")
                with urlopen(root_request, timeout=10) as response:
                    cookie = response.headers.get("Set-Cookie") or ""
                with urlopen(Request(f"{base_url}/__muse_sleep_lab_bootstrap__"), timeout=10) as response:
                    bootstrap_cookie = response.headers.get("Set-Cookie") or ""
                    bootstrap_type = response.headers.get("Content-Type") or ""
                with self.assertRaises(HTTPError) as missing:
                    urlopen(Request(f"{base_url}/api/preflight"), timeout=10)
                authorized = Request(f"{base_url}/api/preflight", headers={"Cookie": "muse_sleep_lab_token=test-token"})
                with urlopen(authorized, timeout=10) as response:
                    preflight = json.loads(response.read().decode("utf-8"))
                header_authorized = Request(f"{base_url}/api/jobs", headers={"X-Muse-Sleep-Lab-Token": "test-token"})
                with urlopen(header_authorized, timeout=10) as response:
                    jobs = json.loads(response.read().decode("utf-8"))
                with self.assertRaises(HTTPError) as query_token:
                    urlopen(Request(f"{base_url}/api/jobs?token=test-token"), timeout=10)
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        self.assertIn("muse_sleep_lab_token=test-token", cookie)
        self.assertIn("muse_sleep_lab_token=test-token", bootstrap_cookie)
        self.assertIn("Path=/", bootstrap_cookie)
        self.assertIn("SameSite=Strict", bootstrap_cookie)
        self.assertIn("HttpOnly", bootstrap_cookie)
        self.assertEqual(bootstrap_type, "text/html")
        self.assertEqual(missing.exception.code, 401)
        self.assertIsNone(missing.exception.headers.get("Set-Cookie"))
        self.assertEqual(query_token.exception.code, 401)
        self.assertIsNone(query_token.exception.headers.get("Set-Cookie"))
        self.assertIn("preflight", preflight)
        self.assertEqual(preflight["preflight"]["data"]["recordings_root"], str(Path(tmp).resolve()))
        self.assertIn("jobs", jobs)

    def test_backend_rejects_untrusted_host_and_origin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime, local_token="test-token")
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"

            try:
                with self.assertRaises(HTTPError) as bad_host:
                    urlopen(
                        Request(
                            f"{base_url}/api/preflight",
                            headers={"Host": "evil.test", "X-Muse-Sleep-Lab-Token": "test-token"},
                        ),
                        timeout=10,
                    )
                with self.assertRaises(HTTPError) as bad_origin:
                    urlopen(
                        Request(
                            f"{base_url}/api/preflight",
                            headers={"Origin": "https://evil.test", "X-Muse-Sleep-Lab-Token": "test-token"},
                        ),
                        timeout=10,
                    )
                with self.assertRaises(HTTPError) as bad_bootstrap_origin:
                    urlopen(
                        Request(
                            f"{base_url}/__muse_sleep_lab_bootstrap__",
                            headers={"Origin": "https://evil.test"},
                        ),
                        timeout=10,
                    )
                allowed_origin = Request(
                    f"{base_url}/api/preflight",
                    headers={"Origin": "http://localhost:5173", "X-Muse-Sleep-Lab-Token": "test-token"},
                )
                with urlopen(allowed_origin, timeout=10) as response:
                    cors_origin = response.headers.get("Access-Control-Allow-Origin")
                    credentials = response.headers.get("Access-Control-Allow-Credentials")
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        self.assertEqual(bad_host.exception.code, 403)
        self.assertEqual(bad_origin.exception.code, 403)
        self.assertEqual(bad_bootstrap_origin.exception.code, 403)
        self.assertIsNone(bad_bootstrap_origin.exception.headers.get("Set-Cookie"))
        self.assertEqual(cors_origin, "http://localhost:5173")
        self.assertEqual(credentials, "true")

    def test_websocket_origin_is_rejected_before_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime, local_token="test-token")
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"

            try:
                with self.assertRaises(HTTPError) as bad_origin:
                    urlopen(
                        Request(
                            f"{base_url}/ws/live",
                            headers={"Origin": "https://evil.test", "X-Muse-Sleep-Lab-Token": "test-token"},
                        ),
                        timeout=10,
                    )
                with self.assertRaises(HTTPError) as allowed_origin_missing_upgrade:
                    urlopen(
                        Request(
                            f"{base_url}/ws/live",
                            headers={
                                "Origin": f"http://127.0.0.1:{server.server_address[1]}",
                                "X-Muse-Sleep-Lab-Token": "test-token",
                            },
                        ),
                        timeout=10,
                    )
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        self.assertEqual(bad_origin.exception.code, 403)
        self.assertEqual(allowed_origin_missing_upgrade.exception.code, 400)

    def test_backend_refuses_non_loopback_bind_host(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                run_server(host="0.0.0.0", port=0, recordings_dir=Path(tmp))
            with self.assertRaises(ValueError):
                run_server(host="", port=0, recordings_dir=Path(tmp))
            store = LabStore(Path(tmp))
            with self.assertRaises(ValueError):
                LabHTTPServer(("0.0.0.0", 0), store, LiveHub(), LabRuntime(store, LiveHub()))

    def test_backend_rejects_oversized_json_body(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime, local_token="test-token")
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                with socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=10) as client:
                    request = (
                        f"POST /api/sessions/start HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{server.server_address[1]}\r\n"
                        f"Content-Length: {MAX_REQUEST_BODY_BYTES + 1}\r\n"
                        "X-Muse-Sleep-Lab-Token: test-token\r\n"
                        "Connection: close\r\n\r\n"
                    ).encode("ascii")
                    client.sendall(request)
                    response = client.recv(1024)
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        self.assertIn(b"413", response)

    def test_support_bundle_redacts_sensitive_session_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_id = "20260610-223344-sleep-abcdef"
            session_dir = Path(tmp) / session_id
            session_dir.mkdir()
            user_root = "/" + "Users/example"
            user_recording_path = "/" + "Users/example/Muse-Sleep-Lab/" + "recordings/" + session_id
            user_raw_path = "/" + "Users/example/raw"
            (session_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "session_id": "20260610-223344-sleep-abcdef",
                        "started_at_iso": "2026-06-10T22:33:44+00:00",
                        "serial_number": "MuseS-1234",
                        "mac_address": "AA:BB:CC:DD:EE:FF",
                        "output_dir": user_recording_path,
                        "errors": [{"error": "BOARD_NOT_CREATED_ERROR:15 at /private/tmp/session"}],
                    }
                ),
                encoding="utf-8",
            )
            (session_dir / "record_worker.log").write_text(
                f"2026-06-10T22:33:44+00:00 Found MuseS-1234 at AA:BB:CC:DD:EE:FF {user_raw_path}\n"
                "2026-06-10 22:33:44 path with spaces " + "/" + "Users/example/Muse Sleep Lab/raw\n",
                encoding="utf-8",
            )
            (session_dir / "MuseS-1234.log").write_text("should not be bundled\n", encoding="utf-8")

            bundle = build_support_bundle(session_dir, Path(tmp) / "bundle.zip")
            with zipfile.ZipFile(bundle) as opened:
                names = opened.namelist()
                metadata = opened.read("metadata.json").decode("utf-8")
                log = opened.read("record_worker.log").decode("utf-8")
                summary = opened.read("support_summary.json").decode("utf-8")

        combined = "\n".join([metadata, log, summary])
        self.assertIn("BOARD_NOT_CREATED_ERROR:15", combined)
        self.assertIn("[REDACTED]", metadata)
        self.assertIn("[REDACTED_MUSE_DEVICE]", log)
        self.assertNotIn("MuseS-1234.log", names)
        self.assertNotIn("MuseS-1234", combined)
        self.assertNotIn("AA:BB:CC:DD:EE:FF", combined)
        self.assertNotIn(user_root, combined)
        self.assertNotIn("2026-06-10T22:33:44+00:00", combined)
        self.assertNotIn("2026-06-10 22:33:44", combined)

    def test_support_bundle_bounds_large_input_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "session"
            session_dir.mkdir()
            (session_dir / "record_worker.log").write_bytes(b"x" * (MAX_SUPPORT_FILE_BYTES + 1))

            bundle = build_support_bundle(session_dir, Path(tmp) / "bundle.zip")

            with zipfile.ZipFile(bundle) as opened:
                body = opened.read("record_worker.log").decode("utf-8")
        self.assertIn("exceeds", body)

    def test_support_bundle_normalizes_spaced_sensitive_keys(self) -> None:
        device_name = "MuseS-" + "ABCD"
        user_path = "/" + "Users/example/Muse Sleep Lab"

        redacted = redact_json({"device name": device_name, "output-dir": user_path})

        self.assertEqual(redacted, {"device name": "[REDACTED]", "output-dir": "[REDACTED]"})

    def test_support_bundle_rejects_unsafe_output_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "session"
            session_dir.mkdir()
            source = session_dir / "metadata.json"
            source.write_text("{}", encoding="utf-8")

            with self.assertRaises(ValueError):
                build_support_bundle(session_dir, source)
            with self.assertRaises(ValueError):
                build_support_bundle(session_dir, Path(tmp) / "bundle.tar")

    def test_support_bundle_rejects_allowlisted_source_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session_dir = root / "session"
            session_dir.mkdir()
            outside = root / "outside.log"
            outside.write_text("private", encoding="utf-8")
            (session_dir / "record_worker.log").symlink_to(outside)

            with self.assertRaises(ValueError):
                build_support_bundle(session_dir, root / "bundle.zip")
            self.assertFalse((root / "bundle.zip").exists())

    def test_support_bundle_rejects_symlinked_session_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_session = root / "real-session"
            real_session.mkdir()
            (real_session / "metadata.json").write_text("{}", encoding="utf-8")
            linked_session = root / "linked-session"
            linked_session.symlink_to(real_session, target_is_directory=True)

            with self.assertRaises(ValueError):
                build_support_bundle(linked_session, root / "bundle.zip")
            self.assertFalse((root / "bundle.zip").exists())

    def test_support_bundle_output_is_private_and_preserves_existing_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session_dir = root / "session"
            session_dir.mkdir()
            (session_dir / "metadata.json").write_text("{}", encoding="utf-8")
            output = root / "bundle.zip"
            bundle = build_support_bundle(session_dir, output)
            self.assertEqual(bundle, output)
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)

            output.write_bytes(b"keep me")
            with self.assertRaises(ValueError):
                build_support_bundle(session_dir, output)
            self.assertEqual(output.read_bytes(), b"keep me")

            link = root / "link.zip"
            link.symlink_to(output)
            with self.assertRaises(ValueError):
                build_support_bundle(session_dir, link)
            self.assertTrue(link.is_symlink())

    def test_support_bundle_cleans_temp_file_when_bundle_exceeds_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session_dir = root / "session"
            session_dir.mkdir()
            (session_dir / "metadata.json").write_text("{}", encoding="utf-8")
            output = root / "bundle.zip"
            with mock.patch.object(support_bundle_module, "MAX_SUPPORT_BUNDLE_BYTES", 1):
                with self.assertRaises(ValueError):
                    build_support_bundle(session_dir, output)
            self.assertFalse(output.exists())
            self.assertEqual(list(root.glob(f".{output.name}.*.tmp")), [])

    def test_support_bundle_removes_publication_when_directory_fsync_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session_dir = root / "session"
            session_dir.mkdir()
            (session_dir / "metadata.json").write_text("{}", encoding="utf-8")
            output = root / "bundle.zip"

            with mock.patch.object(os, "fsync", side_effect=[None, OSError("fsync failed")]):
                with self.assertRaises(OSError):
                    build_support_bundle(session_dir, output)

            self.assertFalse(output.exists())
            self.assertEqual(list(root.glob(f".{output.name}.*.tmp")), [])

    def test_record_worker_crash_marks_active_session_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_dir = Path(tmp) / "crash-session"
            store.create_session(
                session_id="crash-session",
                label="sleep",
                board="synthetic",
                board_id=board_id_for("synthetic"),
                preset="synthetic",
                output_dir=session_dir,
                requested_duration_s=None,
                started_at="2026-06-10T05:00:00+00:00",
                status="recording",
            )
            config = RecorderConfig(session_id="crash-session", label="sleep", board="synthetic", output_dir=Path(tmp))

            with mock.patch("muse_sleep_lab.server.record_session", side_effect=RuntimeError("recorder crashed")):
                runtime._record_worker(config, Event())

            session = store.get_session("crash-session")
            job = next(item for item in session["jobs"] if item["id"] == "crash-session:record")

        self.assertEqual(session["status"], "failed")
        self.assertEqual(session["error"], "recorder crashed")
        self.assertEqual(job["status"], "failed")

    def test_record_process_monitor_forwards_live_payload_without_persisting_samples(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            subscriber = hub.subscribe()
            live_line = (
                '__MUSE_LIVE__ {"type":"live","session_id":"live-log-test",'
                '"samples":[[123.456,789.012]]}'
            )
            process = subprocess.Popen(
                [sys.executable, "-c", f"print({live_line!r}); raise SystemExit(1)"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            log_file = store.base_dir / "live-log-test" / "record_worker.log"
            log_file.parent.mkdir(parents=True)
            runtime._record_process_monitor(
                RecorderConfig(
                    session_id="live-log-test",
                    label="sleep",
                    board="synthetic",
                    output_dir=store.base_dir,
                ),
                process,
                log_file,
            )
            events = [subscriber.get_nowait(), subscriber.get_nowait()]
            log_text = log_file.read_text(encoding="utf-8")

        self.assertTrue(any(event.get("type") == "live" for event in events))
        self.assertNotIn("__MUSE_LIVE__", log_text)
        self.assertNotIn("123.456", log_text)

    def test_record_process_watchdog_ignores_log_growth_after_segments_exist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "session"
            index = session_dir / "segments" / "segment_index.jsonl"
            log_file = session_dir / "record_worker.log"
            index.parent.mkdir(parents=True)
            index.write_text(
                json.dumps({"stream_kind": "default", "segment_index": 1, "sample_count": 512}) + "\n",
                encoding="utf-8",
            )
            log_file.write_text("Found Muse device\n", encoding="utf-8")

            state = _record_process_progress_state(session_dir, log_file)
            reason = _record_process_stall_reason(
                state=state,
                started_monotonic=0.0,
                last_progress_monotonic=10.0,
                now_monotonic=200.0,
                timeout_s=120.0,
            )

            self.assertEqual(state["source"], "segments")
            self.assertIn("no durable segment progress", reason or "")

    def test_record_process_watchdog_allows_recent_segment_growth(self) -> None:
        state = {
            "source": "segments",
            "has_durable_segments": True,
            "has_default_segments": True,
            "default_signature": ("default_segments", 1, 1, 512),
            "signature": ("segments", 10, 20),
        }

        reason = _record_process_stall_reason(
            state=state,
            started_monotonic=0.0,
            last_progress_monotonic=100.0,
            now_monotonic=150.0,
            timeout_s=120.0,
        )

        self.assertIsNone(reason)

    def test_record_process_watchdog_fails_startup_without_segments(self) -> None:
        state = {"source": "log", "has_durable_segments": False, "signature": ("log", 10, 20)}

        reason = _record_process_stall_reason(
            state=state,
            started_monotonic=0.0,
            last_progress_monotonic=100.0,
            now_monotonic=11.0,
            startup_timeout_s=10.0,
            timeout_s=180.0,
        )

        self.assertIn("produced no durable EEG segments", reason or "")

    def test_record_process_progress_state_detects_stream_started_without_eeg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "session"
            session_dir.mkdir()
            log_file = session_dir / "record_worker.log"
            log_file.write_text("Found Muse device\nConnected to Muse Device\nStream started\n", encoding="utf-8")

            state = _record_process_progress_state(session_dir, log_file)

        self.assertEqual(state["source"], "log")
        self.assertTrue(state["has_found_muse_device"])
        self.assertTrue(state["has_connected_muse_device"])
        self.assertTrue(state["has_stream_started"])
        self.assertFalse(state["has_default_segments"])

    def test_record_process_watchdog_ignores_non_eeg_segment_growth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "session"
            index = session_dir / "segments" / "segment_index.jsonl"
            log_file = session_dir / "record_worker.log"
            index.parent.mkdir(parents=True)
            index.write_text(
                json.dumps({"stream_kind": "auxiliary", "segment_index": 1, "sample_count": 52}) + "\n",
                encoding="utf-8",
            )

            state = _record_process_progress_state(session_dir, log_file)
            reason = _record_process_stall_reason(
                state=state,
                started_monotonic=0.0,
                last_progress_monotonic=0.0,
                now_monotonic=11.0,
                startup_timeout_s=10.0,
                timeout_s=180.0,
            )

        self.assertEqual(state["source"], "segments")
        self.assertTrue(state["has_durable_segments"])
        self.assertFalse(state["has_default_segments"])
        self.assertIsNone(state["default_signature"])
        self.assertIn("produced no durable EEG segments", reason or "")

    def test_record_process_timing_defaults_are_fast_for_startup_recovery(self) -> None:
        self.assertEqual(RECORD_PROCESS_STARTUP_TIMEOUT_S, 10.0)
        self.assertEqual(RECORD_PROCESS_WATCHDOG_INTERVAL_S, 1.0)
        self.assertEqual(RECORD_PROCESS_STALL_TIMEOUT_S, 25.0)
        self.assertEqual(RECORD_PROCESS_TERMINATE_GRACE_S, 3.0)
        self.assertEqual(RECORD_PROCESS_STOP_GRACE_S, 5.0)
        self.assertEqual(RECORD_PROCESS_ASSEMBLY_TIMEOUT_S, 300.0)

    def test_stop_escalator_does_not_kill_process_during_assembly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_id = "assembling-session"
            session_dir = store.base_dir / session_id
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="synthetic",
                board_id=board_id_for("synthetic"),
                preset=None,
                output_dir=session_dir,
                requested_duration_s=60,
                started_at="2026-05-29T18:00:00+00:00",
                status="recording",
            )
            store.update_session(session_id, status="assembling")
            process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            try:
                with mock.patch("muse_sleep_lab.server.RECORD_PROCESS_STOP_GRACE_S", 0.01):
                    runtime._record_process_stop_escalator(session_id, process)
                still_running = process.poll() is None
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

        self.assertTrue(still_running)

    def test_record_process_watchdog_fails_assembly_wedge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_id = "assembly-wedge"
            session_dir = store.base_dir / session_id
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="synthetic",
                board_id=board_id_for("synthetic"),
                preset=None,
                output_dir=session_dir,
                requested_duration_s=60,
                started_at="2026-05-29T18:00:00+00:00",
                status="recording",
            )
            store.update_session(session_id, status="assembling")
            old_heartbeat_at = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "metadata.json").write_text(
                json.dumps({"assembly": {"stage": "final_csv_segment_read", "last_heartbeat_at": old_heartbeat_at}}),
                encoding="utf-8",
            )
            process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            config = RecorderConfig(session_id=session_id, label="sleep", board="synthetic", output_dir=store.base_dir)
            try:
                with (
                    mock.patch("muse_sleep_lab.server.RECORD_PROCESS_WATCHDOG_INTERVAL_S", 0.01),
                    mock.patch("muse_sleep_lab.server.RECORD_PROCESS_ASSEMBLY_TIMEOUT_S", 0.02),
                    mock.patch("muse_sleep_lab.server.RECORD_PROCESS_TERMINATE_GRACE_S", 0.01),
                    mock.patch("muse_sleep_lab.server.finalize_partial_recording_from_segments") as partial_finalize,
                ):
                    runtime._record_process_watchdog(config, process, session_dir / "record_worker.log")
                session = store.get_session(session_id)
                metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
                job = next(item for item in session["jobs"] if item["id"] == f"{session_id}:record")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

        self.assertEqual(session["status"], "failed")
        self.assertIn("assembly heartbeat stalled", session["error"])
        self.assertEqual(job["status"], "failed")
        partial_finalize.assert_not_called()
        self.assertTrue(job["result"]["repair_needed"])
        self.assertEqual(job["result"]["timing"]["startup_phase"], "assembling")
        self.assertEqual(job["result"]["timing"]["assembly_heartbeat_stage"], "final_csv_segment_read")
        self.assertGreaterEqual(job["result"]["timing"]["assembly_heartbeat_stale_s"], 30.0)
        self.assertTrue(any(item.get("stage") == "record_process_assembly_watchdog" for item in metadata["errors"]))

    def test_record_process_watchdog_allows_fresh_assembly_heartbeat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_id = "assembly-fresh-heartbeat"
            session_dir = store.base_dir / session_id
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="synthetic",
                board_id=board_id_for("synthetic"),
                preset=None,
                output_dir=session_dir,
                requested_duration_s=60,
                started_at="2026-05-29T18:00:00+00:00",
                status="recording",
            )
            store.update_session(session_id, status="assembling")
            process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.06)"])
            config = RecorderConfig(session_id=session_id, label="sleep", board="synthetic", output_dir=store.base_dir)
            try:
                with (
                    mock.patch("muse_sleep_lab.server.RECORD_PROCESS_WATCHDOG_INTERVAL_S", 0.01),
                    mock.patch("muse_sleep_lab.server.RECORD_PROCESS_ASSEMBLY_TIMEOUT_S", 0.02),
                    mock.patch("muse_sleep_lab.server._assembly_heartbeat_state", return_value={"stage": "final_csv_segment_written", "stale_elapsed_s": 0.0}),
                ):
                    runtime._record_process_watchdog(config, process, session_dir / "record_worker.log")
                session = store.get_session(session_id)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

        self.assertEqual(process.returncode, 0)
        self.assertEqual(session["status"], "assembling")
        self.assertEqual(session.get("error"), None)

    def test_record_process_monitor_marks_assembly_exit_repair_needed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_id = "assembly-child-exit"
            session_dir = store.base_dir / session_id
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="synthetic",
                board_id=board_id_for("synthetic"),
                preset=None,
                output_dir=session_dir,
                requested_duration_s=60,
                started_at="2026-05-29T18:00:00+00:00",
                status="recording",
            )
            store.update_session(session_id, status="assembling")
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "metadata.json").write_text(json.dumps({"files": {}, "errors": []}), encoding="utf-8")
            process = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(2)"])
            config = RecorderConfig(session_id=session_id, label="sleep", board="synthetic", output_dir=store.base_dir)

            runtime._record_process_monitor(config, process, session_dir / "record_worker.log")
            session = store.get_session(session_id)
            metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
            job = next(item for item in session["jobs"] if item["id"] == f"{session_id}:record")

        self.assertEqual(session["status"], "failed")
        self.assertTrue(job["result"]["repair_needed"])
        self.assertIn("explicit post-capture repair", job["result"]["repair_reason"])
        self.assertTrue(any(item.get("stage") == "record_process_assembly_exit" for item in metadata["errors"]))

    def test_assemble_worker_failure_marks_active_assembly_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_id = "assembly-worker-failure"
            session_dir = store.base_dir / session_id
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="synthetic",
                board_id=board_id_for("synthetic"),
                preset=None,
                output_dir=session_dir,
                requested_duration_s=60,
                started_at="2026-05-29T18:00:00+00:00",
                status="recording",
            )
            store.update_session(session_id, status="assembling")
            session_dir.mkdir(parents=True, exist_ok=True)

            runtime._assemble_worker(session_id, f"{session_id}:assemble", "unit failure")
            session = store.get_session(session_id)
            metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
            job = next(item for item in session["jobs"] if item["id"] == f"{session_id}:assemble")

        self.assertEqual(session["status"], "failed")
        self.assertIn("still assembling", session["error"])
        self.assertEqual(job["status"], "failed")
        self.assertTrue(any(item.get("stage") == "post_capture_assembly" for item in metadata["errors"]))

    def test_artifact_recovery_rejects_active_session_without_mutating_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            runtime = LabRuntime(store, LiveHub())
            _write_segment_index_only_session(store, "active-repair", status="recording")

            with self.assertRaisesRegex(ValueError, "stop recording before rebuilding artifacts"):
                runtime.assemble_session("active-repair", {"reason": "must not run"})

            session = store.get_session("active-repair")

        self.assertEqual(session["status"], "recording")
        self.assertFalse(any(job["id"] == "active-repair:assemble" for job in session["jobs"]))

    def test_artifact_recovery_waits_for_watchdog_partial_finalization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_id = "watchdog-finalization"
            _write_segment_index_only_session(store, session_id, status="recording")
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime)
            server_thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            server_thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            finalization_started = Event()
            release_finalization = Event()

            def blocked_finalize(*args: object, **kwargs: object) -> dict[str, object]:
                del args, kwargs
                finalization_started.set()
                if not release_finalization.wait(timeout=5):
                    raise TimeoutError("test did not release watchdog finalization")
                return {
                    "files": {},
                    "data_summary": {},
                    "capture_summary": {},
                    "repair_needed": True,
                    "repair_reason": "test kept durable segments for manual recovery",
                }

            process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            failure_thread = Thread(
                target=runtime._fail_stalled_record_process,
                args=(
                    RecorderConfig(
                        session_id=session_id,
                        label="sleep",
                        board="synthetic",
                        output_dir=store.base_dir,
                    ),
                    process,
                    "synthetic watchdog failure",
                ),
                daemon=True,
            )
            try:
                with mock.patch(
                    "muse_sleep_lab.server.finalize_partial_recording_from_segments",
                    side_effect=blocked_finalize,
                ):
                    failure_thread.start()
                    self.assertTrue(finalization_started.wait(timeout=5))
                    during = _json_request(f"{base_url}/api/sessions/{session_id}")
                    with self.assertRaisesRegex(ValueError, "finalization is already running"):
                        runtime.assemble_session(session_id, {})
                    session_during = store.get_session(session_id)
                    release_finalization.set()
                    failure_thread.join(timeout=5)
                after = _json_request(f"{base_url}/api/sessions/{session_id}")
            finally:
                release_finalization.set()
                failure_thread.join(timeout=5)
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                server_thread.join(timeout=2)

        self.assertEqual(session_during["status"], "failed")
        self.assertFalse(during["session"]["repairAvailable"])
        self.assertFalse(any(job["id"] == f"{session_id}:assemble" for job in session_during["jobs"]))
        self.assertFalse(failure_thread.is_alive())
        self.assertTrue(after["session"]["repairAvailable"])

    def test_artifact_recovery_rejects_session_without_default_segments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            runtime = LabRuntime(store, LiveHub())
            _write_segment_index_only_session(store, "segmentless-repair", include_default=False)

            with self.assertRaisesRegex(ValueError, "no complete durable EEG segments"):
                runtime.assemble_session("segmentless-repair", {})

            session = store.get_session("segmentless-repair")

        self.assertEqual(session["status"], "failed")
        self.assertFalse(any(job["id"] == "segmentless-repair:assemble" for job in session["jobs"]))

    def test_artifact_recovery_rejects_empty_malformed_and_single_sample_segments(self) -> None:
        cases = {
            "empty": b"",
            "malformed": b"not a BrainFlow CSV\n",
            "single-sample": b"1\t2\t3\n",
        }
        for name, content in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                store = LabStore(Path(tmp))
                runtime = LabRuntime(store, LiveHub())
                session_id = f"invalid-segment-{name}"
                session_dir = _write_segment_index_only_session(store, session_id)
                segment = session_dir / "segments" / "default" / "brainflow_default_segment_000001.csv"
                segment.write_bytes(content)

                with self.assertRaisesRegex(ValueError, "no complete durable EEG segments"):
                    runtime.assemble_session(session_id, {})

                session = store.get_session(session_id)

            self.assertEqual(session["status"], "failed")
            self.assertFalse(any(job["id"] == f"{session_id}:assemble" for job in session["jobs"]))

    def test_assemble_worker_fails_when_segments_do_not_produce_usable_eeg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            runtime = LabRuntime(store, LiveHub())
            session_id = "unusable-assembly-output"
            session_dir = _write_segment_index_only_session(store, session_id)
            segment = session_dir / "segments" / "default" / "brainflow_default_segment_000001.csv"
            segment.write_text("1\t2\t3\n", encoding="ascii")

            runtime._assemble_worker(session_id, f"{session_id}:assemble", "verify invariant")
            session = store.get_session(session_id)
            job = next(item for item in session["jobs"] if item["id"] == f"{session_id}:assemble")

        self.assertEqual(job["status"], "failed")
        self.assertIn("did not produce a usable EEG CSV", job["error"])
        self.assertEqual(session["status"], "failed")

    def test_artifact_recovery_rejects_default_segment_outside_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp) / "recordings")
            runtime = LabRuntime(store, LiveHub())
            session_dir = _write_segment_index_only_session(
                store,
                "escaped-repair",
                include_default=False,
            )
            outside = store.base_dir / "outside.csv"
            outside.write_text("not session data\n", encoding="utf-8")
            index = session_dir / "segments" / "segment_index.jsonl"
            with index.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "stream_kind": "default",
                            "segment_index": 2,
                            "relative_path": "../outside.csv",
                            "complete": True,
                        }
                    )
                    + "\n"
                )

            with self.assertRaisesRegex(ValueError, "no complete durable EEG segments"):
                runtime.assemble_session("escaped-repair", {})

            session = store.get_session("escaped-repair")

        self.assertEqual(session["status"], "failed")
        self.assertFalse(any(job["id"] == "escaped-repair:assemble" for job in session["jobs"]))

    def test_artifact_recovery_rejects_duplicate_running_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            runtime = LabRuntime(store, LiveHub())
            _write_segment_index_only_session(store, "duplicate-repair")
            store.upsert_job(
                job_id="duplicate-repair:assemble",
                session_id="duplicate-repair",
                kind="recording",
                lane="acquisition",
                title="Post-capture artifact assembly",
                status="running",
                progress=0.25,
                message="Already rebuilding",
            )

            with self.assertRaisesRegex(ValueError, "already running"):
                runtime.assemble_session("duplicate-repair", {})

            jobs = [job for job in store.list_jobs() if job["id"] == "duplicate-repair:assemble"]

        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["message"], "Already rebuilding")

    def test_backend_api_assemble_repairs_segment_index_only_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_dir = _write_segment_index_only_session(store, "api-segment-only")
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"

            try:
                before = _json_request(f"{base_url}/api/sessions/api-segment-only")
                queued = _json_request(f"{base_url}/api/sessions/api-segment-only/assemble", {"reason": "api repair"})
                job = _wait_for_job_status(store, str(queued["job_id"]), {"done"})
                session = store.get_session("api-segment-only")
                after = _json_request(f"{base_url}/api/sessions/api-segment-only")
                metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
                eeg_csv_exists = (session_dir / "brainflow_eeg.csv.gz").exists()
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        self.assertTrue(before["session"]["repairAvailable"])
        self.assertEqual(queued["status"], "running")
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["result"]["files"]["brainflow_eeg_csv"], "brainflow_eeg.csv.gz")
        self.assertEqual(session["status"], "failed")
        self.assertFalse(after["session"]["repairAvailable"])
        self.assertEqual(metadata["files"]["brainflow_eeg_csv"], "brainflow_eeg.csv.gz")
        self.assertTrue(eeg_csv_exists)

    def test_repair_availability_requires_structurally_valid_final_eeg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_id = "invalid-final-eeg"
            session_dir = _write_segment_index_only_session(store, session_id, status="finished")
            segment = session_dir / "segments" / "default" / "brainflow_default_segment_000001.csv"
            final_eeg = session_dir / "brainflow_eeg.csv.gz"
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"

            try:
                final_eeg.write_bytes(b"")
                empty = _json_request(f"{base_url}/api/sessions/{session_id}")
                final_eeg.write_bytes(gzip.compress(b"not a BrainFlow CSV\n"))
                malformed = _json_request(f"{base_url}/api/sessions/{session_id}")
                final_eeg.write_bytes(gzip.compress(b"1\t2\t3\n"))
                single_sample = _json_request(f"{base_url}/api/sessions/{session_id}")
                final_eeg.write_bytes(gzip.compress(segment.read_bytes()))
                valid = _json_request(f"{base_url}/api/sessions/{session_id}")
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        self.assertTrue(empty["session"]["repairAvailable"])
        self.assertTrue(malformed["session"]["repairAvailable"])
        self.assertTrue(single_sample["session"]["repairAvailable"])
        self.assertFalse(valid["session"]["repairAvailable"])

    def test_startup_repair_assembles_interrupted_segment_index_only_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            session_dir = _write_segment_index_only_session(store, "startup-segment-only", status="recording")

            stale = store.fail_stale_recordings("restart")
            repaired = repair_stale_segment_artifacts(store, stale)
            second = repair_stale_segment_artifacts(store, stale)
            session = store.get_session("startup-segment-only")
            job = next(job for job in session["jobs"] if job["id"] == "startup-segment-only:assemble-startup")
            metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
            edf_exists = (session_dir / "eeg.edf").exists()

        self.assertEqual(stale, ["startup-segment-only"])
        self.assertEqual(repaired[0]["status"], "done")
        self.assertEqual(second, [])
        self.assertEqual(session["status"], "failed")
        self.assertEqual(job["status"], "done")
        self.assertEqual(metadata["files"]["brainflow_eeg_csv"], "brainflow_eeg.csv.gz")
        self.assertTrue(edf_exists)

    def test_startup_repair_salvages_strict_orphan_segments_when_index_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            session_dir = _write_segment_index_only_session(store, "startup-orphan-only", status="recording")
            (session_dir / "segments" / "segment_index.jsonl").unlink()

            stale = store.fail_stale_recordings("restart")
            repaired = repair_stale_segment_artifacts(store, stale)
            session = store.get_session("startup-orphan-only")
            metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))

        self.assertEqual(stale, ["startup-orphan-only"])
        self.assertEqual(repaired[0]["status"], "done")
        self.assertEqual(session["status"], "failed")
        self.assertEqual(metadata["files"]["brainflow_eeg_csv"], "brainflow_eeg.csv.gz")
        self.assertEqual(metadata["segment_integrity"]["status"], "failed")
        self.assertEqual(metadata["segment_integrity"]["orphan_segment_count"], 3)

    def test_startup_repair_refuses_index_without_complete_default_eeg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            auxiliary_only_dir = _write_segment_index_only_session(
                store,
                "startup-aux-only",
                status="recording",
                include_default=False,
            )
            incomplete_default_dir = _write_segment_index_only_session(
                store,
                "startup-incomplete-default",
                status="recording",
                default_complete=False,
            )

            stale = store.fail_stale_recordings("restart")
            repaired = repair_stale_segment_artifacts(store, stale)
            aux_session = store.get_session("startup-aux-only")
            incomplete_session = store.get_session("startup-incomplete-default")
            aux_eeg_exists = (auxiliary_only_dir / "brainflow_eeg.csv.gz").exists()
            incomplete_eeg_exists = (incomplete_default_dir / "brainflow_eeg.csv.gz").exists()

        self.assertEqual(set(stale), {"startup-aux-only", "startup-incomplete-default"})
        self.assertEqual(repaired, [])
        self.assertEqual(aux_session["status"], "failed")
        self.assertEqual(incomplete_session["status"], "failed")
        self.assertFalse(aux_eeg_exists)
        self.assertFalse(incomplete_eeg_exists)

    def test_stalled_record_process_assembles_partial_artifacts_from_segments(self) -> None:
        class FakeSegmentBoard:
            def __init__(self) -> None:
                self.cursor_s = 0.0

            def get_board_data(self, preset) -> np.ndarray:
                if preset == BrainFlowPresets.DEFAULT_PRESET:
                    sfreq = 256
                    samples = 512
                    t = self.cursor_s + np.arange(samples) / sfreq
                    self.cursor_s += samples / sfreq
                    data = np.zeros((10, samples))
                    data[1, :] = 20 * np.sin(2 * np.pi * 10 * t)
                    data[2, :] = 18 * np.sin(2 * np.pi * 8 * t)
                    data[3, :] = 15 * np.sin(2 * np.pi * 6 * t)
                    data[4, :] = 12 * np.sin(2 * np.pi * 12 * t)
                    data[9, :] = t
                    return data
                if preset == BrainFlowPresets.AUXILIARY_PRESET:
                    data = np.zeros((9, 104))
                    data[7, :] = np.arange(104) / 52
                    return data
                data = np.zeros((6, 128))
                data[4, :] = np.arange(128) / 64
                return data

        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_id = "hung-child"
            session_dir = store.base_dir / session_id
            started_at = "2026-05-29T18:00:00+00:00"
            board_id = board_id_for("synthetic")
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="synthetic",
                board_id=board_id,
                preset=None,
                output_dir=session_dir,
                requested_duration_s=600,
                started_at=started_at,
                status="recording",
            )
            metadata = {
                "schema_version": 1,
                "session_id": session_id,
                "started_at_iso": started_at,
                "requested_duration_s": 600,
                "actual_duration_s": 180,
                "board": "synthetic",
                "board_id": board_id,
                "channel_map": {
                    "default": {"sampling_rate_hz": 256, "timestamp_channel": [9]},
                    "auxiliary": {"sampling_rate_hz": 52, "timestamp_channel": [7]},
                    "ancillary": {"sampling_rate_hz": 64, "timestamp_channel": [4]},
                },
                "files": {},
                "errors": [],
            }
            (session_dir / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
            tmp_final = session_dir / ".brainflow_ancillary.csv.gz.tmp"
            tmp_final.write_text("leftover partial finalization temp", encoding="utf-8")
            drained = _drain_and_write_segments(
                board=FakeSegmentBoard(),
                board_id=board_id,
                session_dir=session_dir,
                session_id=session_id,
                duration_s=600,
                elapsed=10,
                store=store,
                metadata=metadata,
                default_index=0,
                auxiliary_index=0,
                ancillary_index=0,
            )
            process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            try:
                config = RecorderConfig(
                    session_id=session_id,
                    label="sleep",
                    board="synthetic",
                    minutes=10,
                    output_dir=store.base_dir,
                )
                runtime._fail_stalled_record_process(config, process, "test watchdog stall")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
            session = store.get_session(session_id)
            metadata_after = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
            job = session["jobs"][0]
            eeg_csv_exists = (session_dir / "brainflow_eeg.csv.gz").exists()
            edf_exists = (session_dir / "eeg.edf").exists()
            tmp_final_exists = tmp_final.exists()

        self.assertGreater(drained["default_sample_count"], 0)
        self.assertEqual(session["status"], "failed")
        self.assertEqual(process.poll(), -15)
        self.assertEqual(metadata_after["files"]["brainflow_eeg_csv"], "brainflow_eeg.csv.gz")
        self.assertEqual(metadata_after["files"]["signal_quality_json"], "signal_quality.json")
        self.assertEqual(metadata_after["files"]["eeg_edf"], "eeg.edf")
        self.assertEqual(metadata_after["data_summary"]["default"]["sample_count"], 512)
        self.assertTrue(eeg_csv_exists)
        self.assertTrue(edf_exists)
        self.assertFalse(tmp_final_exists)
        self.assertIn("partial artifacts", job["message"])

    def test_stalled_record_process_restarts_fresh_child_when_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_id = "stalled-part"
            session_dir = store.base_dir / session_id
            started_at = datetime.now(timezone.utc).isoformat()
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=session_dir,
                requested_duration_s=7200,
                started_at=started_at,
                status="recording",
            )
            (session_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "session_id": session_id,
                        "started_at_iso": started_at,
                        "requested_duration_s": 7200,
                        "board": "muse-s",
                        "board_id": board_id_for("muse-s"),
                        "preset": "p61",
                        "files": {},
                        "errors": [],
                    }
                ),
                encoding="utf-8",
            )
            started_configs: list[RecorderConfig] = []
            subscriber = hub.subscribe()

            def capture_restart(config: RecorderConfig, *, root_session_id: str | None = None) -> None:
                started_configs.append(config)

            process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            try:
                with mock.patch.object(runtime, "_start_record_process", side_effect=capture_restart):
                    runtime._fail_stalled_record_process(
                        RecorderConfig(
                            session_id=session_id,
                            label="sleep",
                            board="muse-s",
                            minutes=120,
                            output_dir=store.base_dir,
                            serial_number="MuseS-1234",
                            mac_address="00:11:22:33:44:55",
                            preset="p61",
                            timeout_s=21.0,
                            low_latency="true",
                            include_other_eeg=True,
                            checkpoint_interval_s=7.0,
                            checkpoint_window_s=13.0,
                        ),
                        process,
                        "test watchdog stall",
                        restart_allowed=True,
                    )
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
            session = store.get_session(session_id)
            job = session["jobs"][0]
            capture_chain_exists = (session_dir / "capture_chain.jsonl").exists()
            chain = (session_dir / "capture_chain.jsonl").read_text(encoding="utf-8").splitlines()
            chain_event = json.loads(chain[-1])
            events = []
            while not subscriber.empty():
                events.append(subscriber.get_nowait())
            hub.unsubscribe(subscriber)
            failed_event = next(
                event
                for event in events
                if event.get("type") == "recording_status" and event.get("session_id") == session_id and event.get("status") == "failed"
            )

        self.assertEqual(session["status"], "failed")
        self.assertEqual(len(started_configs), 1)
        self.assertNotEqual(started_configs[0].session_id, session_id)
        self.assertEqual(started_configs[0].board, "muse-s")
        self.assertEqual(started_configs[0].serial_number, "MuseS-1234")
        self.assertEqual(started_configs[0].mac_address, "00:11:22:33:44:55")
        self.assertEqual(started_configs[0].preset, "p61")
        self.assertEqual(started_configs[0].timeout_s, 21.0)
        self.assertEqual(started_configs[0].low_latency, "true")
        self.assertTrue(started_configs[0].include_other_eeg)
        self.assertEqual(started_configs[0].checkpoint_interval_s, 7.0)
        self.assertEqual(started_configs[0].checkpoint_window_s, 13.0)
        self.assertIn("restarted_as", job["result"])
        self.assertEqual(job["result"]["restarted_as"], started_configs[0].session_id)
        self.assertIn("timing", job["result"])
        self.assertIn("session_started_to_failure_s", job["result"]["timing"])
        self.assertEqual(chain_event["timing"], job["result"]["timing"])
        self.assertEqual(failed_event["restarted_as"], started_configs[0].session_id)
        self.assertEqual(failed_event["restartedAs"], started_configs[0].session_id)
        self.assertEqual(failed_event["timing"], job["result"]["timing"])
        self.assertTrue(capture_chain_exists)

    def test_stalled_record_process_handles_same_child_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_id = "race-handled-part"
            session_dir = store.base_dir / session_id
            started_at = datetime.now(timezone.utc).isoformat()
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=session_dir,
                requested_duration_s=7200,
                started_at=started_at,
                status="recording",
            )
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "session_id": session_id,
                        "started_at_iso": started_at,
                        "requested_duration_s": 7200,
                        "board": "muse-s",
                        "board_id": board_id_for("muse-s"),
                        "preset": "p61",
                        "files": {},
                        "errors": [],
                    }
                ),
                encoding="utf-8",
            )
            process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            started_configs: list[RecorderConfig] = []

            def capture_restart(config: RecorderConfig, *, root_session_id: str | None = None) -> None:
                del root_session_id
                started_configs.append(config)

            try:
                with mock.patch.object(runtime, "_start_record_process", side_effect=capture_restart):
                    config = RecorderConfig(
                        session_id=session_id,
                        label="sleep",
                        board="muse-s",
                        minutes=120,
                        output_dir=store.base_dir,
                        preset="p61",
                    )
                    runtime._fail_stalled_record_process(config, process, "watchdog stall", restart_allowed=True)
                    runtime._fail_stalled_record_process(config, process, "monitor race", restart_allowed=True)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
            session = store.get_session(session_id)
            job = next(job for job in session["jobs"] if job["id"] == f"{session_id}:record")
            chain = (session_dir / "capture_chain.jsonl").read_text(encoding="utf-8").splitlines()
            metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))

        self.assertEqual(len(started_configs), 1)
        self.assertEqual(len(chain), 1)
        self.assertEqual(job["error"], "watchdog stall")
        self.assertEqual([item["stage"] for item in metadata["errors"]].count("record_process_watchdog"), 1)

    def test_stalled_record_process_handles_concurrent_monitor_watchdog_race_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_id = "concurrent-race-part"
            session_dir = store.base_dir / session_id
            started_at = datetime.now(timezone.utc).isoformat()
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=session_dir,
                requested_duration_s=7200,
                started_at=started_at,
                status="recording",
            )
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "session_id": session_id,
                        "started_at_iso": started_at,
                        "requested_duration_s": 7200,
                        "board": "muse-s",
                        "board_id": board_id_for("muse-s"),
                        "preset": "p61",
                        "files": {},
                        "errors": [],
                    }
                ),
                encoding="utf-8",
            )
            process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            config = RecorderConfig(
                session_id=session_id,
                label="sleep",
                board="muse-s",
                minutes=120,
                output_dir=store.base_dir,
                preset="p61",
            )
            started_configs: list[RecorderConfig] = []
            errors: list[BaseException] = []
            barrier = Barrier(3)

            def capture_restart(config: RecorderConfig, *, root_session_id: str | None = None) -> None:
                del root_session_id
                started_configs.append(config)

            def handle_failure(reason: str, metadata_stage: str) -> None:
                try:
                    barrier.wait(timeout=5)
                    runtime._fail_stalled_record_process(
                        config,
                        process,
                        reason,
                        restart_allowed=True,
                        metadata_stage=metadata_stage,
                    )
                except BaseException as exc:
                    errors.append(exc)

            try:
                with mock.patch.object(runtime, "_start_record_process", side_effect=capture_restart):
                    watchdog_thread = Thread(
                        target=handle_failure,
                        args=("watchdog stall", "record_process_watchdog"),
                    )
                    monitor_thread = Thread(
                        target=handle_failure,
                        args=("monitor recovery race", "parent_recovery_child_exit"),
                    )
                    watchdog_thread.start()
                    monitor_thread.start()
                    barrier.wait(timeout=5)
                    watchdog_thread.join(timeout=10)
                    monitor_thread.join(timeout=10)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
            session = store.get_session(session_id)
            job = next(job for job in session["jobs"] if job["id"] == f"{session_id}:record")
            chain = (session_dir / "capture_chain.jsonl").read_text(encoding="utf-8").splitlines()
            chain_event = json.loads(chain[-1])
            metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
            metadata_stages = [
                item["stage"]
                for item in metadata["errors"]
                if item.get("stage") in {"record_process_watchdog", "parent_recovery_child_exit"}
            ]

        self.assertEqual(errors, [])
        self.assertEqual(len(started_configs), 1)
        self.assertEqual(len(chain), 1)
        self.assertIn(job["error"], {"watchdog stall", "monitor recovery race"})
        self.assertEqual(chain_event["reason"], job["error"])
        self.assertEqual(len(metadata_stages), 1)

    def test_record_process_monitor_loses_watchdog_race_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_id = "monitor-watchdog-race-part"
            session_dir = store.base_dir / session_id
            started_at = datetime.now(timezone.utc).isoformat()
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=session_dir,
                requested_duration_s=7200,
                started_at=started_at,
                status="recording",
            )
            session_dir.mkdir(parents=True, exist_ok=True)
            parent_recovery_error = "Synthetic child marked parent recovery before watchdog race."
            (session_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "session_id": session_id,
                        "started_at_iso": started_at,
                        "requested_duration_s": 7200,
                        "board": "muse-s",
                        "board_id": board_id_for("muse-s"),
                        "preset": "p61",
                        "files": {},
                        "errors": [
                            {
                                "at": started_at,
                                "stage": PARENT_RECOVERY_STAGE,
                                "error": parent_recovery_error,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            config = RecorderConfig(
                session_id=session_id,
                label="sleep",
                board="muse-s",
                minutes=120,
                output_dir=store.base_dir,
                preset="p61",
            )
            started_configs: list[RecorderConfig] = []

            def capture_restart(config: RecorderConfig, *, root_session_id: str | None = None) -> None:
                del root_session_id
                started_configs.append(config)

            monitor_thread = Thread(
                target=runtime._record_process_monitor,
                args=(config, process, session_dir / "record_worker.log"),
            )
            try:
                with mock.patch.object(runtime, "_start_record_process", side_effect=capture_restart):
                    monitor_thread.start()
                    runtime._fail_stalled_record_process(
                        config,
                        process,
                        "watchdog stall",
                        restart_allowed=True,
                        metadata_stage="record_process_watchdog",
                    )
                    monitor_thread.join(timeout=10)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
                monitor_thread.join(timeout=5)
            session = store.get_session(session_id)
            job = next(job for job in session["jobs"] if job["id"] == f"{session_id}:record")
            chain = (session_dir / "capture_chain.jsonl").read_text(encoding="utf-8").splitlines()
            metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
            handling_stages = [
                item["stage"]
                for item in metadata["errors"]
                if item.get("stage") in {"record_process_watchdog", "parent_recovery_child_exit"}
            ]

        self.assertFalse(monitor_thread.is_alive())
        self.assertEqual(len(started_configs), 1)
        self.assertEqual(len(chain), 1)
        self.assertEqual(job["error"], "watchdog stall")
        self.assertEqual(handling_stages, ["record_process_watchdog"])

    def test_real_muse_uses_parent_process_recovery_after_stream_stall(self) -> None:
        self.assertTrue(
            _uses_parent_process_recovery(
                RecorderConfig(session_id="real-muse", output_dir=Path("recordings"), board="muse-s", synthetic=False)
            )
        )
        self.assertFalse(
            _uses_parent_process_recovery(
                RecorderConfig(session_id="synthetic-headband", output_dir=Path("recordings"), board="synthetic-headband", synthetic=False)
            )
        )

    def test_record_process_monitor_restarts_when_child_requests_parent_recovery(self) -> None:
        for returncode in (PARENT_RECOVERY_EXIT_CODE, 1):
            with self.subTest(returncode=returncode), tempfile.TemporaryDirectory() as tmp:
                store = LabStore(Path(tmp))
                hub = LiveHub()
                runtime = LabRuntime(store, hub)
                session_id = f"parent-recovery-part-{returncode}"
                session_dir = store.base_dir / session_id
                started_at = datetime.now(timezone.utc).isoformat()
                store.create_session(
                    session_id=session_id,
                    label="sleep",
                    board="muse-s",
                    board_id=board_id_for("muse-s"),
                    preset="p61",
                    output_dir=session_dir,
                    requested_duration_s=7200,
                    started_at=started_at,
                    status="recording",
                )
                session_dir.mkdir(parents=True, exist_ok=True)
                (session_dir / "metadata.json").write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "session_id": session_id,
                            "started_at_iso": started_at,
                            "requested_duration_s": 7200,
                            "board": "muse-s",
                            "board_id": board_id_for("muse-s"),
                            "preset": "p61",
                            "files": {},
                            "errors": [{"stage": PARENT_RECOVERY_STAGE, "error": "EEG stream stalled"}],
                        }
                    ),
                    encoding="utf-8",
                )
                process = subprocess.Popen(
                    [sys.executable, "-c", f"import sys; sys.exit({returncode})"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                with mock.patch.object(runtime, "_fail_stalled_record_process") as fail_stalled:
                    runtime._record_process_monitor(
                        RecorderConfig(
                            session_id=session_id,
                            label="sleep",
                            board="muse-s",
                            minutes=120,
                            output_dir=store.base_dir,
                            preset="p61",
                        ),
                        process,
                        session_dir / "record_worker.log",
                    )

                self.assertTrue(
                    _is_parent_recovery_requested(
                        returncode,
                        json.loads((session_dir / "metadata.json").read_text()),
                    )
                )
                fail_stalled.assert_called_once()
                self.assertTrue(fail_stalled.call_args.kwargs["restart_allowed"])
                self.assertEqual(fail_stalled.call_args.kwargs["metadata_stage"], "parent_recovery_child_exit")
                self.assertEqual(fail_stalled.call_args.kwargs["child_returncode"], returncode)

    def test_zero_exit_ignores_parent_recovery_metadata(self) -> None:
        self.assertFalse(
            _is_parent_recovery_requested(
                0,
                {"errors": [{"stage": PARENT_RECOVERY_STAGE, "error": "stale metadata"}]},
            )
        )
        self.assertTrue(_is_parent_recovery_requested(PARENT_RECOVERY_EXIT_CODE, {}))
        self.assertFalse(
            _is_parent_recovery_requested(
                1,
                {"errors": [{"stage": "stream_stall", "error": "missing parent recovery marker"}]},
            )
        )

    def test_record_process_monitor_does_not_restart_without_parent_recovery_stage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_id = "plain-child-failure"
            session_dir = store.base_dir / session_id
            started_at = datetime.now(timezone.utc).isoformat()
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=session_dir,
                requested_duration_s=7200,
                started_at=started_at,
                status="recording",
            )
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "session_id": session_id,
                        "started_at_iso": started_at,
                        "requested_duration_s": 7200,
                        "board": "muse-s",
                        "board_id": board_id_for("muse-s"),
                        "preset": "p61",
                        "files": {},
                        "errors": [{"stage": "stream_stall", "error": "EEG stream stalled"}],
                    }
                ),
                encoding="utf-8",
            )
            process = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.exit(1)"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            with mock.patch.object(runtime, "_fail_stalled_record_process") as fail_stalled:
                runtime._record_process_monitor(
                    RecorderConfig(
                        session_id=session_id,
                        label="sleep",
                        board="muse-s",
                        minutes=120,
                        output_dir=store.base_dir,
                        preset="p61",
                    ),
                    process,
                    session_dir / "record_worker.log",
                )

            session = store.get_session(session_id)
            job = next(job for job in session["jobs"] if job["id"] == f"{session_id}:record")
            fail_stalled.assert_not_called()
            self.assertEqual(session["status"], "failed")
            self.assertEqual(job["status"], "failed")
            self.assertEqual(job["error"], "Recorder subprocess exited with code 1")

    def test_record_process_monitor_finalizes_and_restarts_parent_recovery_child_exit(self) -> None:
        class FakeSegmentBoard:
            def get_board_data(self, preset) -> np.ndarray:
                if preset == BrainFlowPresets.DEFAULT_PRESET:
                    samples = 512
                    t = np.arange(samples) / 256
                    data = np.zeros((10, samples))
                    data[1, :] = 20 * np.sin(2 * np.pi * 10 * t)
                    data[2, :] = 18 * np.sin(2 * np.pi * 8 * t)
                    data[3, :] = 15 * np.sin(2 * np.pi * 6 * t)
                    data[4, :] = 12 * np.sin(2 * np.pi * 12 * t)
                    data[9, :] = t
                    return data
                if preset == BrainFlowPresets.AUXILIARY_PRESET:
                    data = np.zeros((9, 104))
                    data[7, :] = np.arange(104) / 52
                    return data
                data = np.zeros((6, 128))
                data[4, :] = np.arange(128) / 64
                return data

        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_id = "parent-recovery-e2e-part"
            session_dir = store.base_dir / session_id
            started_at = datetime.now(timezone.utc).isoformat()
            board_id = board_id_for("muse-s")
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="muse-s",
                board_id=board_id,
                preset="p61",
                output_dir=session_dir,
                requested_duration_s=7200,
                started_at=started_at,
                status="recording",
            )
            metadata = {
                "schema_version": 1,
                "session_id": session_id,
                "started_at_iso": started_at,
                "requested_duration_s": 7200,
                "board": "muse-s",
                "board_id": board_id,
                "preset": "p61",
                "channel_map": {
                    "default": {"sampling_rate_hz": 256, "timestamp_channel": [9]},
                    "auxiliary": {"sampling_rate_hz": 52, "timestamp_channel": [7]},
                    "ancillary": {"sampling_rate_hz": 64, "timestamp_channel": [4]},
                },
                "files": {},
                "errors": [{"stage": PARENT_RECOVERY_STAGE, "error": "EEG stream stalled"}],
            }
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
            _drain_and_write_segments(
                board=FakeSegmentBoard(),
                board_id=board_id,
                session_dir=session_dir,
                session_id=session_id,
                duration_s=7200,
                elapsed=10,
                store=store,
                metadata=metadata,
                default_index=0,
                auxiliary_index=0,
                ancillary_index=0,
            )
            process = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.exit(1)"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )

            started_configs: list[RecorderConfig] = []

            def capture_restart(config: RecorderConfig, *, root_session_id: str | None = None) -> None:
                self.assertEqual(root_session_id, session_id)
                started_configs.append(config)

            with mock.patch.object(runtime, "_start_record_process", side_effect=capture_restart):
                runtime._record_process_monitor(
                    RecorderConfig(
                        session_id=session_id,
                        label="sleep",
                        board="muse-s",
                        minutes=120,
                        output_dir=store.base_dir,
                            serial_number="MuseS-1234",
                        preset="p61",
                    ),
                    process,
                    session_dir / "record_worker.log",
                )

            session = store.get_session(session_id)
            metadata_after = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
            job = next(job for job in session["jobs"] if job["id"] == f"{session_id}:record")
            chain = (session_dir / "capture_chain.jsonl").read_text(encoding="utf-8").splitlines()

        self.assertEqual(session["status"], "failed")
        self.assertEqual(len(started_configs), 1)
        self.assertNotEqual(started_configs[0].session_id, session_id)
        self.assertEqual(started_configs[0].serial_number, "MuseS-1234")
        self.assertEqual(metadata_after["files"]["brainflow_eeg_csv"], "brainflow_eeg.csv.gz")
        self.assertEqual(metadata_after["files"]["brainflow_imu_csv"], "brainflow_imu.csv.gz")
        self.assertEqual(metadata_after["files"]["brainflow_ancillary_csv"], "brainflow_ancillary.csv.gz")
        self.assertEqual(job["result"]["child_returncode"], 1)
        self.assertEqual(job["result"]["restarted_as"], started_configs[0].session_id)
        self.assertEqual(json.loads(chain[-1])["metadata_stage"], "parent_recovery_child_exit")
        self.assertEqual(json.loads(chain[-1])["child_returncode"], 1)
        self.assertIn("session_started_to_failure_s", job["result"]["timing"])

    def test_stalled_record_process_kills_uninterruptible_child_and_restarts_once(self) -> None:
        class UninterruptibleProcess:
            def __init__(self) -> None:
                self.returncode: int | None = None
                self.terminate_called = False
                self.kill_called = False
                self.wait_calls = 0

            def poll(self) -> int | None:
                return self.returncode

            def terminate(self) -> None:
                self.terminate_called = True

            def kill(self) -> None:
                self.kill_called = True
                self.returncode = -9

            def wait(self, timeout: float | None = None) -> int:
                self.wait_calls += 1
                if self.terminate_called and not self.kill_called:
                    raise subprocess.TimeoutExpired("fake-recorder", timeout)
                return int(self.returncode or 0)

        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_id = "unkillable-part"
            session_dir = store.base_dir / session_id
            started_at = datetime.now(timezone.utc).isoformat()
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=session_dir,
                requested_duration_s=7200,
                started_at=started_at,
                status="recording",
            )
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "session_id": session_id,
                        "started_at_iso": started_at,
                        "requested_duration_s": 7200,
                        "board": "muse-s",
                        "board_id": board_id_for("muse-s"),
                        "preset": "p61",
                        "files": {},
                        "errors": [],
                    }
                ),
                encoding="utf-8",
            )
            process = UninterruptibleProcess()
            started_configs: list[RecorderConfig] = []

            def capture_restart(config: RecorderConfig, *, root_session_id: str | None = None) -> None:
                del root_session_id
                started_configs.append(config)

            with mock.patch.object(runtime, "_start_record_process", side_effect=capture_restart):
                runtime._fail_stalled_record_process(
                    RecorderConfig(
                        session_id=session_id,
                        label="sleep",
                        board="muse-s",
                        minutes=120,
                        output_dir=store.base_dir,
                        preset="p61",
                    ),
                    process,  # type: ignore[arg-type]
                    "test watchdog stall",
                    restart_allowed=True,
                )
            session = store.get_session(session_id)
            job = next(job for job in session["jobs"] if job["id"] == f"{session_id}:record")

        self.assertTrue(process.terminate_called)
        self.assertTrue(process.kill_called)
        self.assertEqual(process.poll(), -9)
        self.assertEqual(len(started_configs), 1)
        self.assertEqual(job["result"]["restarted_as"], started_configs[0].session_id)
        self.assertIn("session_started_to_failure_s", job["result"]["timing"])

    def test_stalled_record_process_leaves_segments_untouched_when_group_survives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            runtime = LabRuntime(store, LiveHub())
            session_id = "surviving-recorder-group"
            session_dir = store.base_dir / session_id
            started_at = datetime.now(timezone.utc).isoformat()
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=session_dir,
                requested_duration_s=7200,
                started_at=started_at,
                status="recording",
            )
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "session_id": session_id,
                        "started_at_iso": started_at,
                        "requested_duration_s": 7200,
                        "board": "muse-s",
                        "board_id": board_id_for("muse-s"),
                        "preset": "p61",
                        "files": {},
                        "errors": [],
                    }
                ),
                encoding="utf-8",
            )
            process = mock.Mock()
            process.poll.return_value = None
            config = RecorderConfig(
                session_id=session_id,
                label="sleep",
                board="muse-s",
                minutes=120,
                output_dir=store.base_dir,
                preset="p61",
            )

            with (
                mock.patch("muse_sleep_lab.server._stop_recorder_process_group", return_value=False),
                mock.patch.object(runtime, "_start_record_process") as restart,
                mock.patch("muse_sleep_lab.server.finalize_partial_recording_from_segments") as finalize,
            ):
                runtime._fail_stalled_record_process(
                    config,
                    process,
                    "recorder group survived cleanup",
                    restart_allowed=True,
                    finalize_partial=True,
                )

            session = store.get_session(session_id)
            job = next(job for job in session["jobs"] if job["id"] == f"{session_id}:record")
            metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))

        restart.assert_not_called()
        finalize.assert_not_called()
        self.assertTrue(job["result"]["repair_needed"])
        self.assertIn("remained active", job["result"]["repair_reason"])
        self.assertTrue(any(error["stage"] == "record_process_group_cleanup" for error in metadata["errors"]))

    def test_record_launch_failure_retains_surviving_process_group_ownership(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = LabRuntime(LabStore(Path(tmp)), LiveHub())
            process = mock.Mock()
            process.pid = 43210
            process.poll.return_value = None
            process.stdout = mock.Mock()
            config = RecorderConfig(
                session_id="launch-cleanup-survivor",
                label="sleep",
                board="muse-s",
                output_dir=Path(tmp),
                preset="p61",
            )

            with (
                mock.patch("muse_sleep_lab.server.subprocess.Popen", return_value=process),
                mock.patch("muse_sleep_lab.server._stop_recorder_process_group", return_value=False),
                mock.patch("muse_sleep_lab.server.threading.Thread.start", side_effect=RuntimeError("thread launch failed")),
            ):
                with self.assertRaisesRegex(RuntimeError, "thread launch failed"):
                    runtime._start_record_process(config)

        self.assertIs(runtime._processes[config.session_id], process)
        self.assertEqual(runtime._process_roots[config.session_id], config.session_id)
        self.assertTrue(runtime._shutting_down)
        self.assertTrue(runtime._shutdown_event.is_set())
        self.assertNotIn(config.session_id, runtime._threads)
        self.assertNotIn(config.session_id, runtime._watchdogs)
        process.stdout.close.assert_not_called()

    def test_watchdog_launch_failure_retains_group_and_running_monitor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = LabRuntime(LabStore(Path(tmp)), LiveHub())
            process = mock.Mock()
            process.pid = 43211
            process.poll.return_value = None
            process.stdout = mock.Mock()
            monitor_thread = mock.Mock()
            watchdog_thread = mock.Mock()
            watchdog_thread.start.side_effect = RuntimeError("watchdog launch failed")
            config = RecorderConfig(
                session_id="watchdog-launch-survivor",
                label="sleep",
                board="muse-s",
                output_dir=Path(tmp),
                preset="p61",
            )

            with (
                mock.patch("muse_sleep_lab.server.subprocess.Popen", return_value=process),
                mock.patch("muse_sleep_lab.server._stop_recorder_process_group", return_value=False),
                mock.patch(
                    "muse_sleep_lab.server.threading.Thread",
                    side_effect=[monitor_thread, watchdog_thread],
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "watchdog launch failed"):
                    runtime._start_record_process(config)

        monitor_thread.start.assert_called_once_with()
        self.assertIs(runtime._processes[config.session_id], process)
        self.assertIs(runtime._threads[config.session_id], monitor_thread)
        self.assertEqual(runtime._process_roots[config.session_id], config.session_id)
        self.assertTrue(runtime._shutting_down)
        self.assertNotIn(config.session_id, runtime._watchdogs)

    def test_monitor_finalizer_retains_surviving_process_group_ownership(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            runtime = LabRuntime(store, LiveHub())
            process = mock.Mock()
            process.stdout = None
            process.wait.side_effect = RuntimeError("monitor read failed")
            config = RecorderConfig(
                session_id="monitor-finalizer-survivor",
                label="sleep",
                board="muse-s",
                output_dir=Path(tmp),
                preset="p61",
            )
            runtime._processes[config.session_id] = process
            runtime._process_roots[config.session_id] = "root-session"
            runtime._threads[config.session_id] = mock.Mock()

            with mock.patch("muse_sleep_lab.server._recorder_process_group_alive", return_value=True):
                runtime._record_process_monitor(config, process, Path(tmp) / "record_worker.log")

        self.assertIs(runtime._processes[config.session_id], process)
        self.assertEqual(runtime._process_roots[config.session_id], "root-session")
        self.assertTrue(runtime._shutting_down)
        self.assertTrue(runtime._shutdown_event.is_set())
        self.assertNotIn(config.session_id, runtime._threads)

    def test_backend_api_preflight_returns_board_channel_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"

            try:
                response = _json_request(f"{base_url}/api/preflight")
                preflight = response["preflight"]
                boards = {board["board"]: board for board in preflight["boards"]}

                self.assertEqual(preflight["defaults"]["board"], "muse-s")
                self.assertEqual(preflight["defaults"]["preset"], "p61")
                self.assertEqual(preflight["data"]["recordings_root"], str(Path(tmp).resolve()))
                self.assertIn(preflight["bluetooth"]["status"], {"launcher_active", "launcher_available_inactive", "launcher_missing", "unsupported_platform"})
                self.assertIn("muse-s", boards)
                self.assertIn("default", boards["muse-s"]["channel_map"])
                self.assertIn("auxiliary", boards["muse-s"]["channel_map"])
                self.assertIn("ancillary", boards["muse-s"]["channel_map"])
                self.assertIn("eeg_channels", boards["muse-s"]["channel_map"]["default"])
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_backend_api_rejects_unknown_board_before_creating_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"

            try:
                with self.assertRaises(HTTPError) as invalid:
                    _json_request(
                        f"{base_url}/api/sessions/start",
                        {"label": "typo", "board": "muse-s-typo", "preset": "custom-preset"},
                    )
                sessions = store.list_sessions()
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        self.assertEqual(invalid.exception.code, 400)
        self.assertEqual(sessions, [])

    def _night_report_request(self, tmp: str, *, status: str, analysis: dict[str, Any] | None, report_html: str | None) -> tuple[int, str]:
        store = LabStore(Path(tmp))
        part_dir = Path(tmp) / "part-1"
        store.create_session(
            session_id="part-1",
            label="sleep",
            board="muse-s",
            board_id=board_id_for("muse-s"),
            preset="p61",
            output_dir=part_dir,
            requested_duration_s=3600,
            started_at="2026-06-01T05:00:00+00:00",
            status="recording",
        )
        if status != "recording":
            store.update_session("part-1", status=status, stopped_at="2026-06-01T06:00:00+00:00", actual_duration_s=3600)
        part_dir.mkdir(parents=True, exist_ok=True)
        if analysis is not None:
            (part_dir / "night_analysis.json").write_text(json.dumps(analysis), encoding="utf-8")
        if report_html is not None:
            (part_dir / "night_report.html").write_text(report_html, encoding="utf-8")
        hub = LiveHub()
        runtime = LabRuntime(store, hub)
        server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            report_url = f"http://127.0.0.1:{server.server_address[1]}/api/nights/part-1/report"
            request = Request(report_url, headers={"Cookie": _local_token_cookie(report_url)})
            try:
                with urlopen(request, timeout=10) as response:
                    return response.status, response.read().decode("utf-8")
            except HTTPError as error:
                return error.code, error.read().decode("utf-8")
        finally:
            runtime.stop_all_recorders(timeout_s=2)
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_night_report_serves_saved_report_only_when_current(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, body = self._night_report_request(tmp, status="finished", analysis={"part_session_ids": ["part-1"], "status": "done", "whole_night_scoring": {"status": "done"}}, report_html="<html>saved night report</html>")
        self.assertEqual(code, 200)
        self.assertIn("saved night report", body)

    def test_night_report_without_saved_report_is_an_error_not_a_rendered_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, body = self._night_report_request(tmp, status="finished", analysis=None, report_html=None)
        self.assertEqual(code, 404)
        self.assertIn("No current night report: run night analysis", json.loads(body)["error"])

    def test_failed_night_report_is_a_conflict_carrying_the_stored_error(self) -> None:
        # A failed whole-night run still writes a report file; serving it would
        # show a normal-looking page for a night that has no staging.
        with tempfile.TemporaryDirectory() as tmp:
            code, body = self._night_report_request(
                tmp,
                status="finished",
                analysis={
                    "part_session_ids": ["part-1"],
                    "status": "failed",
                    "error": "Whole-night staging failed: scorer down. Re-run night analysis after fixing the cause.",
                    "whole_night_scoring": {"status": "failed"},
                },
                report_html="<html>failed night</html>",
            )
        self.assertEqual(code, 409)
        self.assertIn("scorer down", json.loads(body)["error"])

    def test_night_report_with_stale_parts_is_a_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, body = self._night_report_request(tmp, status="finished", analysis={"part_session_ids": ["old-part"]}, report_html="<html>old</html>")
        self.assertEqual(code, 409)
        self.assertIn("No current night report", json.loads(body)["error"])

    def test_night_report_while_recording_is_a_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, body = self._night_report_request(tmp, status="recording", analysis={"part_session_ids": ["part-1"]}, report_html="<html>old</html>")
        self.assertEqual(code, 409)
        self.assertIn("still recording", json.loads(body)["error"])

    def test_backend_api_night_report_unknown_night_404(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"

            try:
                with self.assertRaises(HTTPError) as raised:
                    _text_request(f"{base_url}/api/nights/missing/report")
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        self.assertEqual(raised.exception.code, 404)

    def test_backend_api_exposes_recording_restart_lineage_and_timing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            part1_dir = Path(tmp) / "part-1"
            part2_dir = Path(tmp) / "part-2"
            store.create_session(
                session_id="part-1",
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=part1_dir,
                requested_duration_s=7200,
                started_at="2026-06-01T05:00:00+00:00",
                status="failed",
            )
            store.upsert_job(
                job_id="part-1:record",
                session_id="part-1",
                kind="recording",
                lane="acquisition",
                title="Recording",
                status="failed",
                result={
                    "restarted_as": "part-2",
                    "capture_chain_file": str(part1_dir / "capture_chain.jsonl"),
                    "child_returncode": 75,
                    "timing": {
                        "startup_phase": "found_device_no_default_eeg",
                        "startup_phase_elapsed_s": 10.25,
                    },
                },
                error="stream stalled",
            )
            store.create_session(
                session_id="part-2",
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=part2_dir,
                requested_duration_s=3600,
                started_at="2026-06-01T06:00:12+00:00",
                status="recording",
            )
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"

            try:
                sessions_payload = _json_request(f"{base_url}/api/sessions")
                jobs_payload = _json_request(f"{base_url}/api/jobs")
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        nights = cast(list[dict[str, object]], sessions_payload["nights"])
        night = nights[0]
        parts = cast(list[dict[str, object]], night["part_summaries"])
        part = parts[0]
        restart_events = cast(list[dict[str, object]], night["restartEvents"])
        restart_event = restart_events[0]
        restart_timing = cast(dict[str, object], restart_event["timing"])
        jobs = cast(list[dict[str, object]], jobs_payload["jobs"])
        record_job = next(job for job in jobs if job["id"] == "part-1:record")
        job_timing = cast(dict[str, object], record_job["restartTiming"])
        recording_restart = cast(dict[str, object], record_job["recordingRestart"])

        self.assertEqual(restart_event["sessionId"], "part-1")
        self.assertEqual(restart_event["restartedAs"], "part-2")
        self.assertEqual(restart_event["captureChainFile"], "part-1/capture_chain.jsonl")
        self.assertEqual(restart_event["childReturncode"], 75)
        self.assertEqual(restart_timing["startup_phase_elapsed_s"], 10.25)
        self.assertEqual(part["restartEvent"], restart_event)
        self.assertEqual(record_job["restartedAs"], "part-2")
        self.assertEqual(job_timing["startup_phase"], "found_device_no_default_eeg")
        self.assertEqual(recording_restart["sessionId"], "part-1")
        self.assertEqual(recording_restart["captureChainFile"], "part-1/capture_chain.jsonl")
        self.assertNotIn("result", record_job)

    def test_backend_api_exposes_recording_progress_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            session_dir = Path(tmp) / "progress-session"
            store.create_session(
                session_id="progress-session",
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=session_dir,
                requested_duration_s=None,
                started_at="2026-06-01T05:00:00+00:00",
                status="recording",
            )
            store.upsert_job(
                job_id="progress-session:record",
                session_id="progress-session",
                kind="recording",
                lane="acquisition",
                title="Recording",
                status="running",
                result={
                    "recording_progress": {
                        "phase": "recording",
                        "stream_started": True,
                        "connected": True,
                        "has_default_segments": True,
                        "has_eeg_samples": True,
                        "latest_sample_count": 1536,
                        "first_sample_time": 1000.0,
                        "last_sample_time": 1006.0,
                        "first_sample_elapsed_s": 0.0,
                        "last_sample_elapsed_s": 6.0,
                        "last_segment_index": 3,
                        "evidence_source": "segment_index",
                    }
                },
            )
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"

            try:
                sessions_payload = _json_request(f"{base_url}/api/sessions")
                jobs_payload = _json_request(f"{base_url}/api/jobs")
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        session = cast(dict[str, object], sessions_payload["sessions"][0])
        night = cast(dict[str, object], sessions_payload["nights"][0])
        part = cast(list[dict[str, object]], night["partSummaries"])[0]
        job = cast(list[dict[str, object]], jobs_payload["jobs"])[0]
        session_progress = cast(dict[str, object], session["recordingProgress"])
        part_progress = cast(dict[str, object], part["recordingProgress"])
        job_progress = cast(dict[str, object], job["recordingProgress"])

        self.assertEqual(session["sampleCount"], 1536)
        self.assertEqual(session_progress["latestSampleCount"], 1536)
        self.assertEqual(session_progress["lastSegmentIndex"], 3)
        self.assertTrue(session_progress["streamStarted"])
        self.assertEqual(part_progress["evidenceSource"], "segment_index")
        self.assertEqual(job["sampleCount"], 1536)
        self.assertEqual(job_progress["firstSampleTime"], 1000.0)
        self.assertEqual(job_progress["lastSampleElapsedSeconds"], 6.0)

    def test_backend_api_synthetic_start_stop_finalizes_artifacts_and_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"

            try:
                start = _json_request(
                    f"{base_url}/api/sessions/start",
                    {
                        "label": "api-smoke",
                        "board": "synthetic",
                        "run_until_stopped": False,
                        "safety_cap_s": 12,
                        "checkpoint_interval_s": 1,
                        "checkpoint_window_s": 1,
                    },
                )
                session_id = str(start["id"])
                time.sleep(1.2)

                _json_request(f"{base_url}/api/sessions/{session_id}/stop", {})
                session = _wait_for_session_status(store, session_id, {"finished", "failed"})
                self.assertEqual(session["status"], "finished")
                self.assertEqual(session["stopped_early"], 1)

                session_dir = Path(session["output_dir"])
                metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))
                # The catalog commits the status before the manifest is rewritten.
                manifest = _wait_for_manifest_status(session_dir, "finished")
                artifact_kinds = {artifact["kind"] for artifact in store.get_session(session_id)["artifacts"]}
                record_job = _wait_for_job_status(store, f"{session_id}:record", {"done"})

                self.assertIn("brainflow_eeg_csv", metadata["files"])
                self.assertIn("eeg_edf", metadata["files"])
                self.assertIn("signal_quality_json", metadata["files"])
                self.assertTrue((session_dir / "brainflow_eeg.csv.gz").exists())
                self.assertTrue((session_dir / "eeg.edf").exists())
                self.assertEqual(manifest["session"]["status"], "finished")
                self.assertIn("brainflow_eeg_csv", artifact_kinds)
                self.assertIn("eeg_edf", artifact_kinds)
                self.assertIn("signal_quality_json", artifact_kinds)
                self.assertEqual(record_job["status"], "done")
                record_progress = cast(dict[str, object], record_job["recordingProgress"])
                record_result = cast(dict[str, object], record_job["result"])
                self.assertGreater(int(record_job["sampleCount"]), 0)
                self.assertGreater(int(record_progress["latestSampleCount"]), 0)
                self.assertTrue(record_progress["streamStarted"])
                self.assertTrue(record_progress["hasEegSamples"])
                self.assertIn("data_summary", record_result)
                self.assertIn("capture_summary", record_result)
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_backend_api_synthetic_headband_uses_recorder_live_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            subscriber = hub.subscribe()

            try:
                start = _json_request(
                    f"{base_url}/api/sessions/start",
                    {
                        "label": "headband-smoke",
                        "board": "synthetic-headband",
                        "run_until_stopped": False,
                        "safety_cap_s": 5,
                        "checkpoint_interval_s": 1,
                    },
                )
                session_id = str(start["id"])
                live_event = None
                deadline = time.time() + 6
                while time.time() < deadline and live_event is None:
                    try:
                        event = subscriber.get(timeout=0.5)
                    except Exception:
                        continue
                    if event.get("type") == "live" and event.get("session_id") == session_id:
                        live_event = event

                session = _wait_for_session_status(store, session_id, {"finished", "failed"})
                record_job = _wait_for_job_status(store, f"{session_id}:record", {"done"})
                session_dir = Path(session["output_dir"])
                metadata = json.loads((session_dir / "metadata.json").read_text(encoding="utf-8"))

                self.assertIsNotNone(live_event)
                self.assertEqual(session["status"], "finished")
                self.assertEqual(record_job["status"], "done")
                self.assertEqual(metadata["board"], "synthetic-headband")
                self.assertGreater(metadata["data_summary"]["default"]["sample_count"], 0)
                self.assertIn("brainflow_eeg_csv", metadata["files"])
                self.assertIn("eeg_edf", metadata["files"])
                self.assertTrue((session_dir / "segments" / "segment_index.jsonl").exists())
            finally:
                hub.unsubscribe(subscriber)
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_backend_api_immediate_synthetic_stop_fails_without_samples(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            hub = LiveHub()
            runtime = LabRuntime(store, hub)
            server = LabHTTPServer(("127.0.0.1", 0), store, hub, runtime)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"

            try:
                start = _json_request(
                    f"{base_url}/api/sessions/start",
                    {"label": "instant-stop", "board": "synthetic", "run_until_stopped": False, "safety_cap_s": 12},
                )
                session_id = str(start["id"])
                _json_request(f"{base_url}/api/sessions/{session_id}/stop", {})
                session = _wait_for_session_status(store, session_id, {"finished", "failed"})
                record_job = _wait_for_job_status(store, f"{session_id}:record", {"failed", "done"})
                metadata = json.loads((Path(session["output_dir"]) / "metadata.json").read_text(encoding="utf-8"))

                if session["status"] == "failed":
                    self.assertEqual(session["error"], "No EEG samples were captured from the synthetic stream.")
                    self.assertEqual(metadata["files"], {})
                    self.assertEqual(record_job["status"], "failed")
                else:
                    self.assertEqual(session["status"], "finished")
                    self.assertGreater(int(record_job["sampleCount"]), 0)
                    self.assertEqual(record_job["status"], "done")
            finally:
                runtime.stop_all_recorders(timeout_s=2)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


def _json_request(url: str, payload: dict[str, object] | None = None) -> dict[str, object]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    cookie = _local_token_cookie(url)
    if cookie:
        headers["Cookie"] = cookie
    request = Request(url, data=data, headers=headers)
    with urlopen(request, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def _text_request(url: str) -> str:
    headers = {}
    cookie = _local_token_cookie(url)
    if cookie:
        headers["Cookie"] = cookie
    with urlopen(Request(url, headers=headers), timeout=10) as response:
        return response.read().decode("utf-8")


def _local_token_cookie(url: str) -> str:
    parsed = urlparse(url)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        return ""
    root = f"{parsed.scheme}://{parsed.netloc}/"
    try:
        with urlopen(root, timeout=10) as response:
            raw = response.headers.get("Set-Cookie") or ""
    except Exception:
        return ""
    return raw.split(";", 1)[0]


def _wait_for_session_status(store: LabStore, session_id: str, statuses: set[str]) -> dict[str, object]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        session = store.get_session(session_id)
        if session and session["status"] in statuses:
            return session
        time.sleep(0.1)
    session = store.get_session(session_id)
    raise AssertionError(f"Session {session_id} did not reach {sorted(statuses)}; latest={session}")


def _wait_for_manifest_status(session_dir: Path, status: str) -> dict[str, Any]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        manifest = json.loads((session_dir / "manifest.json").read_text(encoding="utf-8"))
        if manifest["session"]["status"] == status:
            return manifest
        time.sleep(0.05)
    raise AssertionError(f"Manifest in {session_dir} did not reach {status}; latest={manifest['session']['status']}")


def _wait_for_job_status(store: LabStore, job_id: str, statuses: set[str]) -> dict[str, object]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        jobs = store.list_jobs()
        job = next((item for item in jobs if item["id"] == job_id), None)
        if job and job["status"] in statuses:
            return job
        time.sleep(0.1)
    jobs = store.list_jobs()
    job = next((item for item in jobs if item["id"] == job_id), None)
    raise AssertionError(f"Job {job_id} did not reach {sorted(statuses)}; latest={job}")


class LauncherStartupTests(unittest.TestCase):
    def _run_server_with_constructor(self, constructor, *, launched: bool = False, fallback: bool = False) -> str:
        fake_store = mock.Mock()
        fake_store.fail_stale_recordings.return_value = []
        fake_store.reconcile_terminal_recording_jobs.return_value = []
        fake_store.cancel_stale_background_jobs.return_value = []
        fake_server = mock.Mock(server_address=("127.0.0.1", 19123), local_token="secret-token")
        fake_server.serve_forever.side_effect = KeyboardInterrupt
        env = {"MUSE_SLEEP_LAB_LAUNCHED_BY_APP": "1"} if launched else {}
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(server_module, "LabStore", return_value=fake_store),
                mock.patch.object(server_module, "LabHTTPServer", side_effect=constructor),
                mock.patch.dict(os.environ, env, clear=True),
                contextlib.redirect_stdout(output),
                self.assertRaises(KeyboardInterrupt),
            ):
                run_server(recordings_dir=Path(tmp), allow_port_fallback=fallback)
        return output.getvalue()

    def test_port_fallback_retries_only_eaddrinuse_and_reports_bound_url(self) -> None:
        attempts = []

        def constructor(address, *args, **kwargs):
            attempts.append(address)
            if len(attempts) == 1:
                raise OSError(errno.EADDRINUSE, "occupied")
            return mock.Mock(server_address=("127.0.0.1", 19123), local_token="secret-token", serve_forever=mock.Mock(side_effect=KeyboardInterrupt), server_close=mock.Mock())

        output = self._run_server_with_constructor(constructor, launched=True, fallback=True)
        self.assertEqual(attempts, [("127.0.0.1", 8765), ("127.0.0.1", 0)])
        self.assertIn("MUSE_SLEEP_LAB_URL=http://127.0.0.1:19123\n", output)
        self.assertNotIn("secret-token", output)

    def test_port_fallback_propagates_non_eaddrinuse(self) -> None:
        attempts = []

        def constructor(address, *args, **kwargs):
            attempts.append(address)
            raise OSError(errno.EACCES, "denied")

        with self.assertRaises(OSError) as raised:
            self._run_server_with_constructor(constructor, fallback=True)
        self.assertEqual(raised.exception.errno, errno.EACCES)
        self.assertEqual(attempts, [("127.0.0.1", 8765)])

    def test_second_backend_is_rejected_before_store_initialization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            recordings_dir = Path(tmp)
            with server_module._server_instance_lock(recordings_dir):
                with (
                    mock.patch.object(server_module, "LabStore") as store_constructor,
                    self.assertRaisesRegex(RuntimeError, "already using the recordings directory"),
                ):
                    run_server(recordings_dir=recordings_dir, allow_port_fallback=True)
            store_constructor.assert_not_called()

    def test_inherited_catalog_lock_blocks_replacement_until_orphan_child_exits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            recordings_dir = Path(tmp)
            lock_path = recordings_dir / server_module.SERVER_INSTANCE_LOCK_FILENAME
            handle = lock_path.open("a+b")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                pass_fds=(handle.fileno(),),
            )
            # Closing without LOCK_UN models os._exit(): the inherited open-file
            # description must keep the advisory lock alive in the child.
            handle.close()
            try:
                with self.assertRaisesRegex(RuntimeError, "already using the recordings directory"):
                    with server_module._server_instance_lock(recordings_dir):
                        self.fail("replacement backend acquired a lock held by the recorder child")
            finally:
                child.terminate()
                child.wait(timeout=5)

            with server_module._server_instance_lock(recordings_dir):
                pass

    def test_descendant_inherited_catalog_lock_blocks_replacement_after_parent_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            recordings_dir = Path(tmp)
            lock_path = recordings_dir / server_module.SERVER_INSTANCE_LOCK_FILENAME
            handle = lock_path.open("a+b")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            script = (
                "import subprocess,sys; fd=int(sys.argv[1]); "
                "child=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
                "pass_fds=(fd,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                "print(child.pid, flush=True)"
            )
            parent = subprocess.Popen(
                [sys.executable, "-c", script, str(handle.fileno())],
                pass_fds=(handle.fileno(),),
                stdout=subprocess.PIPE,
                text=True,
            )
            output, _ = parent.communicate(timeout=5)
            descendant_pid = int(output.strip())
            handle.close()
            try:
                with self.assertRaisesRegex(RuntimeError, "already using the recordings directory"):
                    with server_module._server_instance_lock(recordings_dir):
                        self.fail("replacement backend acquired a lock held by a recorder descendant")
            finally:
                os.kill(descendant_pid, signal.SIGTERM)

            deadline = time.monotonic() + 5
            while True:
                try:
                    with server_module._server_instance_lock(recordings_dir):
                        break
                except RuntimeError:
                    if time.monotonic() >= deadline:
                        self.fail("descendant did not release inherited catalog lock")
                    time.sleep(0.05)

    def test_shutdown_kills_and_reaps_unresponsive_recorder_before_returning(self) -> None:
        class HungProcess:
            def __init__(self) -> None:
                self.returncode = None
                self.signals: list[int] = []
                self.terminate_called = False
                self.kill_called = False

            def poll(self):
                return self.returncode

            def send_signal(self, value: int) -> None:
                self.signals.append(value)

            def terminate(self) -> None:
                self.terminate_called = True

            def kill(self) -> None:
                self.kill_called = True
                self.returncode = -signal.SIGKILL

            def wait(self, timeout=None):
                if self.returncode is None:
                    raise subprocess.TimeoutExpired("hung-recorder", timeout)
                return self.returncode

        store = mock.Mock()
        runtime = LabRuntime(store, LiveHub())
        process = HungProcess()
        runtime._processes["hung-session"] = process  # type: ignore[assignment]

        runtime.stop_all_recorders(timeout_s=0)

        self.assertEqual(process.signals, [signal.SIGINT])
        self.assertTrue(process.terminate_called)
        self.assertTrue(process.kill_called)
        self.assertEqual(process.poll(), -signal.SIGKILL)

    def test_shutdown_continues_after_child_exits_during_signal(self) -> None:
        class ExitedDuringSignal:
            def __init__(self) -> None:
                self.returncode = None

            def poll(self):
                return self.returncode

            def send_signal(self, value: int) -> None:
                del value
                self.returncode = 0
                raise ProcessLookupError

            def wait(self, timeout=None):
                del timeout
                return int(self.returncode or 0)

        store = mock.Mock()
        runtime = LabRuntime(store, LiveHub())
        exited = ExitedDuringSignal()
        survivor = mock.Mock()
        survivor.poll.side_effect = [None, None, None, None] + [-signal.SIGKILL] * 20
        survivor.wait.side_effect = [
            subprocess.TimeoutExpired("survivor", 0),
            subprocess.TimeoutExpired("survivor", RECORD_PROCESS_TERMINATE_GRACE_S),
            -signal.SIGKILL,
        ]
        runtime._processes = {"exited": exited, "survivor": survivor}  # type: ignore[dict-item]

        runtime.stop_all_recorders(timeout_s=0)

        survivor.send_signal.assert_called_once_with(signal.SIGINT)
        survivor.terminate.assert_called_once()
        survivor.kill.assert_called_once()

    def test_shutdown_rejects_late_recording_start(self) -> None:
        store = mock.Mock()
        runtime = LabRuntime(store, LiveHub())
        runtime.stop_all_recorders(timeout_s=0)

        with self.assertRaisesRegex(RuntimeError, "shutdown is in progress"):
            runtime.start_session({"board": "synthetic", "synthetic": True})

        store.get_session.assert_not_called()

    def test_shutdown_returns_promptly_with_unresponsive_background_worker(self) -> None:
        runtime = LabRuntime(mock.Mock(), LiveHub())
        release = Event()
        worker = Thread(target=release.wait, name="wedged-analysis-worker")
        worker.start()
        runtime._job_threads.add(worker)

        started = time.monotonic()
        unresponsive = runtime.stop_all_recorders(timeout_s=0)
        elapsed = time.monotonic() - started
        release.set()
        worker.join(timeout=2)

        self.assertLess(elapsed, 1.0)
        self.assertEqual(unresponsive, ["wedged-analysis-worker"])

    def test_server_shutdown_force_exits_before_releasing_lock_for_unresponsive_worker(self) -> None:
        runtime = LabRuntime(mock.Mock(), LiveHub())
        release = Event()
        worker = Thread(target=release.wait, name="wedged-analysis-worker")
        worker.start()
        runtime._job_threads.add(worker)

        with mock.patch.object(server_module.os, "_exit", side_effect=RuntimeError("forced backend exit")) as exit_process:
            with self.assertRaisesRegex(RuntimeError, "forced backend exit"):
                runtime.stop_all_recorders(timeout_s=0, force_exit_on_timeout=True)

        release.set()
        worker.join(timeout=2)
        exit_process.assert_called_once_with(1)

    def test_stop_session_tolerates_child_exit_during_signal(self) -> None:
        process = mock.Mock()
        process.poll.return_value = None
        process.send_signal.side_effect = ProcessLookupError
        store = mock.Mock(base_dir=Path("/tmp/recordings"))
        runtime = LabRuntime(store, LiveHub())
        runtime._processes["race-session"] = process

        with mock.patch.object(server_module, "recording_job_result", return_value={}):
            result = runtime.stop_session("race-session")

        self.assertEqual(result["status"], "stopping")
        self.assertNotIn("race-session", runtime._stop_threads)

    def test_completed_background_job_is_removed_from_shutdown_tracking(self) -> None:
        runtime = LabRuntime(mock.Mock(), LiveHub())
        completed = Event()

        runtime._start_tracked_job_thread(completed.set, (), name="tracked-test-worker")
        self.assertTrue(completed.wait(timeout=2))
        deadline = time.monotonic() + 2
        while runtime._job_threads and time.monotonic() < deadline:
            time.sleep(0.01)

        self.assertEqual(runtime._job_threads, set())

    def test_watchdog_child_exit_race_still_persists_failure_evidence(self) -> None:
        class ExitDuringTerminate:
            def __init__(self) -> None:
                self.returncode = None

            def poll(self):
                return self.returncode

            def terminate(self) -> None:
                self.returncode = 0
                raise ProcessLookupError

            def wait(self, timeout=None):
                del timeout
                return int(self.returncode or 0)

        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp))
            runtime = LabRuntime(store, LiveHub())
            session_id = "watchdog-exit-race"
            session_dir = store.base_dir / session_id
            store.create_session(
                session_id=session_id,
                label="sleep",
                board="muse-s",
                board_id=board_id_for("muse-s"),
                preset="p61",
                output_dir=session_dir,
                requested_duration_s=600,
                started_at="2026-09-03T05:00:00+00:00",
                status="recording",
            )
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "session_id": session_id,
                        "started_at_iso": "2026-09-03T05:00:00+00:00",
                        "requested_duration_s": 600,
                        "board": "muse-s",
                        "board_id": board_id_for("muse-s"),
                        "preset": "p61",
                        "files": {},
                        "errors": [],
                    }
                ),
                encoding="utf-8",
            )

            runtime._fail_stalled_record_process(
                RecorderConfig(
                    session_id=session_id,
                    label="sleep",
                    board="muse-s",
                    minutes=10,
                    output_dir=store.base_dir,
                    preset="p61",
                ),
                ExitDuringTerminate(),  # type: ignore[arg-type]
                "watchdog race",
                finalize_partial=False,
            )

            session = store.get_session(session_id)
            chain = (session_dir / "capture_chain.jsonl").read_text(encoding="utf-8")

        self.assertEqual(session["status"], "failed")
        self.assertEqual(session["jobs"][0]["status"], "failed")
        self.assertIn("watchdog race", chain)


if __name__ == "__main__":
    unittest.main()
