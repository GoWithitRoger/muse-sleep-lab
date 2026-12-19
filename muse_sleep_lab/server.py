"""Local HTTP/WebSocket service for Muse Sleep Lab Center."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import errno
import fcntl
import gzip
import hashlib
import ipaddress
import json
import mimetypes
import os
import queue
import secrets
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
import traceback
import uuid
import zlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, BinaryIO, Callable, Generator, cast
from urllib.parse import parse_qs, quote, unquote, urlparse

from .recording import (
    MAX_SAFETY_CAP_S,
    MIN_SAFETY_CAP_S,
    PARENT_RECOVERY_EXIT_CODE,
    PARENT_RECOVERY_STAGE,
    RecorderConfig,
    SUPPORTED_PREFLIGHT_BOARDS,
    assemble_session_artifacts_from_segments,
    build_preflight_report,
    clean_label,
    finalize_partial_recording_from_segments,
    record_session,
    recording_job_result,
    recording_progress_summary,
    recording_safety_cap_s,
)
from .capture_materialization import is_compressed_csv
from .progress_reader import RecorderProgressReader
from .session_metadata import append_session_metadata_error, read_session_metadata
from .results_summary import NightNeedsReanalysis, build_night_results_summary
from .storage import (
    ACTIVE_SESSION_STATES,
    TERMINAL_SESSION_STATES,
    SESSION_STATE_ASSEMBLING,
    SESSION_STATE_STOPPING,
    Artifact,
    LabStore,
)
from .timeutils import local_session_stamp, utc_now_iso
from .epoch_review import load_night_epoch_review
from .review_notes import ReviewConflict, read_notes, save_note

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
STATIC_DIR = Path(__file__).with_name("static")
LIVE_EVENT_PREFIX = "__MUSE_LIVE__ "
RECORD_PROCESS_STARTUP_TIMEOUT_S = 10.0
RECORD_PROCESS_STALL_TIMEOUT_S = 25.0
RECORD_PROCESS_WATCHDOG_INTERVAL_S = 1.0
RECORD_PROCESS_TERMINATE_GRACE_S = 3.0
RECORD_PROCESS_STOP_GRACE_S = 5.0
RECORD_PROCESS_ASSEMBLY_TIMEOUT_S = 300.0
RECORD_PROCESS_MAX_RESTARTS = 96
RECORD_PROCESS_RESTART_MIN_REMAINING_S = 60.0
RECORD_PROCESS_RECONNECT_INITIAL_DELAY_S = 5.0
RECORD_PROCESS_RECONNECT_MAX_DELAY_S = 60.0
LOCAL_TOKEN_COOKIE = "muse_sleep_lab_token"
LOCAL_TOKEN_HEADER = "X-Muse-Sleep-Lab-Token"
LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "::1"}
DEV_ORIGIN_PORTS = {5173}
MAX_REQUEST_BODY_BYTES = 2 * 1024 * 1024
MAX_FILE_RESPONSE_BYTES = 50 * 1024 * 1024
MAX_DYNAMIC_RESPONSE_BYTES = 50 * 1024 * 1024
MAX_CONCURRENT_FILE_TRANSFERS = 3
FILE_TRANSFER_TIMEOUT_S = 60.0
FILE_STREAM_CHUNK_BYTES = 1024 * 1024
SERVER_INSTANCE_LOCK_FILENAME = ".lab-center.lock"


class RequestBodyTooLarge(ValueError):
    """Raised when a local API request exceeds the bounded body limit."""


def _recorder_process_group_alive(process: subprocess.Popen[str]) -> bool:
    pid = getattr(process, "pid", None)
    if isinstance(pid, int):
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return process.poll() is None
        except OSError:
            return True
        return True
    return process.poll() is None


def _signal_recorder_process_group(process: subprocess.Popen[str], signum: int) -> bool:
    pid = getattr(process, "pid", None)
    if isinstance(pid, int):
        try:
            os.killpg(pid, signum)
            return True
        except ProcessLookupError:
            if process.poll() is not None:
                return False
        except OSError:
            pass
    try:
        if signum == signal.SIGTERM:
            process.terminate()
        elif signum == signal.SIGKILL:
            process.kill()
        else:
            process.send_signal(signum)
        return True
    except OSError:
        return False


def _wait_for_recorder_process_group_exit(process: subprocess.Popen[str], timeout_s: float) -> bool:
    deadline = time.monotonic() + max(0.0, timeout_s)
    while _recorder_process_group_alive(process):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _stop_recorder_process_group(process: subprocess.Popen[str]) -> bool:
    """Stop a recorder and prove that its whole process group has exited."""
    if not _recorder_process_group_alive(process):
        return True
    _signal_recorder_process_group(process, signal.SIGTERM)
    if process.poll() is None:
        try:
            process.wait(timeout=RECORD_PROCESS_TERMINATE_GRACE_S)
        except (OSError, subprocess.TimeoutExpired):
            pass
    if _wait_for_recorder_process_group_exit(process, RECORD_PROCESS_TERMINATE_GRACE_S):
        return True
    _signal_recorder_process_group(process, signal.SIGKILL)
    if process.poll() is None:
        try:
            process.wait(timeout=RECORD_PROCESS_TERMINATE_GRACE_S)
        except (OSError, subprocess.TimeoutExpired):
            pass
    return _wait_for_recorder_process_group_exit(process, RECORD_PROCESS_TERMINATE_GRACE_S)


class LiveHub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: list[queue.Queue[dict[str, Any]]] = []
        self.last_event: dict[str, Any] = {"type": "hello", "status": "idle", "at": utc_now_iso()}

    def publish(self, event: dict[str, Any]) -> None:
        event = {"at": utc_now_iso(), **event}
        with self._lock:
            # Keep publication of the replay value and subscriber delivery in
            # one critical section so subscribe cannot register against a
            # stale last_event and miss the concurrent publication.
            self.last_event = event
            subscribers = list(self._subscribers)
            for subscriber in subscribers:
                try:
                    subscriber.put_nowait(event)
                except queue.Full:
                    # Live snapshots are replaceable evidence. Preserve the
                    # queue bound while making a slow consumer catch up to the
                    # newest event instead of retaining a stale backlog.
                    try:
                        subscriber.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        subscriber.put_nowait(event)
                    except queue.Full:
                        # A concurrent consumer may have filled the queue
                        # between the eviction and replacement; the next
                        # publication will retry delivery.
                        pass

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        subscriber: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=100)
        with self._lock:
            subscriber.put_nowait(self.last_event)
            self._subscribers.append(subscriber)
        return subscriber

    def unsubscribe(self, subscriber: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            if subscriber in self._subscribers:
                self._subscribers.remove(subscriber)


class LabRuntime:
    def __init__(self, store: LabStore, hub: LiveHub, *, instance_lock_fd: int | None = None) -> None:
        self.store = store
        self.hub = hub
        self._instance_lock_fd = instance_lock_fd
        self._lock = threading.RLock()
        self._recorders: dict[str, threading.Event] = {}
        self._processes: dict[str, subprocess.Popen[str]] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._watchdogs: dict[str, threading.Thread] = {}
        self._stop_threads: dict[str, threading.Thread] = {}
        self._job_threads: set[threading.Thread] = set()
        self._active_job_ids: set[str] = set()
        self._finalizing_session_ids: set[str] = set()
        self._process_roots: dict[str, str] = {}
        self._restart_counts: dict[str, int] = {}
        self._handled_processes: set[tuple[str, int]] = set()
        self._retry_events: dict[str, threading.Event] = {}
        self._retry_threads: dict[str, threading.Thread] = {}
        self._retry_counts: dict[str, int] = {}
        self._retry_session_roots: dict[str, str] = {}
        self._auto_analyze_intents: dict[str, bool] = {}
        self._shutting_down = False
        self._shutdown_event = threading.Event()

    def start_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._require_accepting_work()
            return self._start_session(payload)

    def _start_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        label = clean_label(str(payload.get("label") or "sleep"))
        run_until_stopped, safety_cap_s = _recording_safety_from_payload(payload)
        board = str(payload.get("board") or "muse-s")
        synthetic = bool(payload.get("synthetic") or board == "synthetic")
        if synthetic:
            board = "synthetic"
        if board not in {item[0] for item in SUPPORTED_PREFLIGHT_BOARDS}:
            raise ValueError(f"Unsupported board: {board}")
        if not synthetic and (self._processes or self._retry_events):
            raise ValueError("A real Muse recording or reconnect attempt is already active.")
        session_id = self._unique_session_id(label)
        timeout_s = _float_payload(payload, "timeout_s", 15.0)
        config = RecorderConfig(
            session_id=session_id,
            label=label,
            board=board,
            output_dir=self.store.base_dir,
            run_until_stopped=run_until_stopped,
            safety_cap_s=safety_cap_s,
            serial_number=payload.get("serial_number") or None,
            mac_address=payload.get("mac_address") or None,
            preset=payload.get("preset") or None,
            timeout_s=timeout_s if timeout_s is not None else 15.0,
            low_latency=str(payload.get("low_latency") or "false"),
            include_other_eeg=bool(payload.get("include_other_eeg")),
            synthetic=synthetic,
            checkpoint_interval_s=_float_payload(payload, "checkpoint_interval_s", 10.0) or 10.0,
            checkpoint_window_s=_float_payload(payload, "checkpoint_window_s", None),
        )
        # Keep this intent in the runtime root so reconnect-created parts do
        # not lose the user's request. The root analysis helper consumes it
        # after the logical night has a terminal capture part.
        self._auto_analyze_intents[session_id] = bool(
            payload.get("auto_analyze", board in {"muse-s", "muse-s-athena", "muse-s-bled"})
        )
        if config.synthetic:
            stop_event = threading.Event()
            with self._lock:
                self._recorders[session_id] = stop_event
            thread = threading.Thread(target=self._record_worker, args=(config, stop_event), daemon=False, name=f"record-{session_id}")
            with self._lock:
                self._threads[session_id] = thread
            thread.start()
        else:
            self._start_record_process(config, root_session_id=session_id)
        self.hub.publish({"type": "recording_status", "session_id": session_id, "status": "starting"})
        return {
            "id": session_id,
            "session_id": session_id,
            "label": label,
            "status": "starting",
        }

    def stop_all_recorders(
        self,
        timeout_s: float = 20.0,
        *,
        force_exit_on_timeout: bool = False,
    ) -> list[str]:
        with self._lock:
            self._shutting_down = True
            self._shutdown_event.set()
            active = list(self._recorders.items())
            processes = list(self._processes.items())
            retry_events = list(self._retry_events.values())
            retry_threads = list(self._retry_threads.values())
            threads = (
                list(self._threads.values())
                + list(self._watchdogs.values())
                + list(self._stop_threads.values())
                + list(self._job_threads)
                + retry_threads
            )
        for session_id, stop_event in active:
            stop_event.set()
        for retry_event in retry_events:
            retry_event.set()
        for session_id, process in processes:
            if _recorder_process_group_alive(process):
                _signal_recorder_process_group(process, signal.SIGINT)
        graceful_deadline = time.monotonic() + max(0.0, timeout_s)
        for _, process in processes:
            remaining = max(0.0, graceful_deadline - time.monotonic())
            try:
                process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                pass
        for _, process in processes:
            if _recorder_process_group_alive(process):
                _signal_recorder_process_group(process, signal.SIGTERM)
        terminate_deadline = time.monotonic() + RECORD_PROCESS_TERMINATE_GRACE_S
        for _, process in processes:
            if process.poll() is None:
                remaining = max(0.0, terminate_deadline - time.monotonic())
                try:
                    process.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    pass
        for _, process in processes:
            if _recorder_process_group_alive(process):
                _signal_recorder_process_group(process, signal.SIGKILL)
            # A process-lifetime catalog lock must not be released while a
            # recorder child can still mutate session files or SQLite state.
            try:
                process.wait(timeout=RECORD_PROCESS_TERMINATE_GRACE_S)
            except (OSError, subprocess.TimeoutExpired):
                pass

        group_deadline = time.monotonic() + RECORD_PROCESS_TERMINATE_GRACE_S
        while any(_recorder_process_group_alive(process) for _, process in processes):
            if time.monotonic() >= group_deadline:
                break
            time.sleep(0.05)

        thread_deadline = time.monotonic() + max(0.0, timeout_s)
        for thread in threads:
            thread.join(timeout=max(0.0, thread_deadline - time.monotonic()))

        live_process_groups = [
            (process_id, process)
            for process_id, process in processes
            if _recorder_process_group_alive(process)
        ]
        if live_process_groups and force_exit_on_timeout:
            print(
                "Lab Center is retaining the catalog lock until child process groups exit: "
                + ", ".join(process_id for process_id, _ in live_process_groups),
                file=sys.stderr,
                flush=True,
            )
            # Never release the catalog while a descendant that may not have
            # inherited the lock descriptor can still mutate session files.
            while live_process_groups:
                for _, process in live_process_groups:
                    _signal_recorder_process_group(process, signal.SIGKILL)
                time.sleep(0.1)
                live_process_groups = [
                    (process_id, process)
                    for process_id, process in live_process_groups
                    if _recorder_process_group_alive(process)
                ]
        unresponsive = [thread.name for thread in threads if thread.is_alive()]
        unresponsive.extend(
            f"child-process-group:{session_id}"
            for session_id, process in processes
            if _recorder_process_group_alive(process)
        )
        if unresponsive and force_exit_on_timeout:
            print(
                "Lab Center shutdown timed out; forcing backend exit while retaining the catalog lock: "
                + ", ".join(unresponsive),
                file=sys.stderr,
                flush=True,
            )
            # A process exit is the only safe bounded fallback for arbitrary
            # Python workers: it prevents them from outliving the catalog lock.
            os._exit(1)
        return unresponsive

    def _require_accepting_work(self) -> None:
        if self._shutting_down:
            raise RuntimeError("Lab Center shutdown is in progress; new work was not started.")

    def session_finalization_in_progress(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._finalizing_session_ids

    def _claim_session_finalization(self, session_id: str) -> bool:
        with self._lock:
            if session_id in self._finalizing_session_ids:
                return False
            self._finalizing_session_ids.add(session_id)
            return True

    def _release_session_finalization(self, session_id: str) -> None:
        with self._lock:
            self._finalizing_session_ids.discard(session_id)

    def _start_tracked_job_thread(
        self,
        target: Callable[..., None],
        args: tuple[Any, ...],
        *,
        name: str,
        job_id: str | None = None,
    ) -> None:
        def run_tracked() -> None:
            try:
                target(*args)
            finally:
                with self._lock:
                    self._job_threads.discard(threading.current_thread())
                    if job_id is not None:
                        self._active_job_ids.discard(job_id)

        thread = threading.Thread(target=run_tracked, daemon=False, name=name)
        with self._lock:
            self._require_accepting_work()
            if job_id is not None and job_id in self._active_job_ids:
                raise RuntimeError(f"Job is already running: {job_id}")
            self._job_threads.add(thread)
            if job_id is not None:
                self._active_job_ids.add(job_id)
            try:
                thread.start()
            except Exception:
                self._job_threads.discard(thread)
                if job_id is not None:
                    self._active_job_ids.discard(job_id)
                raise

    def analyze_night(self, night_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._require_accepting_work()
            night = self.store.get_logical_night(night_id)
            if night is None:
                raise KeyError(f"Unknown night: {night_id}")
            parts = night["part_session_ids"]
            if any(part in self._retry_events for part in parts):
                raise ValueError("End the night before running the full-night analysis.")
            if any(part.get("status") in ACTIVE_SESSION_STATES for part in night["part_summaries"]):
                raise ValueError("End the night before running the full-night analysis.")
            if any(part in self._finalizing_session_ids for part in parts):
                raise ValueError("Recorder artifacts are still being finalized. Try again shortly.")
            job_id = f"{night_id}:night-analysis"
            if job_id in self._active_job_ids:
                return {"job_id": job_id, "night_id": night_id, "status": "running"}
            part_jobs = [job for job in self.store.list_jobs() if job.get("session_id") in parts]
            if any(job.get("kind") == "analysis" and job.get("status") in {"queued", "running"} for job in part_jobs):
                raise ValueError("Wait for this night's current analysis to finish.")
            eeg = str(payload.get("eeg") or "auto")
            if eeg not in {"auto", "TP9", "AF7", "AF8", "TP10"}:
                raise ValueError("Choose a valid Muse EEG channel or auto.")
            self.store.upsert_job(job_id=job_id, session_id=night_id, kind="analysis", lane="analysis", title="Full-night analysis", status="queued", progress=0, message=f"Queued analysis of {len(parts)} recording parts", result={"night_id": night_id})
            self._start_tracked_job_thread(self._night_analysis_worker, (night_id, eeg, job_id), name=f"night-analysis-{night_id}", job_id=job_id)
            return {"job_id": job_id, "night_id": night_id, "status": "queued"}

    def _night_analysis_worker(self, night_id: str, eeg: str, job_id: str) -> None:
        def progress(completed: int, total: int, message: str) -> None:
            self.store.upsert_job(job_id=job_id, session_id=night_id, kind="analysis", lane="analysis", title="Full-night analysis", status="running", progress=completed / max(total, 1), message=message, result={"night_id": night_id})

        try:
            from .night_analysis import run_night_analysis

            progress(0, 1, "Recovering verified EEG from each recording part")
            result = run_night_analysis(self.store, night_id, eeg=eeg, on_progress=progress)
            for kind, path in result.get("outputs", {}).items():
                self.store.add_artifact(night_id, Artifact(kind, path, {"night_id": night_id, "analysis_scope": "night"}))
            outcome = str(result.get("status") or "failed")
            status = "done" if outcome in {"done", "partial"} else "failed"
            self.store.upsert_job(job_id=job_id, session_id=night_id, kind="analysis", lane="analysis", title="Full-night analysis", status=status, progress=1, message="Night report ready" if outcome == "done" else "Night report ready with analysis gaps" if outcome == "partial" else str(result.get("error") or "Night analysis failed"), result=_night_job_result(result), error=result.get("error"))
            self.hub.publish({"type": "analysis_status", "session_id": night_id, "status": status})
        except Exception as exc:
            self.store.upsert_job(job_id=job_id, session_id=night_id, kind="analysis", lane="analysis", title="Full-night analysis", status="failed", progress=1, message="Night analysis failed", error=str(exc))
            self.hub.publish({"type": "analysis_status", "session_id": night_id, "status": "failed", "error": str(exc)})

    def _schedule_night_analysis_after_stop(self, session_id: str) -> None:
        job_key = f"{session_id}:await-night-finalization"
        with self._lock:
            if self._shutting_down or job_key in self._active_job_ids:
                return

            def after_finalization() -> None:
                while not self._shutdown_event.wait(1.0):
                    night = next((night for night in self.store.list_logical_nights(limit=1_000_000) if session_id in night["part_session_ids"]), None)
                    if night is None:
                        return
                    with self._lock:
                        busy = any(part in self._processes or part in self._recorders or part in self._finalizing_session_ids for part in night["part_session_ids"])
                    if busy or any(part.get("status") in ACTIVE_SESSION_STATES for part in night["part_summaries"]):
                        continue
                    try:
                        self.analyze_night(str(night["id"]), {})
                    except Exception as exc:
                        self.store.upsert_job(job_id=f"{night['id']}:night-analysis", session_id=str(night["id"]), kind="analysis", lane="analysis", title="Full-night analysis", status="failed", progress=1, message="Automatic night analysis could not start", error=str(exc))
                    return

            self._start_tracked_job_thread(after_finalization, (), name=job_key, job_id=job_key)

    def _unique_session_id(self, label: str) -> str:
        for _ in range(20):
            suffix = uuid.uuid4().hex[:6]
            session_id = f"{local_session_stamp()}-{label}-{suffix}"
            if self.store.get_session(session_id) is None:
                return session_id
        return f"{local_session_stamp()}-{label}-{uuid.uuid4().hex}"

    def stop_session(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            stop_event = self._recorders.get(session_id)
            process = self._processes.get(session_id)
            root_session_id = self._process_roots.get(session_id, session_id)
            root_session_id = self._retry_session_roots.get(session_id, root_session_id)
            active_session_id = session_id
            if process is None:
                for candidate_id, candidate_process in self._processes.items():
                    candidate_root = self._process_roots.get(candidate_id, candidate_id)
                    if candidate_root == root_session_id:
                        active_session_id = candidate_id
                        process = candidate_process
                        break
            retry_event = self._retry_events.get(root_session_id)
        retry_cancelled = retry_event is not None
        if retry_event is not None:
            retry_event.set()
            self._finish_record_process_retry(
                root_session_id,
                status="cancelled",
                message="Reconnect wait cancelled by stop request",
            )
            if self._auto_analyze_enabled(root_session_id):
                self._schedule_night_analysis_after_stop(root_session_id)
            self.hub.publish(
                {
                    "type": "recording_status",
                    "session_id": root_session_id,
                    "status": "stopping",
                    "message": "Reconnect wait cancelled by stop request",
                }
            )
        if process is not None:
            self._mark_session_stopping(active_session_id)
            session_dir = self.store.base_dir / active_session_id
            self.store.upsert_job(
                job_id=f"{active_session_id}:record",
                session_id=active_session_id,
                kind="recording",
                lane="acquisition",
                title="Recording",
                status="running",
                progress=0.98,
                message="Stop requested; recorder subprocess finalizing",
                result=recording_job_result(
                    session_dir,
                    phase=SESSION_STATE_STOPPING,
                    stream_started=_record_process_stream_started(session_dir),
                    connected=_record_process_connected(session_dir),
                    latest_sample_count=_recording_sample_count_for_session(session_dir),
                ),
            )
            if process.poll() is None:
                if _signal_recorder_process_group(process, signal.SIGINT):
                    self._start_record_process_stop_escalator(active_session_id, process)
            self.hub.publish({"type": "recording_status", "session_id": active_session_id, "status": "stopping"})
            if self._auto_analyze_enabled(root_session_id):
                self._schedule_night_analysis_after_stop(root_session_id)
            return {"id": session_id, "session_id": session_id, "status": "stopping"}
        if retry_cancelled:
            return {
                "id": session_id,
                "session_id": session_id,
                "status": "stopping",
                "message": "Reconnect wait cancelled",
            }
        if stop_event is None:
            session = self.store.get_session(session_id)
            if session is None:
                raise KeyError(f"Unknown session: {session_id}")
            return {"id": session_id, "session_id": session_id, "status": session["status"], "message": "No active recorder for session"}
        self._mark_session_stopping(session_id)
        self.store.upsert_job(
            job_id=f"{session_id}:record",
            session_id=session_id,
            kind="recording",
            lane="acquisition",
            title="Recording",
            status="running",
            progress=0.98,
            message="Stop requested; finalizing artifacts",
            result=recording_job_result(
                self.store.base_dir / session_id,
                phase=SESSION_STATE_STOPPING,
                latest_sample_count=_recording_sample_count_for_session(self.store.base_dir / session_id),
            ),
        )
        stop_event.set()
        self.hub.publish({"type": "recording_status", "session_id": session_id, "status": "stopping"})
        if self._auto_analyze_enabled(session_id):
            self._schedule_night_analysis_after_stop(session_id)
        return {"id": session_id, "session_id": session_id, "status": "stopping"}

    def _mark_session_stopping(self, session_id: str) -> None:
        try:
            self.store.update_session(session_id, status=SESSION_STATE_STOPPING)
        except Exception:
            pass

    def _fail_active_recording_session(self, session_id: str, error: str) -> None:
        try:
            session = self.store.get_session(session_id)
        except Exception:
            return
        status = str((session or {}).get("status") or "").lower()
        if status in ACTIVE_SESSION_STATES:
            try:
                self.store.update_session(session_id, status="failed", stopped_at=utc_now_iso(), error=error)
            except Exception:
                pass

    def assemble_session(self, session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._require_accepting_work()
            return self._assemble_session(session_id, payload)

    def _assemble_session(self, session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        session = self.store.get_session(session_id)
        if session is None:
            raise KeyError(f"Unknown session: {session_id}")
        status = str(session.get("status") or "").lower()
        if status in ACTIVE_SESSION_STATES:
            raise ValueError(
                f"Session {session_id} is still {status}; stop recording before rebuilding artifacts."
            )
        if status not in TERMINAL_SESSION_STATES:
            raise ValueError(f"Session {session_id} is not in a terminal state and cannot be rebuilt.")
        try:
            session_dir = _validated_session_directory(
                Path(str(session.get("output_dir") or "")),
                self.store.base_dir,
            )
        except (OSError, ValueError) as exc:
            raise ValueError(f"Session {session_id} does not have a valid local data directory.") from exc
        if not _has_complete_default_eeg_segment(session_dir):
            raise ValueError(
                f"Session {session_id} has no complete durable EEG segments to rebuild."
            )
        job_id = f"{session_id}:assemble"
        if any(
            isinstance(job, dict)
            and job.get("id") == job_id
            and str(job.get("status") or "").lower() == "running"
            for job in session.get("jobs", [])
        ):
            raise ValueError(f"Artifact recovery is already running for session {session_id}.")
        if not self._claim_session_finalization(session_id):
            raise ValueError(f"Artifact finalization is already running for session {session_id}.")
        reason = str(payload.get("reason") or "Explicit post-capture artifact assembly requested from Lab Center.")
        try:
            self.store.upsert_job(
                job_id=job_id,
                session_id=session_id,
                kind="recording",
                lane="acquisition",
                title="Post-capture artifact assembly",
                status="running",
                progress=0.05,
                message="Queued post-capture artifact assembly",
            )
            self._start_tracked_job_thread(
                self._assemble_worker,
                (session_id, job_id, reason),
                name=f"assemble-{session_id}",
                job_id=job_id,
            )
        except Exception:
            self._release_session_finalization(session_id)
            raise
        return {"id": job_id, "job_id": job_id, "session_id": session_id, "status": "running"}

    def _assemble_worker(self, session_id: str, job_id: str, reason: str) -> None:
        try:
            self.store.upsert_job(
                job_id=job_id,
                session_id=session_id,
                kind="recording",
                lane="acquisition",
                title="Post-capture artifact assembly",
                status="running",
                progress=0.25,
                message="Assembling durable segment artifacts",
            )
            result = assemble_session_artifacts_from_segments(self.store, session_id, reason=reason)
            session = self.store.get_session(session_id) or {}
            status = str(session.get("status") or result.get("session_status") or "unknown")
            self.store.upsert_job(
                job_id=job_id,
                session_id=session_id,
                kind="recording",
                lane="acquisition",
                title="Post-capture artifact assembly",
                status="done",
                progress=1.0,
                message="Post-capture artifacts assembled from durable segments",
                result=result,
            )
            self.hub.publish(
                {
                    "type": "recording_status",
                    "session_id": session_id,
                    "status": status,
                    "message": "Post-capture artifacts assembled from durable segments",
                }
            )
        except Exception as exc:
            _append_session_metadata_error(self.store.base_dir / session_id, "post_capture_assembly", str(exc))
            self._fail_active_recording_session(session_id, str(exc))
            self.store.upsert_job(
                job_id=job_id,
                session_id=session_id,
                kind="recording",
                lane="acquisition",
                title="Post-capture artifact assembly",
                status="failed",
                progress=1.0,
                message="Post-capture artifact assembly failed",
                error=str(exc),
                result={"traceback": traceback.format_exc()},
            )
            self.hub.publish({"type": "recording_status", "session_id": session_id, "status": "failed", "error": str(exc)})
        finally:
            self._release_session_finalization(session_id)

    def _start_record_process(self, config: RecorderConfig, *, root_session_id: str | None = None) -> str:
        root_session_id = root_session_id or config.session_id
        session_dir = self.store.base_dir / config.session_id
        session_dir.mkdir(parents=True, exist_ok=True)
        log_file = session_dir / "record_worker.log"
        cmd = _record_process_command(config, self.store.base_dir)
        with self._lock:
            if self._shutting_down:
                raise RuntimeError("Lab Center shutdown is in progress; recorder process launch was cancelled.")
        self.store.upsert_job(
            job_id=f"{config.session_id}:record",
            session_id=None,
            kind="recording",
            lane="acquisition",
            title="Recording",
            status="running",
            progress=0.01,
            message="Recorder subprocess starting",
            result=recording_job_result(session_dir, phase="starting", stream_started=False),
        )
        process: subprocess.Popen[str] | None = None
        monitor_started = False
        try:
            with self._lock:
                if self._shutting_down:
                    raise RuntimeError("Lab Center shutdown is in progress; recorder process launch was cancelled.")
                child_env = os.environ.copy()
                if self._instance_lock_fd is not None:
                    child_env["MUSE_SLEEP_LAB_INSTANCE_LOCK_FD"] = str(self._instance_lock_fd)
                process = subprocess.Popen(
                    cmd,
                    cwd=Path(__file__).resolve().parents[1],
                    env=child_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    pass_fds=(self._instance_lock_fd,) if self._instance_lock_fd is not None else (),
                    start_new_session=True,
                )
                launched_at = utc_now_iso()
                self._processes[config.session_id] = process
                self._process_roots[config.session_id] = root_session_id
                self._restart_counts.setdefault(root_session_id, 0)
                thread = threading.Thread(
                    target=self._record_process_monitor,
                    args=(config, process, log_file),
                    daemon=False,
                    name=f"record-process-{config.session_id}",
                )
                watchdog = threading.Thread(
                    target=self._record_process_watchdog,
                    args=(config, process, log_file),
                    daemon=False,
                    name=f"record-watchdog-{config.session_id}",
                )
                self._threads[config.session_id] = thread
                self._watchdogs[config.session_id] = watchdog
                thread.start()
                monitor_started = True
                watchdog.start()
            return launched_at
        except Exception:
            process_group_stopped = process is None or _stop_recorder_process_group(process)
            with self._lock:
                if process_group_stopped:
                    if process is not None and self._processes.get(config.session_id) is process:
                        self._processes.pop(config.session_id, None)
                    self._process_roots.pop(config.session_id, None)
                    self._threads.pop(config.session_id, None)
                else:
                    # Preserve ownership of a surviving child group so shutdown
                    # cannot release the catalog lock underneath it.
                    self._shutting_down = True
                    self._shutdown_event.set()
                    if not monitor_started:
                        self._threads.pop(config.session_id, None)
                self._watchdogs.pop(config.session_id, None)
            if process_group_stopped and process is not None and process.stdout is not None and not monitor_started:
                process.stdout.close()
            raise

    def _record_process_monitor(self, config: RecorderConfig, process: subprocess.Popen[str], log_file: Path) -> None:
        last_line = ""
        try:
            with log_file.open("a", encoding="utf-8") as handle:
                handle.write(f"Command: {' '.join(_record_process_command(config, self.store.base_dir))}\n")
                if process.stdout is not None:
                    for line in process.stdout:
                        last_line = line.strip()
                        if last_line.startswith(LIVE_EVENT_PREFIX):
                            self._publish_subprocess_live_event(config, last_line)
                            continue
                        handle.write(line)
                        handle.flush()
                        if last_line:
                            progress_state = _record_process_progress_state(self.store.base_dir / config.session_id, log_file)
                            self.store.upsert_job(
                                job_id=f"{config.session_id}:record",
                                session_id=config.session_id if self.store.get_session(config.session_id) else None,
                                kind="recording",
                                lane="acquisition",
                                title="Recording",
                                status="running",
                                progress=0.1,
                                message=last_line[-180:],
                                result=recording_job_result(
                                    self.store.base_dir / config.session_id,
                                    phase=_recording_phase_from_progress_state(progress_state, last_line),
                                    stream_started=bool(progress_state.get("has_stream_started")),
                                    connected=bool(progress_state.get("has_connected_muse_device")),
                                ),
                            )
                returncode = process.wait()
            session = self.store.get_session(config.session_id)
            if session is not None:
                self.store.add_artifact(config.session_id, Artifact("record_worker_log", str(log_file)))
            if returncode == 0:
                session_status = str(session.get("status") if session else "").lower()
                metadata = _read_session_metadata(config.session_id, self.store.base_dir)
                files = _as_dict(metadata.get("files"))
                data_summary = _as_dict(metadata.get("data_summary"))
                if session_status == "failed" or "brainflow_eeg_csv" not in files:
                    error = (session or {}).get("error") or "Recorder subprocess finished without EEG samples."
                    self.store.upsert_job(
                        job_id=f"{config.session_id}:record",
                        session_id=config.session_id if session is not None else None,
                        kind="recording",
                        lane="acquisition",
                        title="Recording",
                        status="failed",
                        progress=1.0,
                        message=error,
                        error=error,
                        result={
                            **recording_job_result(
                                self.store.base_dir / config.session_id,
                                phase="failed",
                                files=files,
                                data_summary=data_summary,
                                stream_started=True,
                                latest_sample_count=_recording_sample_count_from_data_summary(data_summary),
                            ),
                            "log_file": str(log_file),
                        },
                    )
                    self.hub.publish({"type": "recording_status", "session_id": config.session_id, "status": "failed", "error": error})
                    return
                self.store.upsert_job(
                    job_id=f"{config.session_id}:record",
                    session_id=config.session_id,
                    kind="recording",
                    lane="acquisition",
                    title="Recording",
                    status="done",
                    progress=1.0,
                    message="Recording saved",
                    result={
                        **recording_job_result(
                            self.store.base_dir / config.session_id,
                            phase="finished",
                            files=files,
                            data_summary=data_summary,
                            stream_started=True,
                            latest_sample_count=_recording_sample_count_from_data_summary(data_summary),
                        ),
                        "log_file": str(log_file),
                    },
                )
                self.hub.publish({"type": "recording_status", "session_id": config.session_id, "status": "finished"})
                if self._auto_analyze_enabled(config.session_id):
                    self._schedule_night_analysis_after_stop(config.session_id)
                return
            existing_error = str((session or {}).get("error") or "")
            error = existing_error or f"Recorder subprocess exited with code {returncode}"
            metadata = _read_session_metadata(config.session_id, self.store.base_dir)
            session_status = str((session or {}).get("status") or "").lower()
            was_assembling = session_status == SESSION_STATE_ASSEMBLING
            if session_status not in {SESSION_STATE_STOPPING, SESSION_STATE_ASSEMBLING} and _is_recoverable_muse_connection_failure(
                config,
                error=error,
                metadata=metadata,
                log_file=log_file,
            ):
                self._fail_stalled_record_process(
                    config,
                    process,
                    error,
                    restart_allowed=True,
                    metadata_stage="muse_connection_retry",
                    child_returncode=returncode,
                    reconnect_wait=True,
                )
                return
            if _is_parent_recovery_requested(returncode, metadata):
                error = existing_error or _parent_recovery_error(metadata) or error
                self._fail_stalled_record_process(
                    config,
                    process,
                    error,
                    restart_allowed=True,
                    metadata_stage="parent_recovery_child_exit",
                    child_returncode=returncode,
                )
                return
            existing_job = next(
                (
                    job
                    for job in cast(list[dict[str, Any]], (session or {}).get("jobs") or [])
                    if job.get("id") == f"{config.session_id}:record"
                ),
                None,
            )
            if existing_error and existing_job and existing_job.get("status") == "failed":
                return
            if session is not None:
                self.store.update_session(config.session_id, status="failed", stopped_at=utc_now_iso(), error=error)
            if was_assembling:
                _append_session_metadata_error(
                    self.store.base_dir / config.session_id,
                    "record_process_assembly_exit",
                    error,
                )
            files = _as_dict(metadata.get("files"))
            data_summary = _as_dict(metadata.get("data_summary"))
            result = {
                **recording_job_result(
                    self.store.base_dir / config.session_id,
                    phase="failed",
                    files=files,
                    data_summary=data_summary,
                    stream_started=True,
                    latest_sample_count=_recording_sample_count_from_data_summary(data_summary),
                ),
                "log_file": str(log_file),
            }
            if was_assembling:
                result["repair_needed"] = True
                result["repair_reason"] = "Recorder exited during artifact assembly; run explicit post-capture repair from durable segments."
            self.store.upsert_job(
                job_id=f"{config.session_id}:record",
                session_id=config.session_id if session is not None else None,
                kind="recording",
                lane="acquisition",
                title="Recording",
                status="failed",
                progress=1.0,
                message=error,
                error=error,
                result=result,
            )
            self.hub.publish({"type": "recording_status", "session_id": config.session_id, "status": "failed", "error": error})
        except Exception as exc:
            monitor_traceback = traceback.format_exc()
            preserved_result: dict[str, Any] = {}
            try:
                session = self.store.get_session(config.session_id)
                existing_job = next(
                    (
                        job
                        for job in cast(list[dict[str, Any]], (session or {}).get("jobs") or [])
                        if job.get("id") == f"{config.session_id}:record"
                    ),
                    None,
                )
                if existing_job is not None and isinstance(existing_job.get("result"), dict):
                    preserved_result.update(cast(dict[str, Any], existing_job["result"]))
            except Exception:
                pass
            preserved_result["monitor_traceback"] = monitor_traceback
            self.store.upsert_job(
                job_id=f"{config.session_id}:record",
                session_id=config.session_id if self.store.get_session(config.session_id) else None,
                kind="recording",
                lane="acquisition",
                title="Recording",
                status="failed",
                progress=1.0,
                message="Recorder process monitor failed",
                error=str(exc),
                result=preserved_result,
            )
            self.hub.publish({"type": "recording_status", "session_id": config.session_id, "status": "failed", "error": str(exc)})
        finally:
            if process.stdout is not None:
                process.stdout.close()
            process_group_alive = _recorder_process_group_alive(process)
            with self._lock:
                if process_group_alive:
                    # A direct parent may have exited while a scoring or capture
                    # descendant remains. Restore/retain ownership and fail closed
                    # so shutdown keeps the catalog lock until the group is gone.
                    self._processes[config.session_id] = process
                    self._process_roots.setdefault(config.session_id, config.session_id)
                    self._shutting_down = True
                    self._shutdown_event.set()
                elif self._processes.get(config.session_id) is process:
                    self._processes.pop(config.session_id, None)
                    self._process_roots.pop(config.session_id, None)
                self._threads.pop(config.session_id, None)

    def _record_process_watchdog(self, config: RecorderConfig, process: subprocess.Popen[str], log_file: Path) -> None:
        session_dir = self.store.base_dir / config.session_id
        progress_reader = RecorderProgressReader(session_dir, log_file)
        started_monotonic = time.monotonic()
        startup_phase_monotonic: dict[str, float] = {}
        assembly_started_monotonic: float | None = None
        last_progress_monotonic = started_monotonic
        last_default_signature = progress_reader.read().get("default_signature")
        try:
            while process.poll() is None:
                time.sleep(RECORD_PROCESS_WATCHDOG_INTERVAL_S)
                try:
                    session = self.store.get_session(config.session_id)
                except Exception:
                    return
                status = str((session or {}).get("status") or "").lower()
                if status == SESSION_STATE_ASSEMBLING:
                    heartbeat = _assembly_heartbeat_state(session_dir)
                    if assembly_started_monotonic is None:
                        assembly_started_monotonic = now = time.monotonic()
                    else:
                        now = time.monotonic()
                    assembly_elapsed_s = now - assembly_started_monotonic
                    stale_elapsed_s = _float_value(heartbeat.get("stale_elapsed_s"), None)
                    timeout_elapsed_s = stale_elapsed_s if stale_elapsed_s is not None else assembly_elapsed_s
                    if timeout_elapsed_s < RECORD_PROCESS_ASSEMBLY_TIMEOUT_S:
                        continue
                    reason = (
                        f"Recorder subprocess assembly heartbeat stalled for {timeout_elapsed_s:.0f}s; "
                        "terminating hung artifact finalization."
                    )
                    timing = {
                        "watchdog_elapsed_s": round(now - started_monotonic, 3),
                        "assembly_elapsed_s": round(assembly_elapsed_s, 3),
                        "assembly_heartbeat_stale_s": round(timeout_elapsed_s, 3),
                        "assembly_heartbeat_stage": heartbeat.get("stage"),
                        "assembly_timeout_s": RECORD_PROCESS_ASSEMBLY_TIMEOUT_S,
                        "watchdog_interval_s": RECORD_PROCESS_WATCHDOG_INTERVAL_S,
                        "startup_phase": SESSION_STATE_ASSEMBLING,
                    }
                    self._fail_stalled_record_process(
                        config,
                        process,
                        reason,
                        restart_allowed=False,
                        metadata_stage="record_process_assembly_watchdog",
                        timing=timing,
                        finalize_partial=False,
                    )
                    return
                if status and status not in ACTIVE_SESSION_STATES:
                    return
                now = time.monotonic()
                state = progress_reader.read()
                default_signature = state.get("default_signature")
                if default_signature != last_default_signature:
                    last_default_signature = default_signature
                    if bool(state.get("has_default_segments")):
                        last_progress_monotonic = now
                startup_reference_monotonic = started_monotonic
                startup_timeout_s = max(RECORD_PROCESS_STARTUP_TIMEOUT_S, float(config.timeout_s or 15.0) + 5.0)
                startup_phase = "pre_discovery"
                if bool(state.get("has_stream_started")) and not bool(state.get("has_default_segments")):
                    startup_reference_monotonic = startup_phase_monotonic.setdefault("stream_started_no_default_eeg", now)
                    startup_timeout_s = RECORD_PROCESS_STARTUP_TIMEOUT_S
                    startup_phase = "stream_started_no_default_eeg"
                elif bool(state.get("has_connected_muse_device")) and not bool(state.get("has_default_segments")):
                    startup_reference_monotonic = startup_phase_monotonic.setdefault("connected_no_stream", now)
                    startup_timeout_s = RECORD_PROCESS_STARTUP_TIMEOUT_S
                    startup_phase = "connected_no_stream"
                elif bool(state.get("has_found_muse_device")) and not bool(state.get("has_default_segments")):
                    startup_reference_monotonic = startup_phase_monotonic.setdefault("found_device_no_stream", now)
                    startup_timeout_s = RECORD_PROCESS_STARTUP_TIMEOUT_S
                    startup_phase = "found_device_no_stream"
                reason = _record_process_stall_reason(
                    state=state,
                    started_monotonic=startup_reference_monotonic,
                    last_progress_monotonic=last_progress_monotonic,
                    now_monotonic=now,
                    startup_timeout_s=startup_timeout_s,
                    timeout_s=RECORD_PROCESS_STALL_TIMEOUT_S,
                )
                if reason:
                    timing = {
                        "watchdog_elapsed_s": round(now - started_monotonic, 3),
                        "startup_phase_elapsed_s": round(now - startup_reference_monotonic, 3),
                        "seconds_since_last_default_progress": round(now - last_progress_monotonic, 3),
                        "startup_phase": startup_phase,
                        "startup_timeout_s": startup_timeout_s,
                        "stall_timeout_s": RECORD_PROCESS_STALL_TIMEOUT_S,
                        "watchdog_interval_s": RECORD_PROCESS_WATCHDOG_INTERVAL_S,
                        "progress_source": state.get("source"),
                        "has_default_segments": bool(state.get("has_default_segments")),
                        "has_stream_started": bool(state.get("has_stream_started")),
                        "has_connected_muse_device": bool(state.get("has_connected_muse_device")),
                    }
                    self._fail_stalled_record_process(
                        config,
                        process,
                        reason,
                        restart_allowed=True,
                        timing=timing,
                    )
                    return
        finally:
            with self._lock:
                self._watchdogs.pop(config.session_id, None)

    def _fail_stalled_record_process(
        self,
        config: RecorderConfig,
        process: subprocess.Popen[str],
        reason: str,
        *,
        restart_allowed: bool = False,
        metadata_stage: str = "record_process_watchdog",
        child_returncode: int | None = None,
        timing: dict[str, Any] | None = None,
        finalize_partial: bool = True,
        reconnect_wait: bool = False,
    ) -> None:
        claimed_finalization = self._claim_session_finalization(config.session_id)
        try:
            self._fail_stalled_record_process_impl(
                config,
                process,
                reason,
                restart_allowed=restart_allowed,
                metadata_stage=metadata_stage,
                child_returncode=child_returncode,
                timing=timing,
                finalize_partial=finalize_partial and claimed_finalization,
                reconnect_wait=reconnect_wait,
            )
        finally:
            if claimed_finalization:
                self._release_session_finalization(config.session_id)

    def _fail_stalled_record_process_impl(
        self,
        config: RecorderConfig,
        process: subprocess.Popen[str],
        reason: str,
        *,
        restart_allowed: bool = False,
        metadata_stage: str = "record_process_watchdog",
        child_returncode: int | None = None,
        timing: dict[str, Any] | None = None,
        finalize_partial: bool = True,
        reconnect_wait: bool = False,
    ) -> None:
        failure_handling_started_monotonic = time.monotonic()
        process_key = (config.session_id, id(process))
        with self._lock:
            if process_key in self._handled_processes:
                return
            self._handled_processes.add(process_key)
        session_dir = self.store.base_dir / config.session_id
        _append_session_metadata_error(session_dir, metadata_stage, reason)
        stopped_at = utc_now_iso()
        metadata = _read_session_metadata(config.session_id, self.store.base_dir)
        failure_timing = _recording_part_failure_timing(metadata, stopped_at, timing)
        self.store.update_session(config.session_id, status="failed", stopped_at=stopped_at, error=reason)
        process_group_stopped = _stop_recorder_process_group(process)
        if not process_group_stopped:
            restart_allowed = False
            finalize_partial = False
            _append_session_metadata_error(
                session_dir,
                "record_process_group_cleanup",
                "Automatic restart and partial assembly suppressed because the previous recorder process group is still alive.",
            )
        result: dict[str, Any] = {"log_file": str(session_dir / "record_worker.log")}
        if child_returncode is not None:
            result["child_returncode"] = child_returncode
        if failure_timing:
            result["timing"] = failure_timing
        progress_state = _record_process_progress_state(session_dir, session_dir / "record_worker.log")
        restart_config = self._restart_config_after_stall(
            config,
            restart_allowed=restart_allowed,
            enforce_restart_limit=False,
        )
        if restart_config is not None:
            result["restarted_as"] = restart_config.session_id
            root_session_id = self._root_session_id(config.session_id)
            if reconnect_wait:
                retry = self._schedule_record_process_retry(
                    restart_config,
                    root_session_id=root_session_id,
                    reason=reason,
                )
                if retry is None:
                    result.pop("restarted_as", None)
                    restart_config = None
                else:
                    result["reconnect"] = retry
                    result["retry"] = retry
            else:
                self.hub.publish(
                    {
                        "type": "recording_status",
                        "session_id": restart_config.session_id,
                        "status": "starting",
                        "message": f"Restarting capture after stalled part {config.session_id}",
                    }
                )
                try:
                    launched_at = self._start_record_process(restart_config, root_session_id=root_session_id)
                    if not isinstance(launched_at, str):
                        launched_at = utc_now_iso()
                    launched_dt = _parse_iso_datetime(launched_at)
                    stopped_dt = _parse_iso_datetime(stopped_at)
                    if launched_dt is not None and stopped_dt is not None:
                        failure_timing["failure_to_replacement_launch_s"] = round(
                            max(0.0, (launched_dt - stopped_dt).total_seconds()),
                            3,
                        )
                    else:
                        failure_timing["failure_to_replacement_launch_s"] = round(
                            time.monotonic() - failure_handling_started_monotonic,
                            3,
                        )
                    failure_timing["replacement_launched_at"] = launched_at
                    result["timing"] = failure_timing
                except Exception as exc:
                    restart_launch_error = f"Unable to launch replacement recorder process: {exc}"
                    _append_session_metadata_error(session_dir, "record_process_restart_launch", restart_launch_error)
                    result["restart_launch_error"] = restart_launch_error
                    result.pop("restarted_as", None)
                    restart_config = None
        chain_event: dict[str, Any] = {
            "event": "recording_part_failed",
            "session_id": config.session_id,
            "root_session_id": self._root_session_id(config.session_id),
            "reason": reason,
            "metadata_stage": metadata_stage,
            "restart_allowed": restart_allowed,
            "restarted_as": restart_config.session_id if restart_config is not None else None,
        }
        if not finalize_partial:
            chain_event["repair_needed"] = True
        if child_returncode is not None:
            chain_event["child_returncode"] = child_returncode
        if failure_timing:
            chain_event["timing"] = failure_timing
        if _append_capture_chain_event(session_dir, chain_event):
            result["capture_chain_file"] = str(session_dir / "capture_chain.jsonl")
        else:
            result["capture_chain_error"] = "Unable to persist capture-chain evidence."
            _append_session_metadata_error(session_dir, "capture_chain_write", result["capture_chain_error"])
        if restart_config is not None:
            result = {
                **recording_job_result(
                    session_dir,
                    phase="failed",
                    files=_as_dict(metadata.get("files")),
                    data_summary=_as_dict(metadata.get("data_summary")),
                    capture_summary=_as_dict(metadata.get("capture_summary")),
                    stream_started=bool(progress_state.get("has_stream_started")),
                    connected=bool(progress_state.get("has_connected_muse_device")),
                ),
                **result,
            }
            self.store.upsert_job(
                job_id=f"{config.session_id}:record",
                session_id=config.session_id if self.store.get_session(config.session_id) else None,
                kind="recording",
                lane="acquisition",
                title="Recording",
                status="failed",
                progress=1.0,
                message=f"Replacement {restart_config.session_id} launched; finalizing failed part",
                error=reason,
                result=result,
            )
        if finalize_partial:
            try:
                partial = finalize_partial_recording_from_segments(config, self.store, session_dir, error=reason)
            except Exception as exc:
                finalization_error = f"Failed-part artifact assembly failed after replacement launch: {exc}"
                _append_session_metadata_error(session_dir, "failed_part_finalization", finalization_error)
                result["partial_finalization_error"] = finalization_error
                partial = {
                    "files": _as_dict(metadata.get("files")),
                    "data_summary": _as_dict(metadata.get("data_summary")),
                    "capture_summary": _as_dict(metadata.get("capture_summary")),
                    "repair_needed": True,
                    "repair_reason": "Failed-part artifact assembly failed; durable segments remain available for explicit repair.",
                }
        else:
            partial = {
                "files": _as_dict(metadata.get("files")),
                "data_summary": _as_dict(metadata.get("data_summary")),
                "capture_summary": _as_dict(metadata.get("capture_summary")),
                "repair_needed": True,
                "repair_reason": (
                    "Recorder process group remained active; durable segments were left untouched for explicit repair."
                    if not process_group_stopped
                    else "Artifact assembly was already wedged; durable segments were preserved for explicit repair."
                ),
            }
        result.update(partial)
        result.update(
            recording_job_result(
                session_dir,
                phase="failed",
                files=_as_dict(partial.get("files")),
                data_summary=_as_dict(partial.get("data_summary")),
                capture_summary=_as_dict(partial.get("capture_summary")),
                stream_started=bool(progress_state.get("has_stream_started")),
                connected=bool(progress_state.get("has_connected_muse_device")),
                latest_sample_count=_recording_sample_count_from_data_summary(_as_dict(partial.get("data_summary"))),
            )
        )
        self.store.upsert_job(
            job_id=f"{config.session_id}:record",
            session_id=config.session_id if self.store.get_session(config.session_id) else None,
            kind="recording",
            lane="acquisition",
            title="Recording",
            status="failed",
            progress=1.0,
            message=(
                f"Recording part stalled; restarted as {restart_config.session_id}"
                if restart_config is not None
                else (
                    "Recording failed; durable segments preserved for explicit repair"
                    if partial.get("repair_needed")
                    else ("Recording failed; partial artifacts assembled" if partial.get("files") else reason)
                )
            ),
            error=reason,
            result=result,
        )
        failed_event: dict[str, Any] = {"type": "recording_status", "session_id": config.session_id, "status": "failed", "error": reason}
        if restart_config is not None:
            failed_event["restarted_as"] = restart_config.session_id
            failed_event["restartedAs"] = restart_config.session_id
        if failure_timing:
            failed_event["timing"] = failure_timing
        self.hub.publish(failed_event)

    def _start_record_process_stop_escalator(self, session_id: str, process: subprocess.Popen[str]) -> None:
        with self._lock:
            if self._shutting_down or session_id in self._stop_threads:
                return
            thread = threading.Thread(
                target=self._record_process_stop_escalator,
                args=(session_id, process),
                daemon=False,
                name=f"record-stop-{session_id}",
            )
            self._stop_threads[session_id] = thread
            thread.start()

    def _record_process_stop_escalator(self, session_id: str, process: subprocess.Popen[str]) -> None:
        try:
            try:
                process.wait(timeout=RECORD_PROCESS_STOP_GRACE_S)
                return
            except subprocess.TimeoutExpired:
                pass
            session = self.store.get_session(session_id)
            if session is not None and str(session.get("status") or "").lower() == SESSION_STATE_ASSEMBLING:
                return
            if session is not None and str(session.get("status") or "").lower() not in ACTIVE_SESSION_STATES:
                return
            reason = (
                f"Stop requested, but recorder subprocess did not exit within {RECORD_PROCESS_STOP_GRACE_S:g}s; "
                "terminating hung BrainFlow capture."
            )
            config = RecorderConfig(
                session_id=session_id,
                label=str((session or {}).get("label") or "sleep"),
                board=str((session or {}).get("board") or "muse-s"),
                output_dir=self.store.base_dir,
                run_until_stopped=True,
                preset=(str((session or {}).get("preset")) if (session or {}).get("preset") else None),
            )
            self._fail_stalled_record_process(config, process, reason, restart_allowed=False)
        finally:
            with self._lock:
                self._stop_threads.pop(session_id, None)

    def _auto_analyze_enabled(self, session_id: str) -> bool:
        with self._lock:
            root_session_id = self._process_roots.get(session_id, session_id)
            return bool(self._auto_analyze_intents.get(root_session_id, False))

    def _schedule_record_process_retry(
        self,
        config: RecorderConfig,
        *,
        root_session_id: str,
        reason: str,
    ) -> dict[str, Any] | None:
        """Queue one reconnect attempt and keep retrying after failed attempts.

        The retry worker owns the gap between recorder processes. A retry is
        deliberately a new recording part so every failed startup remains
        inspectable, while the root session's start time and safety cap remain
        the only duration budget.
        """
        with self._lock:
            if self._shutting_down:
                return None
            existing = self._retry_events.get(root_session_id)
            if existing is not None:
                return {
                    "root_session_id": root_session_id,
                    "retry_count": self._retry_counts.get(root_session_id, 0),
                    "pending": True,
                    "reason": reason,
                }
            retry_event = threading.Event()
            retry_count = self._retry_counts.get(root_session_id, 0) + 1
            self._retry_counts[root_session_id] = retry_count
            self._retry_events[root_session_id] = retry_event
            self._retry_session_roots[config.session_id] = root_session_id
            delay_s = min(
                RECORD_PROCESS_RECONNECT_MAX_DELAY_S,
                RECORD_PROCESS_RECONNECT_INITIAL_DELAY_S * (2 ** min(max(0, retry_count - 1), 10)),
            )
            thread = threading.Thread(
                target=self._record_process_retry_worker,
                args=(config, root_session_id, retry_event, delay_s, reason),
                daemon=False,
                name=f"record-reconnect-{root_session_id}",
            )
            self._retry_threads[root_session_id] = thread
            # Persist and publish the pending state before starting a zero-delay
            # worker. Otherwise a fast safety-cap check can write ``failed``
            # first, after which this method would overwrite it with stale
            # ``running`` state.
            retry_at = time.time() + delay_s
            next_retry_at = datetime.fromtimestamp(retry_at, tz=timezone.utc).isoformat()
            retry = {
                "root_session_id": root_session_id,
                "retry_count": retry_count,
                "retry_delay_s": round(delay_s, 3),
                "next_retry_at": next_retry_at,
                "pending": True,
                "reason": reason,
            }
            self._write_record_process_retry_job(root_session_id, retry, status="running")
            self.hub.publish(
                {
                    "type": "recording_status",
                    "session_id": root_session_id,
                    "status": "retry_wait",
                    "message": f"Muse unavailable; retrying in {delay_s:.0f}s",
                    "retry": retry,
                }
            )
            thread.start()
            return retry

    def _record_process_retry_worker(
        self,
        config: RecorderConfig,
        root_session_id: str,
        retry_event: threading.Event,
        delay_s: float,
        reason: str,
    ) -> None:
        try:
            if retry_event.wait(max(0.0, delay_s)):
                self._finish_record_process_retry(
                    root_session_id,
                    status="cancelled",
                    message="Reconnect wait cancelled",
                    reason=reason,
                )
                return
            remaining_s = self._remaining_recording_seconds(root_session_id, config)
            if remaining_s is not None and remaining_s < RECORD_PROCESS_RESTART_MIN_REMAINING_S:
                self._finish_record_process_retry(
                    root_session_id,
                    status="failed",
                    message="Reconnect retry stopped at the root recording safety cap",
                    reason="Root recording safety cap no longer leaves enough time for a reconnect attempt.",
                )
                return
            while True:
                remaining_s = self._remaining_recording_seconds(root_session_id, config)
                if remaining_s is not None and remaining_s < RECORD_PROCESS_RESTART_MIN_REMAINING_S:
                    self._finish_record_process_retry(
                        root_session_id,
                        status="failed",
                        message="Reconnect retry stopped at the root recording safety cap",
                        reason="Root recording safety cap expired while waiting for the previous child to exit.",
                    )
                    return
                with self._lock:
                    if (
                        self._retry_events.get(root_session_id) is not retry_event
                        or retry_event.is_set()
                        or self._shutting_down
                    ):
                        return
                    child_alive = any(
                        root == root_session_id and _recorder_process_group_alive(process)
                        for session_id, process in self._processes.items()
                        for root in (self._process_roots.get(session_id, session_id),)
                    )
                # The old child must be gone before a replacement can be
                # launched. If a monitor is still cleaning it up, leave the
                # event owned by this worker and wait without holding the
                # runtime lock so Stop can cancel promptly.
                if not child_alive:
                    break
                if retry_event.wait(RECORD_PROCESS_WATCHDOG_INTERVAL_S):
                    return
            # The old child may have taken long enough to cross the root
            # safety cap while cleanup was in progress. Recompute immediately
            # before launch so the retry cannot extend the logical night.
            remaining_s = self._remaining_recording_seconds(root_session_id, config)
            if remaining_s is not None and remaining_s < RECORD_PROCESS_RESTART_MIN_REMAINING_S:
                self._finish_record_process_retry(
                    root_session_id,
                    status="failed",
                    message="Reconnect retry stopped at the root recording safety cap",
                    reason="Root recording safety cap expired while waiting for the previous child to exit.",
                )
                return
            launch_config = replace(config, safety_cap_s=remaining_s) if remaining_s is not None else config
            with self._lock:
                if (
                    self._retry_events.get(root_session_id) is not retry_event
                    or retry_event.is_set()
                    or self._shutting_down
                ):
                    return
                self._start_record_process(launch_config, root_session_id=root_session_id)
                self._write_record_process_retry_job(
                    root_session_id,
                    {
                        "root_session_id": root_session_id,
                        "retry_count": self._retry_counts.get(root_session_id, 0),
                        "pending": False,
                        "restarted_as": launch_config.session_id,
                        "reason": reason,
                    },
                    status="done",
                    message=f"Reconnect attempt launched as {launch_config.session_id}",
                )
                self.hub.publish(
                    {
                        "type": "recording_status",
                        "session_id": root_session_id,
                        "status": "starting",
                        "message": f"Reconnect attempt launched as {launch_config.session_id}",
                        "restarted_as": launch_config.session_id,
                    }
                )
                # Release the retry ownership before the child can fail and
                # its monitor can schedule the next backoff interval.
                self._retry_events.pop(root_session_id, None)
                self._retry_threads.pop(root_session_id, None)
        except Exception as exc:
            _append_session_metadata_error(
                self.store.base_dir / root_session_id,
                "record_process_retry_launch",
                str(exc),
            )
            self._finish_record_process_retry(
                root_session_id,
                status="failed",
                message="Reconnect attempt could not be launched",
                reason=str(exc),
            )
        finally:
            with self._lock:
                if self._retry_events.get(root_session_id) is retry_event:
                    self._retry_events.pop(root_session_id, None)
                if self._retry_threads.get(root_session_id) is threading.current_thread():
                    self._retry_threads.pop(root_session_id, None)

    def _write_record_process_retry_job(
        self,
        root_session_id: str,
        retry: dict[str, Any],
        *,
        status: str,
        message: str | None = None,
        reason: str | None = None,
    ) -> None:
        session_dir = self.store.base_dir / root_session_id
        result = recording_job_result(session_dir, phase="retry_wait" if status == "running" else "retry")
        result["reconnect"] = dict(retry)
        result["retry"] = dict(retry)
        self.store.upsert_job(
            job_id=f"{root_session_id}:reconnect",
            session_id=root_session_id,
            kind="recording",
            lane="acquisition",
            title="Muse reconnect",
            status=status,
            progress=0.0 if status == "running" else 1.0,
            message=message or (f"Muse unavailable; retrying in {retry.get('retry_delay_s', 0):g}s" if status == "running" else "Reconnect wait finished"),
            result=result,
            error=reason,
        )

    def _finish_record_process_retry(
        self,
        root_session_id: str,
        *,
        status: str,
        message: str,
        reason: str | None = None,
    ) -> None:
        with self._lock:
            retry_count = self._retry_counts.get(root_session_id, 0)
            retry_event = self._retry_events.get(root_session_id)
            if retry_event is not None:
                retry_event.set()
        retry = {
            "root_session_id": root_session_id,
            "retry_count": retry_count,
            "pending": False,
            "cancelled": status == "cancelled",
        }
        self._write_record_process_retry_job(
            root_session_id,
            retry,
            status=status,
            message=message,
            reason=reason,
        )
        self.hub.publish(
            {
                "type": "recording_status",
                "session_id": root_session_id,
                "status": "stopping" if status == "cancelled" else "failed" if status == "failed" else "finished",
                "message": message,
            }
        )

    def _restart_config_after_stall(
        self,
        config: RecorderConfig,
        *,
        restart_allowed: bool,
        enforce_restart_limit: bool = True,
    ) -> RecorderConfig | None:
        if not restart_allowed:
            return None
        root_session_id = self._root_session_id(config.session_id)
        remaining_s = self._remaining_recording_seconds(root_session_id, config)
        if remaining_s is not None and remaining_s < RECORD_PROCESS_RESTART_MIN_REMAINING_S:
            return None
        new_session_id = self._unique_session_id(config.label)
        new_safety_cap_s = max(RECORD_PROCESS_RESTART_MIN_REMAINING_S, remaining_s) if remaining_s is not None else config.safety_cap_s
        with self._lock:
            if self._shutting_down:
                return None
            restart_count = self._restart_counts.get(root_session_id, 0)
            if enforce_restart_limit and restart_count >= RECORD_PROCESS_MAX_RESTARTS:
                return None
            self._restart_counts[root_session_id] = restart_count + 1
        return replace(config, session_id=new_session_id, safety_cap_s=new_safety_cap_s)

    def _root_session_id(self, session_id: str) -> str:
        with self._lock:
            return self._process_roots.get(
                session_id,
                self._retry_session_roots.get(session_id, session_id),
            )

    def _remaining_recording_seconds(self, root_session_id: str, config: RecorderConfig) -> float | None:
        session = self.store.get_session(root_session_id)
        requested = _float_value((session or {}).get("requested_duration_s"), recording_safety_cap_s(config))
        started_at = str((session or {}).get("started_at") or "")
        started = _parse_iso_datetime(started_at)
        if requested is None or started is None:
            return None
        elapsed = max(0.0, datetime.now(started.tzinfo).timestamp() - started.timestamp())
        return max(0.0, requested - elapsed)

    def _publish_subprocess_live_event(self, config: RecorderConfig, line: str) -> None:
        try:
            event = json.loads(line[len(LIVE_EVENT_PREFIX) :])
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return
        self.hub.publish(event)
        elapsed = float(event.get("elapsed_s") or 0)
        safety_cap_s = recording_safety_cap_s(config)
        sample_count = int(event.get("sample_count") or 0)
        self.store.upsert_job(
            job_id=f"{config.session_id}:record",
            session_id=config.session_id if self.store.get_session(config.session_id) else None,
            kind="recording",
            lane="acquisition",
            title="Recording",
            status="running",
            progress=_recording_progress(elapsed, safety_cap_s),
            message=f"Recording {int(elapsed)}s, {sample_count} live samples",
            result=recording_job_result(
                self.store.base_dir / config.session_id,
                phase="recording",
                stream_started=True,
                connected=True,
                latest_sample_count=sample_count,
                last_sample_elapsed_s=elapsed,
            ),
        )

    def _record_worker(self, config: RecorderConfig, stop_event: threading.Event) -> None:
        try:
            record_session(config, self.store, stop_event, self.hub.publish)
        except Exception as exc:
            self._fail_active_recording_session(config.session_id, str(exc))
            self.store.upsert_job(
                job_id=f"{config.session_id}:record",
                session_id=config.session_id,
                kind="recording",
                lane="acquisition",
                title="Recording",
                status="failed",
                progress=1.0,
                message="Recording crashed",
                error=str(exc),
                result={"traceback": traceback.format_exc()},
            )
            self.hub.publish({"type": "recording_status", "session_id": config.session_id, "status": "failed", "error": str(exc)})
        finally:
            with self._lock:
                self._recorders.pop(config.session_id, None)
                self._threads.pop(config.session_id, None)

class LabRequestHandler(BaseHTTPRequestHandler):
    server_version = "MuseSleepLab/0.1"

    @property
    def runtime(self) -> LabRuntime:
        return cast(LabHTTPServer, self.server).runtime

    @property
    def store(self) -> LabStore:
        return cast(LabHTTPServer, self.server).store

    @property
    def hub(self) -> LiveHub:
        return cast(LabHTTPServer, self.server).hub

    def do_OPTIONS(self) -> None:
        if not self._validate_request(require_token=False):
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self._cors_headers()
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if not self._validate_request(require_token=self._requires_local_token(path)):
            return
        try:
            if path == "/ws/live":
                self._handle_websocket()
            elif path == "/api/preflight":
                preflight = build_preflight_report()
                preflight["data"] = {"recordings_root": str(self.store.base_dir.resolve())}
                self._json({"preflight": preflight})
            elif path == "/api/sessions":
                payload = self.store.list_sessions_with_logical_nights()
                self._json(
                    {
                        "sessions": [self._project_session_summary(session) for session in payload["sessions"]],
                        "nights": [self._project_night_summary(night) for night in payload["nights"]],
                    }
                )
            elif path == "/api/nights":
                self._json({"nights": [self._project_night_summary(night) for night in self.store.list_logical_nights()]})
            elif path.startswith("/api/nights/") and path.endswith("/report"):
                night_id = unquote(path.split("/")[3])
                self._serve_night_report(night_id)
            elif path.startswith("/api/nights/") and path.endswith("/summary"):
                night_id = unquote(path.split("/")[3])
                self._serve_night_results_summary(night_id)
            elif path.startswith("/api/nights/") and path.endswith("/epoch-review"):
                night_id = unquote(path.split("/")[3])
                self._serve_night_epoch_review(night_id, parse_qs(parsed.query))
            elif path.startswith("/api/sessions/") and "/artifacts/" in path and path.endswith("/download"):
                parts = path.split("/")
                try:
                    session_id = unquote(parts[3])
                    artifact_id = int(unquote(parts[5])) if len(parts) == 7 else -1
                except (IndexError, ValueError):
                    session_id, artifact_id = "", -1
                self._serve_catalog_artifact(session_id, artifact_id)
            elif path.startswith("/api/sessions/"):
                session_id = unquote(path.split("/")[3])
                session = self.store.get_session(session_id)
                if session is None:
                    self._json_error(HTTPStatus.NOT_FOUND, f"Unknown session: {session_id}")
                else:
                    self._json({"session": self._project_session(session)})
            elif path == "/api/jobs":
                self._json({"jobs": [self._project_job(job) for job in self.store.list_jobs()]})
            elif path.startswith("/recordings/"):
                self._json_error(HTTPStatus.NOT_FOUND, "Recording artifact route not found")
            else:
                self._serve_static(path)
        except KeyError as exc:
            self._json_error(HTTPStatus.NOT_FOUND, str(exc))
        except ValueError as exc:
            self._json_error(HTTPStatus.BAD_REQUEST, str(exc))
        except Exception as exc:
            self._json_error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        if not self._validate_request(require_token=True):
            return
        try:
            payload = self._read_json_body()
        except RequestBodyTooLarge as exc:
            self._json_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(exc))
            return
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._json_error(HTTPStatus.BAD_REQUEST, f"Invalid JSON request body: {exc}")
            return
        try:
            if path == "/api/shutdown":
                self._json({"status": "stopping"}, status=HTTPStatus.ACCEPTED)
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            elif path == "/api/sessions/start":
                self._json(self.runtime.start_session(payload), status=HTTPStatus.ACCEPTED)
            elif path.startswith("/api/nights/") and path.endswith("/analyze"):
                night_id = unquote(path.split("/")[3])
                self._json(self.runtime.analyze_night(night_id, payload), status=HTTPStatus.ACCEPTED)
            elif path.startswith("/api/nights/") and path.endswith("/merge"):
                night_id = unquote(path.split("/")[3])
                others = payload.get("night_ids")
                if not isinstance(others, list) or any(not isinstance(item, str) for item in others):
                    raise ValueError("night_ids must be a list of night identifiers.")
                with self.runtime._lock:
                    affected = set([night_id, *others])
                    part_ids = {part_id for night in self.store.list_logical_nights(limit=1_000_000) if night["id"] in affected for part_id in night["part_session_ids"]}
                    if any(job.get("session_id") in part_ids and job.get("kind") == "analysis" and job.get("status") in {"queued", "running"} for job in self.store.list_jobs()):
                        raise ValueError("Wait for analysis to finish before combining nights.")
                    night = self.store.merge_logical_nights(night_id, others)
                self._json({"night": self._project_night_summary(night)})
            elif path.startswith("/api/nights/") and path.endswith("/review-notes"):
                night_id = unquote(path.split("/")[3])
                night_dir = self._analyzed_night_directory(night_id)
                if night_dir is not None:
                    self._json({"annotations": save_note(night_dir, payload)})
            elif path.startswith("/api/sessions/") and path.endswith("/stop"):
                session_id = unquote(path.split("/")[3])
                self._json(self.runtime.stop_session(session_id), status=HTTPStatus.ACCEPTED)
            elif path.startswith("/api/sessions/") and path.endswith("/assemble"):
                session_id = unquote(path.split("/")[3])
                self._json(self.runtime.assemble_session(session_id, payload), status=HTTPStatus.ACCEPTED)
            else:
                self._json_error(HTTPStatus.NOT_FOUND, f"Unknown endpoint: {path}")
        except ReviewConflict as exc:
            self._json_error(HTTPStatus.CONFLICT, str(exc))
        except KeyError as exc:
            self._json_error(HTTPStatus.NOT_FOUND, str(exc))
        except ValueError as exc:
            self._json_error(HTTPStatus.BAD_REQUEST, str(exc))
        except Exception as exc:
            self._json_error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def log_message(self, format: str, *args: Any) -> None:
        print(f"{self.address_string()} - {format % args}")

    def _read_json_body(self) -> dict[str, Any]:
        if self.headers.get("Transfer-Encoding"):
            raise ValueError("Transfer-Encoding is not supported by the bounded local API")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            raise ValueError("Content-Length must be an integer") from exc
        if length < 0:
            raise ValueError("Content-Length must not be negative")
        if length > MAX_REQUEST_BODY_BYTES:
            raise RequestBodyTooLarge(
                f"Request body exceeds the {MAX_REQUEST_BODY_BYTES} byte local API limit."
            )
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError("Request body ended before Content-Length")
        if not raw:
            return {}
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("JSON request body must be an object")
        return cast(dict[str, Any], payload)

    def _json(
        self,
        payload: dict[str, Any],
        status: HTTPStatus = HTTPStatus.OK,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
        if len(body) > MAX_DYNAMIC_RESPONSE_BYTES:
            body = json.dumps(
                {
                    "error": f"Response exceeds the {MAX_DYNAMIC_RESPONSE_BYTES} byte local limit.",
                    "status": HTTPStatus.REQUEST_ENTITY_TOO_LARGE.value,
                },
                sort_keys=True,
            ).encode("utf-8")
            status = HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        self.send_response(status)
        self._cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json_error(
        self,
        status: HTTPStatus,
        message: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self._json({"error": message, "status": status.value}, status=status, extra_headers=extra_headers)

    def _cors_headers(self) -> None:
        origin = self.headers.get("Origin")
        if origin and cast(LabHTTPServer, self.server).is_allowed_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", f"Content-Type, {LOCAL_TOKEN_HEADER}")

    def _token_cookie_header(self) -> None:
        token = cast(LabHTTPServer, self.server).local_token
        self.send_header("Set-Cookie", f"{LOCAL_TOKEN_COOKIE}={token}; Path=/; SameSite=Strict; HttpOnly")

    def _requires_local_token(self, path: str) -> bool:
        return path == "/ws/live" or path.startswith("/api/") or path.startswith("/recordings/")

    def _validate_request(self, *, require_token: bool) -> bool:
        server = cast(LabHTTPServer, self.server)
        if not server.is_loopback_client(self.client_address[0]):
            self._json_error(HTTPStatus.FORBIDDEN, "Remote clients are not allowed for the local Lab Center.")
            return False
        if not server.is_allowed_host(self.headers.get("Host")):
            self._json_error(HTTPStatus.FORBIDDEN, "Host header is not allowed for the local Lab Center.")
            return False
        origin = self.headers.get("Origin")
        if origin and not server.is_allowed_origin(origin):
            self._json_error(HTTPStatus.FORBIDDEN, "Origin is not allowed for the local Lab Center.")
            return False
        if require_token and not server.token_matches(self._request_token()):
            self._json_error(HTTPStatus.UNAUTHORIZED, "Missing or invalid local Lab Center token.")
            return False
        return True

    def _request_token(self) -> str | None:
        header = self.headers.get(LOCAL_TOKEN_HEADER)
        if header:
            return header
        cookie_token = _cookie_value(self.headers.get("Cookie"), LOCAL_TOKEN_COOKIE)
        if cookie_token:
            return cookie_token
        return None

    def _serve_static(self, path: str) -> None:
        relative = "index.html" if path == "/" else path.lstrip("/")
        static_root = STATIC_DIR.resolve()
        target = (static_root / relative).resolve()
        if not _is_relative_to(target, static_root):
            self._json_error(HTTPStatus.NOT_FOUND, "Static file not found")
            return
        if not target.exists() or target.is_dir():
            if path.startswith("/assets/"):
                self._json_error(HTTPStatus.NOT_FOUND, "Static asset not found")
                return
            target = static_root / "index.html"
        cache_control = "public, max-age=31536000, immutable" if path.startswith("/assets/") else "no-cache"
        self._serve_file(
            target,
            root=static_root,
            cache_control=cache_control,
            issue_token_cookie=target.name == "index.html" and not path.startswith("/assets/"),
        )

    def _analyzed_night_directory(self, night_id: str) -> Path | None:
        """Return the night's analysis directory, or send the JSON error and return None."""

        night = self.store.get_logical_night(night_id)
        if night is None:
            self._json_error(HTTPStatus.NOT_FOUND, f"Unknown night: {night_id}")
            return None
        if any(part.get("status") in ACTIVE_SESSION_STATES for part in night["part_summaries"]):
            self._json_error(HTTPStatus.CONFLICT, "The night is still recording; epoch review is available after capture stops and night analysis runs.")
            return None
        root = self.store.get_session(night_id)
        try:
            night_dir = _validated_session_directory(Path(root["output_dir"]), self.store.base_dir) if root is not None else None
        except (OSError, ValueError):
            night_dir = None
        analysis_path = night_dir / "night_analysis.json" if night_dir is not None else None
        if night_dir is None or analysis_path is None or not analysis_path.is_file() or analysis_path.is_symlink():
            self._json_error(HTTPStatus.NOT_FOUND, "This night has not been analyzed yet. Run night analysis first.")
            return None
        try:
            analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            analysis = None
        if not isinstance(analysis, dict):
            self._json_error(HTTPStatus.CONFLICT, "The saved night analysis is unreadable. Re-run night analysis.")
            return None
        if analysis.get("part_session_ids") != night["part_session_ids"]:
            self._json_error(HTTPStatus.CONFLICT, "The night analysis is out of date for this night's parts. Re-run night analysis.")
            return None
        return night_dir

    def _serve_night_epoch_review(self, night_id: str, params: dict[str, list[str]]) -> None:
        night_dir = self._analyzed_night_directory(night_id)
        if night_dir is None:
            return
        if "epoch" not in params or "channel" not in params:
            raise ValueError("epoch and channel query parameters are required")
        try:
            epoch = int(params["epoch"][0])
        except ValueError:
            raise ValueError("epoch must be an integer") from None
        channel = params["channel"][0]
        try:
            review = load_night_epoch_review(night_dir, self.store.base_dir, epoch, channel)
        except (FileNotFoundError, NightNeedsReanalysis) as exc:
            self._json_error(HTTPStatus.CONFLICT, f"{exc} Run night analysis again.")
            return
        self._json({"review": review, "annotations": read_notes(night_dir)})

    def _serve_night_report(self, night_id: str) -> None:
        night = self.store.get_logical_night(night_id)
        if night is None:
            self._json_error(HTTPStatus.NOT_FOUND, f"Unknown night: {night_id}")
            return
        if any(part.get("status") in ACTIVE_SESSION_STATES for part in night["part_summaries"]):
            self._json_error(HTTPStatus.CONFLICT, "No current night report: the night is still recording. Run night analysis after capture stops.")
            return
        missing = "No current night report: run night analysis."
        root = self.store.get_session(night_id)
        if root is None:
            self._json_error(HTTPStatus.NOT_FOUND, missing)
            return
        session_dir = Path(root["output_dir"])
        report = session_dir / "night_report.html"
        summary_path = session_dir / "night_analysis.json"
        if not (report.is_file() and not report.is_symlink() and summary_path.is_file() and not summary_path.is_symlink()):
            self._json_error(HTTPStatus.NOT_FOUND, missing)
            return
        try:
            analysis = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            analysis = None
        if not isinstance(analysis, dict):
            self._json_error(HTTPStatus.CONFLICT, "No current night report: the saved night analysis is unreadable. Run night analysis again.")
            return
        if analysis.get("part_session_ids") != night["part_session_ids"]:
            self._json_error(HTTPStatus.CONFLICT, "No current night report: the saved report is out of date for this night's parts. Run night analysis again.")
            return
        whole_night = analysis.get("whole_night_scoring")
        if analysis.get("status") == "failed" or not isinstance(whole_night, dict) or whole_night.get("status") != "done":
            reason = analysis.get("error") or "whole-night staging did not complete."
            self._json_error(HTTPStatus.CONFLICT, f"No current night report: {reason}")
            return
        self._serve_file(report, root=session_dir, cache_control="no-store", use_transfer_slot=True)

    def _serve_night_results_summary(self, night_id: str) -> None:
        night = self.store.get_logical_night(night_id)
        if night is None:
            self._json_error(HTTPStatus.NOT_FOUND, f"Unknown night: {night_id}")
            return
        if any(part.get("status") in ACTIVE_SESSION_STATES for part in night["part_summaries"]):
            self._json_error(HTTPStatus.CONFLICT, "The night is still recording; results are not ready.")
            return
        root = self.store.get_session(night_id)
        try:
            night_dir = _validated_session_directory(Path(root["output_dir"]), self.store.base_dir) if root is not None else None
        except (OSError, ValueError):
            night_dir = None
        analysis_path = night_dir / "night_analysis.json" if night_dir is not None else None
        if analysis_path is None or not analysis_path.is_file() or analysis_path.is_symlink():
            self._json_error(HTTPStatus.NOT_FOUND, "This night has not been analyzed yet.")
            return
        try:
            analyzed_parts = json.loads(analysis_path.read_text(encoding="utf-8")).get("part_session_ids")
        except (OSError, ValueError, AttributeError):
            analyzed_parts = None
        if analyzed_parts != night["part_session_ids"]:
            self._json_error(HTTPStatus.CONFLICT, "The night analysis is out of date for this night's parts. Re-run the analysis.")
            return
        try:
            summary = build_night_results_summary(cast(Path, night_dir))
        except NightNeedsReanalysis as exc:
            self._json_error(HTTPStatus.CONFLICT, str(exc))
            return
        self._json({"summary": summary})

    def _serve_html(self, body: str, status: HTTPStatus = HTTPStatus.OK) -> None:
        payload = body.encode("utf-8")
        if len(payload) > MAX_DYNAMIC_RESPONSE_BYTES:
            self._json_error(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f"HTML response exceeds the {MAX_DYNAMIC_RESPONSE_BYTES} byte local limit.",
            )
            return
        self.send_response(status)
        self._cors_headers()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _project_session(self, session: dict[str, Any]) -> dict[str, Any]:
        projected = self._project_session_summary(session)
        projected["repair_available"] = self._repair_available(session)
        projected["repairAvailable"] = projected["repair_available"]
        projected["jobs"] = [
            self._project_job(cast(dict[str, Any], job))
            for job in session.get("jobs", [])
            if isinstance(job, dict)
        ]
        projected["artifacts"] = [
            artifact
            for item in session.get("artifacts", [])
            if (artifact := self._project_artifact(session, item))
        ]
        return projected

    def _repair_available(self, session: dict[str, Any]) -> bool:
        status = str(session.get("status") or "").lower()
        if status not in TERMINAL_SESSION_STATES:
            return False
        session_id = str(session.get("id") or "")
        if not session_id or self.runtime.session_finalization_in_progress(session_id):
            return False
        try:
            session_dir = _validated_session_directory(
                Path(str(session.get("output_dir") or "")),
                self.store.base_dir,
            )
        except (OSError, ValueError):
            return False
        if not _has_complete_default_eeg_segment(session_dir):
            return False
        if not _is_structurally_valid_brainflow_csv(session_dir / "brainflow_eeg.csv.gz", session_dir):
            return True
        if status not in {"failed", "partial"}:
            return False
        assembly_job_id = f"{session_id}:assemble"
        return not any(
            isinstance(job, dict)
            and job.get("id") == assembly_job_id
            and str(job.get("status") or "").lower() == "done"
            for job in session.get("jobs", [])
        )

    def _project_session_summary(self, session: dict[str, Any]) -> dict[str, Any]:
        projected = dict(session)
        projected.pop("output_dir", None)
        projected.pop("manifest_path", None)
        projected.pop("artifacts", None)
        projected.pop("jobs", None)
        return cast(dict[str, Any], _sanitize_artifact_metadata(projected, self.store.base_dir.resolve()))

    def _project_night_summary(self, night: dict[str, Any]) -> dict[str, Any]:
        projected = dict(night)
        raw_parts = [
            cast(dict[str, Any], part)
            for part in night.get("part_summaries", night.get("partSummaries", []))
            if isinstance(part, dict)
        ]
        parts = [
            self._project_session_summary(part)
            for part in raw_parts
        ]
        projected["part_summaries"] = parts
        projected["partSummaries"] = parts
        return cast(dict[str, Any], _sanitize_artifact_metadata(projected, self.store.base_dir.resolve()))

    def _project_job(self, job: dict[str, Any]) -> dict[str, Any]:
        public_keys = {
            "id",
            "session_id",
            "kind",
            "lane",
            "title",
            "status",
            "progress",
            "message",
            "error",
            "created_at",
            "started_at",
            "finished_at",
            "updated_at",
            "recording_progress",
            "recordingProgress",
            "sample_count",
            "sampleCount",
            "restarted_as",
            "restartedAs",
            "restart_timing",
            "restartTiming",
            "capture_chain_file",
            "captureChainFile",
            "child_returncode",
            "childReturncode",
            "recording_restart",
            "recordingRestart",
            "stage_validation",
            "stageValidation",
        }
        projected = {key: value for key, value in job.items() if key in public_keys}
        return cast(dict[str, Any], _sanitize_artifact_metadata(projected, self.store.base_dir.resolve()))

    def _project_artifact(self, session: dict[str, Any], artifact: object) -> dict[str, Any]:
        if not isinstance(artifact, dict):
            return {}
        artifact_data = cast(dict[str, Any], artifact)
        path = Path(str(artifact_data.get("path") or ""))
        session_dir = Path(str(session.get("output_dir") or "")).resolve()
        root = self.store.base_dir.resolve()
        relative_path: str | None = None
        try:
            relative_path = path.resolve().relative_to(session_dir).as_posix()
        except (OSError, ValueError):
            pass
        available = False
        size_bytes: int | None = None
        modified_at: str | None = None
        try:
            resolved = path.resolve()
            available = not path.is_symlink() and path.is_file() and _is_relative_to(resolved, session_dir) and _is_relative_to(resolved, root)
            if available:
                stat_result = path.stat()
                size_bytes = stat_result.st_size
                modified_at = datetime.fromtimestamp(stat_result.st_mtime, tz=timezone.utc).isoformat()
        except OSError:
            available = False
        artifact_id = artifact_data.get("id")
        return {
            "id": artifact_id,
            "kind": str(artifact_data.get("kind") or "unknown"),
            "fileName": path.name,
            "relativePath": relative_path,
            "metadata": _sanitize_artifact_metadata(artifact_data.get("metadata"), session_dir),
            "createdAt": artifact_data.get("created_at"),
            "modifiedAt": modified_at,
            "sizeBytes": size_bytes,
            "contentType": _content_type(path.name),
            "available": available,
            "downloadUrl": (
                f"/api/sessions/{quote(str(session['id']), safe='')}/artifacts/{artifact_id}/download"
                if available and isinstance(artifact_id, int)
                else None
            ),
        }

    def _serve_catalog_artifact(self, session_id: str, artifact_id: int) -> None:
        session = self.store.get_session_without_manifest(session_id)
        artifact = self.store.get_artifact(session_id, artifact_id) if session is not None else None
        if session is None or artifact is None:
            self._json_error(HTTPStatus.NOT_FOUND, "Artifact not found")
            return
        path = Path(str(artifact.get("path") or ""))
        root = self.store.base_dir.resolve()
        try:
            session_dir = _validated_session_directory(Path(str(session.get("output_dir") or "")), self.store.base_dir)
            target = _anchored_path(path, session_dir)
            handle, stat_result = _open_anchored_file(target, root)
            self._serve_open_file(
                handle,
                stat_result,
                filename=target.name,
                cache_control="no-store",
                attachment_name=target.name,
                use_transfer_slot=True,
            )
        except (OSError, ValueError):
            self._json_error(HTTPStatus.NOT_FOUND, "Artifact not found")

    def _serve_file(
        self,
        path: Path,
        *,
        root: Path,
        cache_control: str | None = None,
        issue_token_cookie: bool = False,
        use_transfer_slot: bool = False,
    ) -> None:
        try:
            anchored_root = root.resolve()
            target = _anchored_path(path, root)
            handle, stat_result = _open_anchored_file(target, anchored_root)
        except (OSError, ValueError):
            self._json_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        if stat_result.st_size > MAX_FILE_RESPONSE_BYTES:
            handle.close()
            self._json_error(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f"File response exceeds the {MAX_FILE_RESPONSE_BYTES} byte local limit.",
            )
            return
        self._serve_open_file(
            handle,
            stat_result,
            filename=target.name,
            cache_control=cache_control,
            issue_token_cookie=issue_token_cookie,
            use_transfer_slot=use_transfer_slot,
        )

    def _serve_open_file(
        self,
        handle: BinaryIO,
        stat_result: os.stat_result,
        *,
        filename: str,
        cache_control: str | None,
        attachment_name: str | None = None,
        issue_token_cookie: bool = False,
        use_transfer_slot: bool = False,
    ) -> None:
        server = cast(LabHTTPServer, self.server)
        slot_acquired = not use_transfer_slot or server.file_transfer_slots.acquire(blocking=False)
        if not slot_acquired:
            handle.close()
            self._json_error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Local file transfer capacity is busy; retry shortly.",
                extra_headers={"Retry-After": "1"},
            )
            return
        previous_timeout = self.connection.gettimeout()
        try:
            self.connection.settimeout(FILE_TRANSFER_TIMEOUT_S)
            self.send_response(HTTPStatus.OK)
            self._cors_headers()
            self.send_header("Content-Type", _content_type(filename))
            self.send_header("Content-Length", str(stat_result.st_size))
            if attachment_name is not None:
                safe_name = "".join(
                    character if 32 <= ord(character) < 127 and character not in {'"', "\\"} else "_"
                    for character in attachment_name
                ) or "download"
                encoded_name = quote(attachment_name, safe="")
                self.send_header(
                    "Content-Disposition",
                    f'attachment; filename="{safe_name}"; filename*=UTF-8\'\'{encoded_name}',
                )
            self.send_header("X-Content-Type-Options", "nosniff")
            if cache_control:
                self.send_header("Cache-Control", cache_control)
            if issue_token_cookie:
                self._token_cookie_header()
            self.end_headers()
            remaining = stat_result.st_size
            while remaining > 0:
                chunk = handle.read(min(FILE_STREAM_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)
        except OSError:
            pass
        finally:
            handle.close()
            try:
                self.connection.settimeout(previous_timeout)
            except OSError:
                pass
            if use_transfer_slot:
                server.file_transfer_slots.release()

    def _handle_websocket(self) -> None:
        if self.headers.get("Upgrade", "").lower() != "websocket":
            self._json_error(HTTPStatus.BAD_REQUEST, "Expected WebSocket upgrade")
            return
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self._json_error(HTTPStatus.BAD_REQUEST, "Missing Sec-WebSocket-Key")
            return
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        self.send_response(HTTPStatus.SWITCHING_PROTOCOLS)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        subscriber = self.hub.subscribe()
        self.close_connection = True
        try:
            while True:
                try:
                    event = subscriber.get(timeout=15)
                except queue.Empty:
                    event = {"type": "heartbeat", "at": utc_now_iso()}
                _send_ws_text(self.request, json.dumps(event, sort_keys=True))
        except OSError:
            pass
        finally:
            self.hub.unsubscribe(subscriber)


class LabHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: LabStore,
        hub: LiveHub,
        runtime: LabRuntime,
        *,
        local_token: str | None = None,
        allowed_origins: set[str] | None = None,
        max_concurrent_file_transfers: int = MAX_CONCURRENT_FILE_TRANSFERS,
    ) -> None:
        if not _is_loopback_bind_host(server_address[0]):
            raise ValueError("Muse Sleep Lab Center only binds to loopback hosts for local-first safety.")
        if max_concurrent_file_transfers < 1:
            raise ValueError("max_concurrent_file_transfers must be at least 1")
        super().__init__(server_address, LabRequestHandler)
        self.store = store
        self.hub = hub
        self.runtime = runtime
        self.local_token = local_token or secrets.token_urlsafe(32)
        self.allowed_origins = allowed_origins
        self.file_transfer_slots = threading.BoundedSemaphore(max_concurrent_file_transfers)

    def is_allowed_host(self, host_header: str | None) -> bool:
        if not host_header:
            return False
        host, port = _split_host_port(host_header)
        if host not in LOCAL_HOSTNAMES and host != str(self.server_address[0]):
            return False
        return port is None or port == self.server_address[1]

    def is_loopback_client(self, address: str) -> bool:
        return _is_loopback_address(address)

    def is_allowed_origin(self, origin: str) -> bool:
        if self.allowed_origins is not None:
            return origin in self.allowed_origins
        parsed = urlparse(origin)
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in LOCAL_HOSTNAMES:
            return False
        return parsed.port in {self.server_address[1], *DEV_ORIGIN_PORTS}

    def token_matches(self, token: str | None) -> bool:
        return bool(token) and secrets.compare_digest(token, self.local_token)


