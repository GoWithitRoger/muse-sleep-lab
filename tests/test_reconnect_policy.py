from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from muse_sleep_lab.recording import RecorderConfig, board_id_for
from muse_sleep_lab.server import (
    LabRuntime,
    LiveHub,
    _is_recoverable_muse_connection_failure,
)
from muse_sleep_lab.storage import LabStore


class ReconnectPolicyTests(unittest.TestCase):
    def _runtime(self, *, requested_duration_s: float | None = None) -> tuple[LabRuntime, LabStore, str]:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        store = LabStore(Path(temp_dir.name))
        root_id = "20260909-sleep-root"
        started_at = datetime.now(timezone.utc).isoformat()
        session_dir = store.base_dir / root_id
        store.create_session(
            session_id=root_id,
            label="sleep",
            board="muse-s",
            board_id=board_id_for("muse-s"),
            preset="p61",
            output_dir=session_dir,
            requested_duration_s=requested_duration_s,
            started_at=started_at,
            status="failed",
        )
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / "metadata.json").write_text(
            json.dumps({"session_id": root_id, "errors": []}),
            encoding="utf-8",
        )
        return LabRuntime(store, LiveHub()), store, root_id

    def test_prolonged_absence_waits_then_launches_a_fresh_part(self) -> None:
        runtime, store, root_id = self._runtime()
        started = threading.Event()
        launched: list[RecorderConfig] = []
        config = RecorderConfig(
            session_id="retry-part-1",
            label="sleep",
            board="muse-s",
            output_dir=store.base_dir,
            run_until_stopped=True,
            preset="p61",
        )

        def launch(next_config: RecorderConfig, *, root_session_id: str | None = None) -> str:
            self.assertEqual(root_id, root_session_id)
            launched.append(next_config)
            started.set()
            return datetime.now(timezone.utc).isoformat()

        with (
            mock.patch("muse_sleep_lab.server.RECORD_PROCESS_RECONNECT_INITIAL_DELAY_S", 0.03),
            mock.patch("muse_sleep_lab.server.RECORD_PROCESS_RECONNECT_MAX_DELAY_S", 0.03),
            mock.patch.object(runtime, "_start_record_process", side_effect=launch),
        ):
            retry = runtime._schedule_record_process_retry(
                config,
                root_session_id=root_id,
                reason="BOARD_NOT_READY_ERROR:7",
            )
            self.assertIsNotNone(retry)
            retry_thread = runtime._retry_threads.get(root_id)
            self.assertTrue(started.wait(2.0))
            if retry_thread is not None:
                retry_thread.join(timeout=2.0)

        self.assertEqual(len(launched), 1)
        self.assertEqual(launched[0].session_id, config.session_id)
        reconnect_job = next(job for job in store.list_jobs() if job["id"] == f"{root_id}:reconnect")
        self.assertEqual(reconnect_job["status"], "done")

    def test_pending_retry_is_exposed_on_session_progress(self) -> None:
        runtime, store, root_id = self._runtime()
        config = RecorderConfig(
            session_id="retry-part-progress",
            label="sleep",
            board="muse-s",
            output_dir=store.base_dir,
            run_until_stopped=True,
            preset="p61",
        )
        with mock.patch("muse_sleep_lab.server.RECORD_PROCESS_RECONNECT_INITIAL_DELAY_S", 1.0):
            runtime._schedule_record_process_retry(config, root_session_id=root_id, reason="device not found")
            retry_thread = runtime._retry_threads.get(root_id)
            session = store.get_session(root_id)
            progress = session["recording_progress"]
            self.assertTrue(progress["retry_armed"])
            self.assertEqual(progress["reconnect_state"], "waiting_for_reconnect")
            self.assertEqual(progress["reconnect_attempt"], 1)
            self.assertTrue(progress["reconnect_next_attempt_at"])
            self.assertEqual(progress["reconnect_reason"], "device not found")
            runtime.stop_session(root_id)
            if retry_thread is not None:
                retry_thread.join(timeout=2.0)

    def test_monitor_routes_board_not_ready_startup_to_backoff_retry(self) -> None:
        runtime, store, root_id = self._runtime()
        session_dir = store.base_dir / root_id
        (session_dir / "record_worker.log").write_text(
            "BrainFlow BOARD_NOT_READY_ERROR:7 while discovering Muse\n",
            encoding="utf-8",
        )
        started = threading.Event()
        launched: list[RecorderConfig] = []

        def launch(config: RecorderConfig, *, root_session_id: str | None = None) -> str:
            self.assertEqual(root_session_id, root_id)
            launched.append(config)
            started.set()
            return datetime.now(timezone.utc).isoformat()

        process = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.exit(1)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        config = RecorderConfig(
            session_id=root_id,
            label="sleep",
            board="muse-s",
            output_dir=store.base_dir,
            run_until_stopped=True,
            preset="p61",
        )
        with (
            mock.patch("muse_sleep_lab.server.RECORD_PROCESS_RECONNECT_INITIAL_DELAY_S", 0.03),
            mock.patch("muse_sleep_lab.server.RECORD_PROCESS_RECONNECT_MAX_DELAY_S", 0.03),
            mock.patch.object(runtime, "_start_record_process", side_effect=launch),
        ):
            runtime._record_process_monitor(config, process, session_dir / "record_worker.log")
            self.assertTrue(started.wait(2.0))
            retry_thread = runtime._retry_threads.get(root_id)
            if retry_thread is not None:
                retry_thread.join(timeout=2.0)

        self.assertEqual(len(launched), 1)
        self.assertEqual(launched[0].board, "muse-s")
        self.assertTrue((session_dir / "capture_chain.jsonl").exists())

    def test_stop_cancels_a_pending_retry_without_launching_a_child(self) -> None:
        runtime, store, root_id = self._runtime()
        launched: list[RecorderConfig] = []
        config = RecorderConfig(
            session_id="retry-part-stop",
            label="sleep",
            board="muse-s",
            output_dir=store.base_dir,
            run_until_stopped=True,
            preset="p61",
        )

        with (
            mock.patch("muse_sleep_lab.server.RECORD_PROCESS_RECONNECT_INITIAL_DELAY_S", 1.0),
            mock.patch.object(runtime, "_start_record_process", side_effect=lambda *args, **kwargs: launched.append(args[0])),
        ):
            runtime._schedule_record_process_retry(config, root_session_id=root_id, reason="device not found")
            retry_thread = runtime._retry_threads.get(root_id)
            time.sleep(0.03)
            result = runtime.stop_session(root_id)
            if retry_thread is not None:
                retry_thread.join(timeout=2.0)

        self.assertEqual(result["status"], "stopping")
        self.assertEqual(launched, [])
        reconnect_job = next(job for job in store.list_jobs() if job["id"] == f"{root_id}:reconnect")
        self.assertEqual(reconnect_job["status"], "cancelled")

    def test_connection_policy_rejects_terminal_configuration_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "record_worker.log"
            log_file.write_text("BrainFlow INVALID_ARGUMENTS_ERROR:2 invalid preset\n", encoding="utf-8")
            config = RecorderConfig(session_id="terminal", output_dir=Path("recordings"), board="muse-s", preset="bad")
            self.assertFalse(
                _is_recoverable_muse_connection_failure(
                    config,
                    error="BrainFlow INVALID_ARGUMENTS_ERROR:2",
                    metadata={"errors": []},
                    log_file=log_file,
                )
            )

    def test_connection_policy_rejects_bluetooth_permission_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "record_worker.log"
            log_file.write_text(
                "Bluetooth permission denied by CoreBluetooth\n",
                encoding="utf-8",
            )
            self.assertFalse(
                _is_recoverable_muse_connection_failure(
                    RecorderConfig(session_id="permission", output_dir=Path("recordings"), board="muse-s"),
                    error="Bluetooth permission denied",
                    metadata={"errors": []},
                    log_file=log_file,
                )
            )

    def test_retry_worker_honors_root_safety_cap(self) -> None:
        runtime, store, root_id = self._runtime(requested_duration_s=60)
        config = RecorderConfig(
            session_id="retry-part-cap",
            label="sleep",
            board="muse-s",
            output_dir=store.base_dir,
            run_until_stopped=True,
            safety_cap_s=60,
            preset="p61",
        )
        launched: list[RecorderConfig] = []
        with (
            mock.patch("muse_sleep_lab.server.RECORD_PROCESS_RECONNECT_INITIAL_DELAY_S", 0.01),
            mock.patch.object(runtime, "_start_record_process", side_effect=lambda *args, **kwargs: launched.append(args[0])),
        ):
            runtime._schedule_record_process_retry(config, root_session_id=root_id, reason="device not found")
            time.sleep(0.05)
            retry_thread = runtime._retry_threads.get(root_id)
            if retry_thread is not None:
                retry_thread.join(timeout=2.0)
        self.assertEqual(launched, [])
        reconnect_job = next(job for job in store.list_jobs() if job["id"] == f"{root_id}:reconnect")
        self.assertEqual(reconnect_job["status"], "failed")

    def test_retry_worker_rechecks_cap_after_waiting_for_old_child(self) -> None:
        runtime, store, root_id = self._runtime(requested_duration_s=120)
        config = RecorderConfig(
            session_id="retry-part-wait-cap",
            label="sleep",
            board="muse-s",
            output_dir=store.base_dir,
            run_until_stopped=True,
            safety_cap_s=120,
            preset="p61",
        )
        old_child = mock.Mock()
        runtime._processes["old-child"] = old_child
        runtime._process_roots["old-child"] = root_id
        remaining = iter((120.0, 10.0))
        with (
            mock.patch("muse_sleep_lab.server.RECORD_PROCESS_RECONNECT_INITIAL_DELAY_S", 0.0),
            mock.patch("muse_sleep_lab.server.RECORD_PROCESS_RECONNECT_MAX_DELAY_S", 0.0),
            mock.patch("muse_sleep_lab.server.RECORD_PROCESS_WATCHDOG_INTERVAL_S", 0.001),
            mock.patch("muse_sleep_lab.server._recorder_process_group_alive", side_effect=(True, False)),
            mock.patch.object(runtime, "_remaining_recording_seconds", side_effect=lambda *args: next(remaining)),
            mock.patch.object(runtime, "_start_record_process") as launch,
        ):
            runtime._schedule_record_process_retry(config, root_session_id=root_id, reason="device not found")
            retry_thread = runtime._retry_threads.get(root_id)
            if retry_thread is not None:
                retry_thread.join(timeout=2.0)
        launch.assert_not_called()
        reconnect_job = next(job for job in store.list_jobs() if job["id"] == f"{root_id}:reconnect")
        self.assertEqual(reconnect_job["status"], "failed")

    def test_uncapped_watchdog_restart_does_not_stop_at_legacy_96_limit(self) -> None:
        runtime, store, root_id = self._runtime()
        runtime._restart_counts[root_id] = 96
        config = RecorderConfig(
            session_id=root_id,
            label="sleep",
            board="muse-s",
            output_dir=store.base_dir,
            run_until_stopped=True,
            preset="p61",
        )
        replacement = runtime._restart_config_after_stall(
            config,
            restart_allowed=True,
            enforce_restart_limit=False,
        )
        self.assertIsNotNone(replacement)

    def test_start_is_blocked_while_a_reconnect_is_pending(self) -> None:
        runtime, _store, root_id = self._runtime()
        runtime._retry_events[root_id] = threading.Event()
        with self.assertRaisesRegex(ValueError, "already active"):
            runtime.start_session({"board": "muse-s", "label": "second"})

    def test_start_is_blocked_while_an_existing_real_child_is_registered(self) -> None:
        runtime, _store, _root_id = self._runtime()
        runtime._processes["active-real-part"] = mock.Mock()
        with self.assertRaisesRegex(ValueError, "already active"):
            runtime.start_session({"board": "muse-s", "label": "second"})

    def test_stop_root_targets_active_reconnect_child(self) -> None:
        runtime, store, root_id = self._runtime()
        child_id = "retry-active-child"
        store.create_session(
            session_id=child_id,
            label="sleep",
            board="muse-s",
            board_id=board_id_for("muse-s"),
            preset="p61",
            output_dir=store.base_dir / child_id,
            requested_duration_s=None,
            started_at=datetime.now(timezone.utc).isoformat(),
            status="recording",
        )
        process = mock.Mock()
        process.poll.return_value = 1
        runtime._processes[child_id] = process
        runtime._process_roots[child_id] = root_id
        with mock.patch("muse_sleep_lab.server._signal_recorder_process_group", return_value=False):
            result = runtime.stop_session(root_id)
        self.assertEqual(result["status"], "stopping")
        job = next(job for job in store.list_jobs() if job["id"] == f"{child_id}:record")
        self.assertEqual(job["session_id"], child_id)


if __name__ == "__main__":
    unittest.main()
