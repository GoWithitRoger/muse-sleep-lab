from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest import mock

import muse_sleep_lab.recording as recording_module
from muse_sleep_lab.recording import RecorderConfig, record_session
from muse_sleep_lab.storage import LabStore


class _FakeBoard:
    def prepare_session(self) -> None: pass
    def start_stream(self, num_samples: int) -> None: del num_samples
    def stop_stream(self) -> None: pass
    def release_session(self) -> None: pass
    def is_prepared(self) -> bool: return True


class RecordingStartupDrainTests(unittest.TestCase):
    def test_record_session_retries_empty_initial_drain_before_normal_cadence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LabStore(Path(tmp) / "recordings")
            stop_event = Event()
            drain_elapsed: list[float] = []

            def fake_monotonic() -> float:
                fake_monotonic.now += 0.25
                return fake_monotonic.now

            fake_monotonic.now = -0.25  # type: ignore[attr-defined]

            def fake_drain(**kwargs: object) -> dict[str, object]:
                drain_elapsed.append(float(kwargs["elapsed"]))
                if len(drain_elapsed) == 1:
                    return {"default_index": 0, "auxiliary_index": 0, "ancillary_index": 0,
                            "default_paths": [], "auxiliary_paths": [], "ancillary_paths": [],
                            "default_sample_count": 0, "auxiliary_sample_count": 0,
                            "ancillary_sample_count": 0, "default_last_timestamp": None}
                if len(drain_elapsed) >= 3:
                    stop_event.set()
                return {"default_index": len(drain_elapsed), "auxiliary_index": 0, "ancillary_index": 0,
                        "default_paths": [], "auxiliary_paths": [], "ancillary_paths": [],
                        "default_sample_count": 2_340, "auxiliary_sample_count": 0,
                        "ancillary_sample_count": 0, "default_last_timestamp": 1.0}

            config = RecorderConfig(session_id="startup-retry", label="startup-retry", board="muse-s",
                                    output_dir=store.base_dir, run_until_stopped=True, checkpoint_interval_s=10.0)
            with (mock.patch.object(recording_module, "_create_recording_board", return_value=_FakeBoard()),
                  mock.patch.object(recording_module, "_drain_and_write_segments", side_effect=fake_drain),
                  mock.patch.object(recording_module, "_complete_segment_paths",
                                    return_value={"default": [], "auxiliary": [], "ancillary": []}),
                  mock.patch.object(recording_module, "_write_recording_artifacts", return_value={}),
                  mock.patch.object(recording_module, "_write_metadata"),
                  mock.patch.object(recording_module, "reconcile_segment_integrity"),
                  mock.patch.object(recording_module, "assembly_heartbeat"),
                  mock.patch.object(recording_module, "complete_assembly_heartbeat"),
                  mock.patch.object(recording_module.time, "monotonic", side_effect=fake_monotonic),
                  mock.patch.object(recording_module.time, "sleep")):
                result = record_session(config, store, stop_event)

            self.assertEqual(result["status"], "failed")
            self.assertGreaterEqual(len(drain_elapsed), 3)
            self.assertLessEqual(drain_elapsed[1] - drain_elapsed[0], 1.5)
            self.assertGreaterEqual(drain_elapsed[2] - drain_elapsed[1], 9.0)


if __name__ == "__main__":
    unittest.main()