def _split_host_port(host_header: str) -> tuple[str, int | None]:
    value = host_header.strip()
    if value.startswith("["):
        end = value.find("]")
        if end >= 0:
            host = value[1:end]
            rest = value[end + 1 :]
            if rest.startswith(":"):
                try:
                    return host, int(rest[1:])
                except ValueError:
                    return host, None
            return host, None
    if ":" in value:
        host, port_text = value.rsplit(":", 1)
        try:
            return host, int(port_text)
        except ValueError:
            return host, None
    return value, None


def _is_loopback_address(address: str) -> bool:
    if address in LOCAL_HOSTNAMES:
        return True
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


def _is_loopback_bind_host(host: str) -> bool:
    return host in LOCAL_HOSTNAMES or _is_loopback_address(host)


def _cookie_value(cookie_header: str | None, name: str) -> str | None:
    if not cookie_header:
        return None
    prefix = f"{name}="
    for part in cookie_header.split(";"):
        item = part.strip()
        if item.startswith(prefix):
            return item[len(prefix) :]
    return None


def _send_ws_text(sock: Any, message: str) -> None:
    payload = message.encode("utf-8")
    header = bytearray([0x81])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length <= 0xFFFF:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    sock.sendall(bytes(header) + payload)


def _night_job_result(result: dict[str, Any]) -> dict[str, Any]:
    """Job record for a night analysis: status and pointers, not the analysis itself.

    The full result lives in ``night_analysis.json``; copying it into the job
    row made every job poll decode megabytes.
    """

    raw_summary = result.get("summary")
    summary: dict[str, Any] = raw_summary if isinstance(raw_summary, dict) else {}
    raw_whole_night = result.get("whole_night_scoring")
    whole_night: dict[str, Any] = raw_whole_night if isinstance(raw_whole_night, dict) else {}
    compact: dict[str, Any] = {
        "night_id": result.get("night_id"),
        "status": result.get("status"),
        "error": result.get("error"),
        "outputs": result.get("outputs") if isinstance(result.get("outputs"), dict) else {},
        "whole_night_status": whole_night.get("status"),
        "hypnogram_epoch_count": summary.get("hypnogram_epoch_count"),
        "captured_duration_s": summary.get("captured_duration_s"),
        "scored_duration_s": summary.get("scored_duration_s"),
    }
    if isinstance(result.get("stage_validation"), dict):
        compact["stage_validation"] = result["stage_validation"]
    return compact


def _is_relative_to(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
    except ValueError:
        return False
    return True


def _validated_session_directory(path: Path, root: Path) -> Path:
    """Resolve a catalog session directory without accepting symlinks below its storage root."""
    anchored_root = root.resolve()
    anchored_path = _anchored_path(path, root)
    relative = anchored_path.relative_to(anchored_root)
    if not relative.parts:
        raise OSError("Session directory cannot be the recordings root")

    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    directory_fd = os.open(anchored_root, directory_flags)
    try:
        for component in relative.parts:
            next_fd = os.open(component, directory_flags, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = next_fd
        if not stat.S_ISDIR(os.fstat(directory_fd).st_mode):
            raise OSError("Session path is not a directory")
    finally:
        os.close(directory_fd)
    return anchored_path


def _anchored_path(path: Path, root: Path) -> Path:
    """Map a lexical child path beneath its resolved root without following child symlinks."""
    lexical_root = Path(os.path.abspath(root))
    lexical_path = Path(os.path.abspath(path))
    relative = lexical_path.relative_to(lexical_root)
    if not relative.parts:
        raise OSError("Path does not name a child of the storage root")
    return root.resolve().joinpath(*relative.parts)


def _content_type(filename: str) -> str:
    """Label compressed artifacts as gzip; they are served as stored bytes."""

    content_type, encoding = mimetypes.guess_type(filename)
    if encoding == "gzip":
        return "application/gzip"
    return content_type or "application/octet-stream"


def _open_anchored_file(path: Path, root: Path) -> tuple[BinaryIO, os.stat_result]:
    """Open a regular file without following symlinks during the directory walk."""
    relative = path.relative_to(root)
    if not relative.parts:
        raise OSError("Artifact path does not name a file")
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    directory_fd = os.open(root, directory_flags)
    try:
        for component in relative.parts[:-1]:
            next_fd = os.open(component, directory_flags, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = next_fd
        file_fd = os.open(relative.parts[-1], file_flags, dir_fd=directory_fd)
    finally:
        os.close(directory_fd)
    try:
        stat_result = os.fstat(file_fd)
        if not stat.S_ISREG(stat_result.st_mode):
            raise OSError("Artifact is not a regular file")
        return os.fdopen(file_fd, "rb"), stat_result
    except Exception:
        os.close(file_fd)
        raise


def _sanitize_artifact_metadata(value: object, session_dir: Path) -> object:
    """Keep producer metadata useful without exposing absolute filesystem paths."""
    if isinstance(value, dict):
        return {str(key): _sanitize_artifact_metadata(item, session_dir) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize_artifact_metadata(item, session_dir) for item in value]
    if isinstance(value, str):
        if value.startswith("/api/") and not value.startswith("//") and "\\" not in value:
            return value
        candidate = Path(value)
        if candidate.is_absolute():
            try:
                return candidate.resolve().relative_to(session_dir).as_posix()
            except (OSError, ValueError):
                return "[redacted path]"
        session_root = str(session_dir)
        if session_root not in {"", "/"} and session_root in value:
            return value.replace(session_root, "[local data]")
    return value


def _record_process_command(config: RecorderConfig, recordings_dir: Path) -> list[str]:
    script = Path(__file__).resolve().parents[1] / "scripts" / "record_muse_sleep.py"
    cmd = [
        sys.executable,
        str(script),
        "--session-id",
        config.session_id,
        "--board",
        config.board,
        "--label",
        config.label,
        "--output-dir",
        str(recordings_dir),
        "--low-latency",
        config.low_latency,
        "--live-events-jsonl",
        "--checkpoint-interval-s",
        str(config.checkpoint_interval_s),
        "--timeout-s",
        str(config.timeout_s),
    ]
    safety_cap_s = recording_safety_cap_s(config)
    if safety_cap_s is None:
        cmd.append("--run-until-stopped")
    else:
        cmd.extend(["--safety-cap-s", str(safety_cap_s)])
    if config.serial_number:
        cmd.extend(["--serial-number", config.serial_number])
    if config.mac_address:
        cmd.extend(["--mac-address", config.mac_address])
    if config.preset:
        cmd.extend(["--preset", config.preset])
    if config.include_other_eeg:
        cmd.append("--include-other-eeg")
    if config.checkpoint_window_s is not None:
        cmd.extend(["--checkpoint-window-s", str(config.checkpoint_window_s)])
    return cmd


def _float_payload(payload: dict[str, Any], key: str, default: float | None) -> float | None:
    value = payload.get(key, default)
    if value is None or value == "":
        return default
    return float(value)


def _float_value(value: object, default: float | None = None) -> float | None:
    if value is None or value == "":
        return default
    try:
        if isinstance(value, (str, int, float)):
            return float(value)
        return default
    except (TypeError, ValueError):
        return default


def _recording_progress(elapsed: float, safety_cap_s: float | None) -> float:
    if safety_cap_s is None or safety_cap_s <= 0:
        return 0.5
    return min(0.95, elapsed / safety_cap_s)


def _parse_iso_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.astimezone()
    return parsed


def _recording_safety_from_payload(payload: dict[str, Any]) -> tuple[bool, float | None]:
    if "minutes" in payload:
        raise ValueError("Use run_until_stopped and optional safety_cap_s instead of minutes.")
    run_until_stopped = bool(payload.get("run_until_stopped", True))
    try:
        safety_cap_s = _float_payload(payload, "safety_cap_s", None)
    except (TypeError, ValueError):
        safety_cap_s = None
    if safety_cap_s is None:
        if not run_until_stopped:
            raise ValueError("run_until_stopped=false requires safety_cap_s.")
        return run_until_stopped, None
    return run_until_stopped, min(MAX_SAFETY_CAP_S, max(MIN_SAFETY_CAP_S, safety_cap_s))


def _read_session_metadata(session_id: str, recordings_dir: Path) -> dict[str, Any]:
    return _read_metadata_file_from_dir(recordings_dir / session_id)


def _read_metadata_file_from_dir(session_dir: Path) -> dict[str, Any]:
    return read_session_metadata(session_dir)


def _append_session_metadata_error(session_dir: Path, stage: str, error: str) -> None:
    try:
        append_session_metadata_error(session_dir, stage, error)
    except OSError:
        pass


def _is_parent_recovery_requested(returncode: int, metadata: dict[str, Any]) -> bool:
    if returncode == 0:
        return False
    if returncode == PARENT_RECOVERY_EXIT_CODE:
        return True
    errors = metadata.get("errors")
    if not isinstance(errors, list):
        return False
    return any(isinstance(item, dict) and item.get("stage") == PARENT_RECOVERY_STAGE for item in errors)


def _is_recoverable_muse_connection_failure(
    config: RecorderConfig,
    *,
    error: str,
    metadata: dict[str, Any],
    log_file: Path,
) -> bool:
    """Identify transient native Muse startup failures without retrying config errors."""
    if config.synthetic or config.board not in {"muse-s", "muse-s-athena"}:
        return False
    fragments = [error]
    errors = metadata.get("errors")
    if isinstance(errors, list):
        fragments.extend(
            str(item.get("error"))
            for item in errors
            if isinstance(item, dict) and item.get("error")
        )
    try:
        fragments.append(log_file.read_text(encoding="utf-8", errors="replace")[-12000:])
    except OSError:
        pass
    text = "\n".join(fragments).lower()
    terminal_markers = (
        "invalid argument",
        "invalid board",
        "invalid preset",
        "unsupported board",
        "unsupported preset",
        "serial port",
        "unknown board",
        "usage:",
        "permission denied",
        "access denied",
        "not authorized",
        "bluetooth permission",
        "operation not permitted",
    )
    if any(marker in text for marker in terminal_markers):
        return False
    transient_markers = (
        "board_not_ready_error:7",
        "board_not_created_error:15",
        "board not ready",
        "board not created",
        "muse device not found",
        "device not found",
        "no muse device",
        "discovery timeout",
        "connection timeout",
        "connect timeout",
        "bluetooth device",
        "bluetooth discovery",
        "bluetooth connection",
        "failed to connect",
        "could not connect",
        "unable to connect",
    )
    return any(marker in text for marker in transient_markers)


def _parent_recovery_error(metadata: dict[str, Any]) -> str | None:
    errors = metadata.get("errors")
    if not isinstance(errors, list):
        return None
    for item in reversed(errors):
        if not isinstance(item, dict):
            continue
        entry = cast(dict[str, Any], item)
        if entry.get("stage") != PARENT_RECOVERY_STAGE:
            continue
        error = entry.get("error")
        if isinstance(error, str) and error:
            return error
    return None


def _recording_part_failure_timing(
    metadata: dict[str, Any],
    stopped_at: str,
    watchdog_timing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    timing: dict[str, Any] = {}
    if watchdog_timing:
        timing.update(watchdog_timing)
    stopped_dt = _parse_iso_datetime(stopped_at)
    started_at = metadata.get("started_at_iso") or metadata.get("started_at")
    if isinstance(started_at, str) and stopped_dt is not None:
        started_dt = _parse_iso_datetime(started_at)
        if started_dt is not None:
            timing["session_started_to_failure_s"] = round((stopped_dt - started_dt).total_seconds(), 3)
    parent_recovery_at = _last_error_at(metadata, PARENT_RECOVERY_STAGE)
    if parent_recovery_at is not None and stopped_dt is not None:
        timing["parent_recovery_request_to_parent_handled_s"] = round(
            (stopped_dt - parent_recovery_at).total_seconds(),
            3,
        )
    return timing


def _last_error_at(metadata: dict[str, Any], stage: str) -> datetime | None:
    errors = metadata.get("errors")
    if not isinstance(errors, list):
        return None
    for item in reversed(errors):
        if not isinstance(item, dict):
            continue
        entry = cast(dict[str, Any], item)
        if entry.get("stage") != stage:
            continue
        value = entry.get("at")
        if not isinstance(value, str):
            continue
        parsed = _parse_iso_datetime(value)
        if parsed is not None:
            return parsed
    return None


def _append_capture_chain_event(session_dir: Path, event: dict[str, Any]) -> bool:
    try:
        session_dir.mkdir(parents=True, exist_ok=True)
        row = {"at": utc_now_iso(), **event}
        with (session_dir / "capture_chain.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return True
    except OSError:
        return False


def _record_process_progress_state(session_dir: Path, log_file: Path) -> dict[str, Any]:
    log_markers = _record_process_log_markers(log_file)
    segment_index = session_dir / "segments" / "segment_index.jsonl"
    try:
        segment_stat = segment_index.stat()
    except OSError:
        segment_stat = None
    if segment_stat is not None and segment_stat.st_size > 0:
        default_signature = _default_segment_progress_signature(segment_index)
        return {
            "source": "segments",
            "has_durable_segments": True,
            "has_default_segments": default_signature is not None,
            "default_signature": default_signature,
            "signature": ("segments", segment_stat.st_size, segment_stat.st_mtime_ns),
            **log_markers,
        }
    try:
        log_stat = log_file.stat()
    except OSError:
        return {
            "source": "none",
            "has_durable_segments": False,
            "has_default_segments": False,
            "default_signature": None,
            "signature": ("none", 0, 0),
            **log_markers,
        }
    return {
        "source": "log",
        "has_durable_segments": False,
        "has_default_segments": False,
        "default_signature": None,
        "signature": ("log", log_stat.st_size, log_stat.st_mtime_ns),
        **log_markers,
    }


def _record_process_log_markers(log_file: Path) -> dict[str, bool]:
    try:
        text = log_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    return {
        "has_stream_started": "Stream started" in text,
        "has_found_muse_device": "Found Muse device" in text,
        "has_connected_muse_device": "Connected to Muse Device" in text,
    }


def _default_segment_progress_signature(segment_index: Path) -> tuple[str, int, int, int] | None:
    try:
        lines = segment_index.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    default_count = 0
    last_segment = 0
    sample_total = 0
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict) or row.get("stream_kind") != "default":
            continue
        default_count += 1
        try:
            last_segment = max(last_segment, int(row.get("segment_index") or 0))
            sample_total += int(row.get("sample_count") or 0)
        except (TypeError, ValueError):
            continue
    if default_count == 0:
        return None
    return ("default_segments", default_count, last_segment, sample_total)


def _record_process_stall_reason(
    *,
    state: dict[str, Any],
    started_monotonic: float,
    last_progress_monotonic: float,
    now_monotonic: float,
    startup_timeout_s: float | None = None,
    timeout_s: float,
) -> str | None:
    if bool(state.get("has_default_segments")):
        stalled_for_s = now_monotonic - last_progress_monotonic
        if stalled_for_s < timeout_s:
            return None
        return (
            f"Recorder subprocess made no durable segment progress for {stalled_for_s:.0f}s; "
            "terminating hung BrainFlow capture."
        )
    waited_s = now_monotonic - started_monotonic
    no_segment_timeout_s = timeout_s if startup_timeout_s is None else startup_timeout_s
    if waited_s < no_segment_timeout_s:
        return None
    return (
        f"Recorder subprocess produced no durable EEG segments within {waited_s:.0f}s; "
        "terminating hung BrainFlow capture."
    )


def _as_dict(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _recording_phase_from_log_line(line: str) -> str:
    if "Stream started" in line:
        return "stream_started"
    if "Preparing" in line:
        return "preparing"
    return "starting"


def _recording_phase_from_progress_state(state: dict[str, Any], line: str) -> str:
    if bool(state.get("has_default_segments")):
        return "recording"
    if bool(state.get("has_stream_started")):
        return "stream_started"
    if bool(state.get("has_connected_muse_device")):
        return "connected_no_stream"
    if bool(state.get("has_found_muse_device")):
        return "found_device_no_stream"
    return _recording_phase_from_log_line(line)


def _record_process_stream_started(session_dir: Path) -> bool | None:
    state = _record_process_progress_state(session_dir, session_dir / "record_worker.log")
    if bool(state.get("has_stream_started")):
        return True
    if bool(state.get("has_found_muse_device")) or bool(state.get("has_connected_muse_device")):
        return False
    return None


def _record_process_connected(session_dir: Path) -> bool | None:
    state = _record_process_progress_state(session_dir, session_dir / "record_worker.log")
    if bool(state.get("has_connected_muse_device")):
        return True
    if bool(state.get("has_found_muse_device")):
        return False
    return None


def _assembly_heartbeat_state(session_dir: Path) -> dict[str, Any]:
    metadata = _read_metadata_file_from_dir(session_dir)
    assembly = metadata.get("assembly")
    if not isinstance(assembly, dict):
        return {}
    state = dict(assembly)
    last_at = _parse_iso_datetime(state.get("last_heartbeat_at"))
    if last_at is not None:
        state["stale_elapsed_s"] = max(0.0, datetime.now(last_at.tzinfo).timestamp() - last_at.timestamp())
    return state


def _recording_sample_count_from_data_summary(data_summary: dict[str, Any]) -> int | None:
    default_summary = data_summary.get("default")
    if not isinstance(default_summary, dict):
        return None
    try:
        return int(default_summary.get("sample_count") or 0)
    except (TypeError, ValueError):
        return None


def _recording_sample_count_for_session(session_dir: Path) -> int | None:
    progress = recording_progress_summary(session_dir, phase=SESSION_STATE_STOPPING)
    try:
        return int(progress.get("latest_sample_count") or 0)
    except (TypeError, ValueError):
        return None


def _as_dict(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def repair_stale_segment_artifacts(store: LabStore, session_ids: list[str]) -> list[dict[str, Any]]:
    repaired: list[dict[str, Any]] = []
    for session_id in session_ids:
        session = store.get_session(session_id)
        if session is None or not _session_needs_startup_segment_repair(session):
            continue
        job_id = f"{session_id}:assemble-startup"
        try:
            store.upsert_job(
                job_id=job_id,
                session_id=session_id,
                kind="recording",
                lane="acquisition",
                title="Startup artifact repair",
                status="running",
                progress=0.25,
                message="Repairing stale session artifacts from durable segments",
            )
            result = assemble_session_artifacts_from_segments(
                store,
                session_id,
                reason="Lab Center startup repaired artifacts from durable segments after backend restart.",
            )
            store.upsert_job(
                job_id=job_id,
                session_id=session_id,
                kind="recording",
                lane="acquisition",
                title="Startup artifact repair",
                status="done",
                progress=1.0,
                message="Startup repaired artifacts from durable segments",
                result=result,
            )
            repaired.append({"session_id": session_id, "status": "done", "files": result.get("files", {})})
        except Exception as exc:
            store.upsert_job(
                job_id=job_id,
                session_id=session_id,
                kind="recording",
                lane="acquisition",
                title="Startup artifact repair",
                status="failed",
                progress=1.0,
                message="Startup artifact repair failed",
                error=str(exc),
                result={"traceback": traceback.format_exc()},
            )
            repaired.append({"session_id": session_id, "status": "failed", "error": str(exc)})
    return repaired


def _has_complete_default_eeg_segment(session_dir: Path) -> bool:
    segment_index = session_dir / "segments" / "segment_index.jsonl"
    if segment_index.is_symlink():
        return False
    session_root = session_dir.resolve()
    referenced_default_paths: set[Path] = set()
    if segment_index.is_file():
        try:
            with segment_index.open("r", encoding="utf-8") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    if row.get("stream_kind") != "default":
                        continue
                    relative = row.get("relative_path")
                    if not isinstance(relative, str) or not relative:
                        continue
                    source_path = session_dir / relative
                    if source_path.is_symlink():
                        continue
                    try:
                        path = source_path.resolve()
                    except (OSError, RuntimeError, ValueError):
                        continue
                    if not _is_relative_to(path, session_root) or not path.is_file():
                        continue
                    referenced_default_paths.add(path)
                    if (
                        row.get("complete") is True
                        and _is_structurally_valid_brainflow_csv(path, session_dir)
                    ):
                        return True
        except (OSError, UnicodeError):
            return False

    default_dir = session_dir / "segments" / "default"
    if default_dir.is_symlink() or not default_dir.is_dir():
        return False
    prefix = "brainflow_default_segment_"
    try:
        for source_path in default_dir.glob(f"{prefix}*.csv"):
            suffix = source_path.name.removeprefix(prefix).removesuffix(".csv")
            if len(suffix) != 6 or not suffix.isdigit() or source_path.is_symlink():
                continue
            try:
                path = source_path.resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            if (
                _is_relative_to(path, session_root)
                and path.is_file()
                and path not in referenced_default_paths
                and _is_structurally_valid_brainflow_csv(path, session_dir)
            ):
                return True
    except (OSError, UnicodeError):
        return False
    return False


# Keyed by (device, inode, size, mtime_ns): a rewritten file gets a new key.
_COMPRESSED_ENVELOPE_CACHE: dict[tuple[int, int, int, int], bool] = {}


def _is_structurally_valid_brainflow_csv(path: Path, session_dir: Path) -> bool:
    """Bounded check for a multi-sample, numeric BrainFlow CSV envelope."""

    try:
        handle, stat_result = _open_anchored_file(path, session_dir)
    except (OSError, ValueError):
        return False
    sample_bytes = 64 * 1024
    compressed_key = (stat_result.st_dev, stat_result.st_ino, stat_result.st_size, stat_result.st_mtime_ns)
    try:
        if stat_result.st_size <= 0:
            return False
        if is_compressed_csv(path):
            cached = _COMPRESSED_ENVELOPE_CACHE.get(compressed_key)
            if cached is not None:
                return cached
            head, tail, size = _compressed_head_and_tail(handle, sample_bytes)
            tail_offset = max(0, size - sample_bytes)
        else:
            size = stat_result.st_size
            head = handle.read(min(sample_bytes, size))
            tail_offset = max(0, size - sample_bytes)
            if tail_offset > 0:
                handle.seek(tail_offset)
                tail = handle.read(sample_bytes)
            else:
                tail = head
    except (OSError, EOFError, zlib.error):
        if is_compressed_csv(path):
            _remember_compressed_envelope(compressed_key, False)
        return False
    finally:
        handle.close()
    if is_compressed_csv(path):
        valid = _envelope_is_valid(head, tail, size, tail_offset, sample_bytes)
        _remember_compressed_envelope(compressed_key, valid)
        return valid
    return _envelope_is_valid(head, tail, size, tail_offset, sample_bytes)


def _remember_compressed_envelope(key: tuple[int, int, int, int], valid: bool) -> None:
    # Session listings check every terminal part; without this a compressed
    # file would be fully decompressed on every request.
    if len(_COMPRESSED_ENVELOPE_CACHE) >= 4096:
        _COMPRESSED_ENVELOPE_CACHE.clear()
    _COMPRESSED_ENVELOPE_CACHE[key] = valid


def _envelope_is_valid(head: bytes, tail: bytes, size: int, tail_offset: int, sample_bytes: int) -> bool:
    try:
        head_text = head.decode("ascii")
        tail_text = tail.decode("ascii")
    except UnicodeDecodeError:
        return False

    head_parts = head_text.split("\n")
    if size > sample_bytes:
        head_parts = head_parts[:-1]
    head_lines = [line.strip() for line in head_parts if line.strip()]

    tail_parts = tail_text.split("\n")
    if tail_offset > 0:
        tail_parts = tail_parts[1:]
    tail_lines = [line.strip() for line in tail_parts if line.strip()]
    if len(head_lines) < 2 or len(tail_lines) < 2:
        return False

    def numeric_column_count(line: str) -> int | None:
        columns = line.split()
        if len(columns) < 2:
            return None
        try:
            for column in columns:
                float(column)
        except ValueError:
            return None
        return len(columns)

    envelope_lines = [head_lines[0], head_lines[1], tail_lines[-2], tail_lines[-1]]
    widths = [numeric_column_count(line) for line in envelope_lines]
    return widths[0] is not None and all(width == widths[0] for width in widths)


def _compressed_head_and_tail(handle: BinaryIO, sample_bytes: int) -> tuple[bytes, bytes, int]:
    """Stream a gzip member, keeping only its first and last ``sample_bytes``.

    gzip has no random access, so the tail costs one sequential decompression;
    memory stays bounded by two sample windows.
    """

    with gzip.GzipFile(fileobj=handle, mode="rb") as reader:
        head = reader.read(sample_bytes)
        size = len(head)
        tail = head
        while chunk := reader.read(1024 * 1024):
            size += len(chunk)
            tail = (tail + chunk)[-sample_bytes:]
    return head, tail, size


def _session_needs_startup_segment_repair(session: dict[str, Any]) -> bool:
    output_dir = str(session.get("output_dir") or "")
    if not output_dir:
        return False
    session_dir = Path(output_dir)
    if _is_structurally_valid_brainflow_csv(session_dir / "brainflow_eeg.csv.gz", session_dir):
        return False
    return _has_complete_default_eeg_segment(session_dir)


@contextmanager
def _server_instance_lock(recordings_dir: Path | str) -> Generator[int, None, None]:
    root = Path(recordings_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / SERVER_INSTANCE_LOCK_FILENAME
    with lock_path.open("a+b") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                raise
            raise RuntimeError(
                f"Another Muse Sleep Lab backend is already using the recordings directory: {root}"
            ) from exc
        try:
            yield handle.fileno()
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def run_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    recordings_dir: Path | str,
    allow_port_fallback: bool = False,
) -> None:
    if not _is_loopback_bind_host(host):
        raise ValueError("Muse Sleep Lab Center only binds to loopback hosts for local-first safety.")
    with _server_instance_lock(recordings_dir) as instance_lock_fd:
        _run_server_locked(
            host,
            port,
            recordings_dir,
            allow_port_fallback=allow_port_fallback,
            instance_lock_fd=instance_lock_fd,
        )


def _run_server_locked(
    host: str,
    port: int,
    recordings_dir: Path | str,
    *,
    allow_port_fallback: bool,
    instance_lock_fd: int,
) -> None:
    store = LabStore(recordings_dir)
    stale = store.fail_stale_recordings("Lab Center restarted after recorder/backend exit before finalization.")
    repaired = repair_stale_segment_artifacts(store, stale)
    reconciled = store.reconcile_terminal_recording_jobs()
    cancelled_jobs = store.cancel_stale_background_jobs(
        "Lab Center restarted before this background job completed; the interrupted job was cancelled."
    )
    hub = LiveHub()
    runtime = LabRuntime(store, hub, instance_lock_fd=instance_lock_fd)
    try:
        server = LabHTTPServer((host, port), store, hub, runtime)
    except OSError as exc:
        if not allow_port_fallback or exc.errno != errno.EADDRINUSE:
            raise
        # Binding port 0 lets the OS choose and reserve a free port atomically.
        server = LabHTTPServer((host, 0), store, hub, runtime)

    shutdown_requested = threading.Event()

    def handle_signal(signum: int, frame: object) -> None:
        if shutdown_requested.is_set():
            return
        shutdown_requested.set()
        print("Muse Sleep Lab Center: graceful shutdown requested", flush=True)
        threading.Thread(target=server.shutdown, daemon=True).start()

    old_int = signal.getsignal(signal.SIGINT)
    old_term = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    try:
        bound_host, bound_port = server.server_address[:2]
        bound_url = f"http://{bound_host}:{bound_port}"
        print(f"MUSE_SLEEP_LAB_URL={bound_url}", flush=True)
        print(f"Muse Sleep Lab Center: {bound_url}", flush=True)
        if os.environ.get("MUSE_SLEEP_LAB_LAUNCHED_BY_APP") != "1":
            print(f"Local API token: {server.local_token}", flush=True)
        if stale:
            print(f"Marked {len(stale)} stale recording session(s) failed after restart.")
        if repaired:
            print(f"Repaired artifacts for {len(repaired)} stale recording session(s).")
        if reconciled:
            print(f"Reconciled {len(reconciled)} terminal recording job(s).")
        if cancelled_jobs:
            print(f"Cancelled {len(cancelled_jobs)} interrupted background job(s).")
        server.serve_forever(poll_interval=0.2)
    finally:
        try:
            runtime.stop_all_recorders(force_exit_on_timeout=True)
        finally:
            try:
                signal.signal(signal.SIGINT, old_int)
                signal.signal(signal.SIGTERM, old_term)
            finally:
                server.server_close()
