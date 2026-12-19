from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import mne
import numpy as np

from muse_sleep_lab import scoring
from muse_sleep_lab.capture_materialization import CaptureMaterialization
from muse_sleep_lab.scorer_schema import validate_scorer_result
from muse_sleep_lab.night_analysis import (
    _append_union_gaps,
    _attach_current_aisleep,
    _gaps_for_intervals,
    _map_hypnogram,
    _map_whole_night,
    reaggregate_cached_night_analysis,
    run_night_analysis,
)


def _snapshot(path: Path, *, quality: dict | None = None) -> CaptureMaterialization:
    path.mkdir(parents=True, exist_ok=True)
    (path / "metadata.json").write_text(json.dumps({"channel_map": {"default": {"eeg_channels": [1, 2]}}}), encoding="utf-8")
    if quality is not None:
        (path / "signal_quality.json").write_text(json.dumps(quality), encoding="utf-8")
    return CaptureMaterialization(
        path=path,
        source_session_dir=path.parent,
        created_at="2026-09-09T00:00:00+00:00",
        outputs={},
        segment_counts={"default": 1, "auxiliary": 0, "ancillary": 0},
        sample_count=256,
        provenance={"kind": "analysis_snapshot"},
    )


class _Store:
    def __init__(self, base_dir: Path, night: dict):
        self.base_dir = base_dir
        self.night = night

    def get_logical_night(self, night_id: str) -> dict:
        del night_id
        return self.night


class NightAnalysisTests(unittest.TestCase):
    def test_excluded_part_is_preserved_without_capture_or_metadata_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "excluded"
            source.mkdir()
            store = _Store(
                root,
                {
                    "id": "night-excluded",
                    "started_at": "2026-09-09T00:00:00+00:00",
                    "part_session_ids": ["excluded"],
                    "part_summaries": [{
                        "id": "excluded",
                        "output_dir": str(source),
                        "status": "failed",
                        "verified_recorded_duration_s": 12.5,
                        "analysis_exclusion_reason": "redundant concurrent startup",
                    }],
                },
            )
            with mock.patch("muse_sleep_lab.night_analysis.materialize_capture_for_analysis") as materialize:
                result = run_night_analysis(store, "night-excluded")
            materialize.assert_not_called()
            part = result["parts"][0]
            self.assertEqual(part["status"], "excluded")
            self.assertEqual(part["captured_duration_s"], 0.0)
            self.assertEqual(part["raw_capture_duration_s"], 12.5)
            self.assertEqual(result["summary"]["captured_duration_s"], 0.0)
            self.assertEqual(result["summary"]["gap_duration_s"], 0.0)
            self.assertEqual(result["summary"]["excluded_part_count"], 1)

    def test_reaggregate_requires_cached_whole_night_staging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result_path = Path(tmp) / "night_analysis.json"
            result_path.write_text(json.dumps({"night_id": "night", "parts": [], "whole_night_scoring": {"status": "failed"}}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "analyzed before whole-night staging; re-run night analysis"):
                reaggregate_cached_night_analysis(result_path)

    def test_union_gap_ignores_excluded_empty_and_overlapping_spans(self) -> None:
        gaps: list[dict] = []
        _append_union_gaps([
            {"session_id": "one", "wall_start_s": 0.0, "wall_end_s": 30.0},
            {"session_id": "excluded", "wall_start_s": None, "wall_end_s": None},
            {"session_id": "two", "wall_start_s": 20.0, "wall_end_s": 40.0},
            {"session_id": "three", "wall_start_s": 60.0, "wall_end_s": 90.0},
        ], gaps)
        self.assertEqual(gaps, [{"part_session_id": "three", "onset_s": 40.0, "duration_s": 20.0, "reason": "inter_part_gap"}])

    def test_cached_reaggregate_keeps_unrecorded_time_before_first_capture(self) -> None:
        # Regenerating from cache must report the same window edges as a
        # fresh run; otherwise the missing start of the night disappears.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "part"
            snapshot = root / "snapshot"
            (source / "segments").mkdir(parents=True)
            snapshot.mkdir()
            (source / "segments" / "segment_index.jsonl").write_text(
                json.dumps({"stream_kind": "default", "complete": True, "segment_index": 1, "sample_count": 60 * 256, "sample_rate_hz": 256, "first_brainflow_timestamp": 0.0}) + "\n",
                encoding="utf-8",
            )
            result_path = root / "night_analysis.json"
            hypnogram_csv = root / "night_yasa_hypnogram.csv"
            hypnogram_csv.write_text("onset,duration,stage,confidence\n0,30,WAKE,0.9\n30,30,N2,0.8\n", encoding="utf-8")
            result_path.write_text(json.dumps({
                "whole_night_scoring": {
                    "status": "done",
                    "hypnogram_csv": str(hypnogram_csv),
                    "parts": [{"session_id": "part", "compressed_start_s": 0.0, "duration_s": 60.0}],
                },
                "night_id": "night",
                "night_started_at": "2026-09-09T00:00:00+00:00",
                "night_stopped_at": "2026-09-09T00:10:00+00:00",
                "parts": [{
                    "session_id": "part",
                    "status": "done",
                    "started_at": "2026-09-09T00:02:00+00:00",
                    "output_dir": str(source),
                    "analysis_session_dir": str(snapshot),
                }],
            }), encoding="utf-8")

            result = reaggregate_cached_night_analysis(result_path)

        edges = {gap["reason"]: gap for gap in result["gaps"] if gap["part_session_id"] is None}
        self.assertEqual(edges["before_first_capture"]["onset_s"], 0.0)
        self.assertEqual(edges["before_first_capture"]["duration_s"], 120.0)
        self.assertEqual(edges["after_last_capture"]["onset_s"], 180.0)
        self.assertEqual(edges["after_last_capture"]["duration_s"], 420.0)

    def test_stale_aisleep_attachment_is_removed_on_membership_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "night_aisleep.json"
            path.write_text(json.dumps({"part_session_ids": ["old-part"], "stage_minutes": {"N2": 1.0}}), encoding="utf-8")
            result = {"night_id": "night", "part_session_ids": ["new-part"], "aisleep_experiment": {"stale": True}}
            _attach_current_aisleep(result, path)
            self.assertNotIn("aisleep_experiment", result)

    def test_active_part_is_rejected_before_materialization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = _Store(
                root,
                {
                    "id": "night-active",
                    "part_session_ids": ["active"],
                    "part_summaries": [{"id": "active", "output_dir": str(root / "active"), "status": "recording"}],
                },
            )
            with mock.patch("muse_sleep_lab.night_analysis.materialize_capture_for_analysis") as materialize:
                result = run_night_analysis(store, "night-active")
            materialize.assert_not_called()
            self.assertEqual(result["status"], "failed")
            self.assertIn("active recording parts", result["errors"][0]["error"])

    def test_mapping_preserves_internal_gap_and_excludes_padded_tail(self) -> None:
        intervals = [
            {"wall_start_s": 0.0, "wall_end_s": 30.0, "duration_s": 30.0},
            {"wall_start_s": 90.0, "wall_end_s": 120.0, "duration_s": 30.0},
        ]
        rows, scored = _map_hypnogram(
            [{"onset_s": 0.0, "duration_s": 30.0, "stage": "WAKE", "confidence": 0.9},
             {"onset_s": 30.0, "duration_s": 30.0, "stage": "N2", "confidence": 0.8}],
            intervals,
            "part",
        )
        self.assertEqual(scored, 60.0)
        self.assertFalse(rows[0]["uncertain"])
        self.assertFalse(rows[1]["uncertain"])
        rows, scored = _map_hypnogram(
            [{"onset_s": 0.0, "duration_s": 60.0, "stage": "N2", "confidence": 0.8}],
            intervals,
            "part",
        )
        self.assertEqual(scored, 60.0)
        self.assertTrue(rows[0]["uncertain"])
        self.assertEqual(rows[0]["gap_seconds"], 60.0)

        padded_rows, padded_scored = _map_hypnogram(
            [{"onset_s": 0.0, "duration_s": 30.0, "stage": "WAKE", "confidence": 0.9}],
            [{"wall_start_s": 0.0, "wall_end_s": 28.0, "duration_s": 28.0}],
            "part",
        )
        self.assertEqual(padded_rows, [])
        self.assertEqual(padded_scored, 0.0)

    def test_mapping_clips_duplicate_overlapping_segment(self) -> None:
        intervals = [
            {"wall_start_s": 0.0, "wall_end_s": 30.0, "duration_s": 30.0},
            {"wall_start_s": 30.0, "wall_end_s": 45.0, "duration_s": 15.0},
        ]
        rows, scored = _map_hypnogram(
            [{"onset_s": 0.0, "duration_s": 45.0, "stage": "N2", "confidence": 0.8}],
            intervals,
            "part",
        )
        self.assertEqual(scored, 45.0)
        self.assertEqual(rows[0]["covered_duration_s"], 45.0)

    def test_sample_jitter_does_not_become_a_dropout(self) -> None:
        intervals = [
            {"wall_start_s": 0.0, "wall_end_s": 30.0, "duration_s": 30.0},
            {"wall_start_s": 30.0025, "wall_end_s": 60.0025, "duration_s": 30.0},
        ]
        rows, scored = _map_hypnogram(
            [{"onset_s": 0.0, "duration_s": 60.0, "stage": "N2", "confidence": 0.8}],
            intervals,
            "part",
        )
        self.assertEqual(scored, 60.0)
        self.assertFalse(rows[0]["uncertain"])

    def test_gap_under_one_second_is_jitter_but_two_seconds_is_a_gap(self) -> None:
        def intervals(gap_s: float) -> list[dict]:
            return [
                {"wall_start_s": 0.0, "wall_end_s": 30.0, "duration_s": 30.0},
                {"wall_start_s": 30.0 + gap_s, "wall_end_s": 60.0 + gap_s, "duration_s": 30.0},
            ]

        epoch = [{"onset_s": 0.0, "duration_s": 60.0, "stage": "N2", "confidence": 0.8}]
        jittered, _ = _map_hypnogram(epoch, intervals(0.5), "part")
        self.assertFalse(jittered[0]["uncertain"])
        self.assertEqual(_gaps_for_intervals(intervals(0.5), "part"), [])
        dropped, _ = _map_hypnogram(epoch, intervals(2.0), "part")
        self.assertTrue(dropped[0]["uncertain"])
        self.assertEqual(len(_gaps_for_intervals(intervals(2.0), "part")), 1)

    def test_whole_night_row_belongs_to_exactly_one_span_with_wide_gap_tolerance(self) -> None:
        # Spans sit on a 30 s grid. The gap tolerance (1 s) must not decide
        # which span owns a row, or boundary rows would be claimed twice.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parts = []
            for session_id, offset in (("one", 0.0), ("two", 60.0)):
                source = root / session_id
                (source / "segments").mkdir(parents=True)
                (source / "segments" / "segment_index.jsonl").write_text(
                    json.dumps({"stream_kind": "default", "complete": True, "segment_index": 1, "sample_count": 60 * 256, "sample_rate_hz": 256, "first_brainflow_timestamp": 0.0}) + "\n",
                    encoding="utf-8",
                )
                parts.append({"session_id": session_id, "status": "done", "wall_start_s": offset, "part_offset_s": offset, "captured_duration_s": 60.0, "source_session_dir": str(source)})
            rows = [{"onset_s": float(index * 30), "duration_s": 30.0, "stage": "N2", "confidence": 0.9} for index in range(4)]
            spans = [{"session_id": "one", "compressed_start_s": 0.0, "duration_s": 60.0}, {"session_id": "two", "compressed_start_s": 60.0, "duration_s": 60.0}]
            mapped = _map_whole_night(rows, parts, spans)
        self.assertEqual([(row["part_session_id"], row["onset_s"]) for row in mapped], [("one", 0.0), ("one", 30.0), ("two", 60.0), ("two", 90.0)])

    def test_keeps_failed_part_and_preserves_inter_part_gap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            part_one = root / "part-one"
            part_two = root / "part-two"
            for path, session_id, samples in ((part_one, "part-one", 60 * 256), (part_two, "part-two", 30 * 256)):
                index_dir = path / "segments" / "default"
                index_dir.mkdir(parents=True)
                (path / "metadata.json").write_text(json.dumps({"session_id": session_id, "board_id": -1}), encoding="utf-8")
                row = {
                    "session_id": session_id,
                    "board_id": -1,
                    "stream_kind": "default",
                    "segment_index": 1,
                    "relative_path": "segments/default/brainflow_default_segment_000001.csv",
                    "complete": True,
                    "sample_count": samples,
                    "sample_rate_hz": 256,
                    "elapsed_start_s": 0,
                    "elapsed_end_s": samples / 256,
                }
                (path / "segments" / "segment_index.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
            snapshots = [_snapshot(root / "snap-one"), _snapshot(root / "snap-two")]
            store = _Store(
                root,
                {
                    "id": "night-1",
                    "started_at": "2026-09-09T00:00:00+00:00",
                    "part_session_ids": ["part-one", "part-two"],
                    "part_summaries": [
                        {"id": "part-one", "output_dir": str(part_one), "status": "failed", "started_at": "2026-09-09T00:00:00+00:00"},
                        {"id": "part-two", "output_dir": str(part_two), "status": "finished", "started_at": "2026-09-09T00:02:00+00:00"},
                    ],
                },
            )

            progress: list[tuple[int, int, str]] = []
            with mock.patch("muse_sleep_lab.night_analysis.materialize_capture_for_analysis", side_effect=snapshots):
                result = run_night_analysis(store, "night-1", on_progress=lambda *args: progress.append(args))

            # The snapshots have no EDF, so whole-night staging cannot run:
            # the night fails loudly and the superseded per-part rows are not
            # kept as a hypnogram.
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["hypnogram"], [])
            self.assertTrue(result["error"].startswith("Whole-night staging failed: "))
            self.assertTrue(result["error"].endswith("Re-run night analysis after fixing the cause."))
            self.assertEqual(result["part_session_ids"], ["part-one", "part-two"])
            self.assertEqual(result["summary"]["captured_duration_s"], 90.0)
            self.assertEqual(result["summary"]["gap_duration_s"], 60.0)
            self.assertTrue(any(gap["reason"] == "inter_part_gap" for gap in result["gaps"]))
            # Materialized parts whose night could not be staged are partial, not done.
            self.assertEqual([part["status"] for part in result["parts"]], ["partial", "partial"])
            self.assertEqual([[error["stage"] for error in part["errors"]] for part in result["parts"]], [["whole_night_scoring"]] * 2)
            self.assertTrue(Path(result["outputs"]["night_analysis_json"]).is_file())
            self.assertTrue(Path(result["outputs"]["night_report_html"]).is_file())
            self.assertEqual(progress[0][:2], (0, 2))
            self.assertEqual(progress[-1][:2], (2, 2))

    def _whole_night_fixture(self, root: Path, specs: list[tuple[str, str, int, list[str]]]) -> tuple[_Store, list[CaptureMaterialization]]:
        """Write parts as (session_id, started_at, seconds, channels) with real EDF snapshots."""

        rng = np.random.default_rng(7)
        snapshots = []
        for session_id, _, seconds, channels in specs:
            source = root / session_id
            (source / "segments").mkdir(parents=True)
            (source / "segments" / "segment_index.jsonl").write_text(
                json.dumps({"stream_kind": "default", "complete": True, "segment_index": 1, "sample_count": seconds * 256, "sample_rate_hz": 256, "first_brainflow_timestamp": 0.0}) + "\n",
                encoding="utf-8",
            )
            snapshot = _snapshot(root / f"snap-{session_id}")
            signals_uv = rng.normal(0, 20, size=(len(channels), seconds * 256))
            if "AF7" in channels:
                signals_uv[channels.index("AF7")] = 900.0 * np.sign(rng.normal(size=seconds * 256))  # AF7 saturated throughout
            raw = mne.io.RawArray(signals_uv * 1e-6, mne.create_info(channels, 256, "eeg"), verbose=False)
            raw.export(snapshot.path / "eeg.edf", fmt="edf", overwrite=True, verbose=False)
            snapshots.append(snapshot)
        store = _Store(root, {
            "id": "night",
            "started_at": "2026-09-09T00:00:00+00:00",
            "part_session_ids": [spec[0] for spec in specs],
            "part_summaries": [{"id": session_id, "output_dir": str(root / session_id), "status": "finished", "started_at": started} for session_id, started, _, _ in specs],
        })
        return store, snapshots

    def _run_fixture_night(self, store: _Store, snapshots: list[CaptureMaterialization]) -> tuple[dict, mock.MagicMock]:
        with (
            mock.patch("muse_sleep_lab.night_analysis.materialize_capture_for_analysis", side_effect=snapshots),
            mock.patch("muse_sleep_lab.night_analysis.stage_continuous_muse_eeg", wraps=scoring.stage_continuous_muse_eeg) as stage,
        ):
            return run_night_analysis(store, "night"), stage

    def test_whole_night_is_scored_once_and_mapped_across_part_gap(self) -> None:
        # YASA's time-of-night and recording-normalized features break when
        # each recorder part is scored alone, so all parts must be staged as
        # one recording and then mapped back onto wall time around gaps.
        four = ["TP9", "AF7", "AF8", "TP10"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store, snapshots = self._whole_night_fixture(root, [
                ("part-one", "2026-09-09T00:00:00+00:00", 360, four),
                ("part-two", "2026-09-09T00:08:00+00:00", 360, four),
            ])
            raw = mne.io.read_raw_edf(snapshots[1].path / "eeg.edf", preload=True, verbose=False)
            data = raw.get_data()
            data[0, : 60 * 256] = 900e-6  # TP9 flat-saturated for part two's first two epochs
            mne.io.RawArray(data, raw.info, verbose=False).export(snapshots[1].path / "eeg.edf", fmt="edf", overwrite=True, verbose=False)
            result, stage = self._run_fixture_night(store, snapshots)
            rebuilt = reaggregate_cached_night_analysis(result["outputs"]["night_analysis_json"])

        stage.assert_called_once()
        self.assertEqual({len(values) for values in stage.call_args.args[0].values()}, {2 * 360 * 256})
        whole_night = result["whole_night_scoring"]
        validate_scorer_result(whole_night)
        self.assertEqual(whole_night["input"]["eeg_derivation"], "AF8-TP9")
        self.assertIsNone(whole_night["input"]["eog_derivation"])
        self.assertEqual(whole_night["quality_flags"]["artifact_epoch_count"], 2)
        rows = result["hypnogram"]
        self.assertEqual(len(rows), 24)
        second = [row for row in rows if row["part_session_id"] == "part-two"]
        self.assertEqual(second[0]["onset_s"], 480.0)
        self.assertEqual([row["stage"] for row in second[:2]], ["ART", "ART"])
        self.assertIsNone(second[0]["confidence"])
        self.assertNotIn("ART", {row["stage"] for row in second[2:]})
        self.assertEqual(result["parts"][1]["scored_duration_s"], 300.0)
        self.assertEqual(result["summary"]["scored_duration_s"], 660.0)
        self.assertEqual(
            [(row["part_session_id"], row["onset_s"], row["stage"]) for row in rebuilt["hypnogram"]],
            [(row["part_session_id"], row["onset_s"], row["stage"]) for row in rows],
        )
        self.assertEqual([part["scored_duration_s"] for part in rebuilt["parts"]], [part["scored_duration_s"] for part in result["parts"]])

    def test_whole_night_epochs_never_span_two_parts(self) -> None:
        # Parts rarely end on an epoch boundary; an epoch built from the tail
        # of one recording and the head of the next is not a real 30 s of EEG.
        four = ["TP9", "AF7", "AF8", "TP10"]
        with tempfile.TemporaryDirectory() as tmp:
            store, snapshots = self._whole_night_fixture(Path(tmp), [
                ("part-one", "2026-09-09T00:00:00+00:00", 335, four),
                ("part-two", "2026-09-09T00:08:00+00:00", 325, four),
            ])
            result, _ = self._run_fixture_night(store, snapshots)

        rows = result["hypnogram"]
        self.assertEqual([part["duration_s"] for part in result["whole_night_scoring"]["parts"]], [330.0, 300.0])
        self.assertEqual(len(rows), 21)
        self.assertTrue(all(len(row["wall_spans"]) == 1 and not row["uncertain"] for row in rows))
        self.assertEqual([row["part_session_id"] for row in rows].count("part-two"), 10)
        self.assertEqual(result["parts"][0]["unscored_duration_s"], 5.0)

    def test_mismatched_part_is_reported_unscored_and_cannot_steer_the_night(self) -> None:
        # The odd part comes first; it must not become the reference that
        # excludes the rest of the night, and it must not count as scored.
        four = ["TP9", "AF7", "AF8", "TP10"]
        with tempfile.TemporaryDirectory() as tmp:
            store, snapshots = self._whole_night_fixture(Path(tmp), [
                ("odd", "2026-09-09T00:00:00+00:00", 120, ["TP9", "AF8", "TP10"]),
                ("part-one", "2026-09-09T00:03:00+00:00", 360, four),
                ("part-two", "2026-09-09T00:10:00+00:00", 360, four),
            ])
            result, _ = self._run_fixture_night(store, snapshots)
            for _ in range(3):
                rebuilt = reaggregate_cached_night_analysis(result["outputs"]["night_analysis_json"])

        whole_night = result["whole_night_scoring"]
        self.assertEqual([span["session_id"] for span in whole_night["parts"]], ["part-one", "part-two"])
        for night in (result, rebuilt):
            odd_part = night["parts"][0]
            self.assertEqual(odd_part["status"], "partial")
            self.assertEqual(sum(1 for error in odd_part["errors"] if error["stage"] == "whole_night_scoring"), 1)
            self.assertIsNone(odd_part["quality"]["mean_confidence"])
            self.assertEqual(night["status"], "partial")
            self.assertTrue(night["quality"]["review_recommended"])
        self.assertEqual(whole_night["errors"][0]["part_session_id"], "odd")
        self.assertEqual(whole_night["errors"][0]["reason"], "mismatched_input")
        odd = result["parts"][0]
        self.assertEqual(odd["scored_duration_s"], 0.0)
        self.assertEqual(odd["unscored_duration_s"], 120.0)
        self.assertNotIn("odd", {row["part_session_id"] for row in result["hypnogram"]})
        self.assertEqual(result["summary"]["scored_duration_s"], sum(row["covered_duration_s"] for row in result["hypnogram"] if row["stage"] != "ART"))

    def test_cached_rebuild_after_part_leaves_night_keeps_other_parts_in_place(self) -> None:
        # Removing an early part must not slide later parts' stages onto the
        # wrong wall time.
        four = ["TP9", "AF7", "AF8", "TP10"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store, snapshots = self._whole_night_fixture(root, [
                ("part-one", "2026-09-09T00:00:00+00:00", 300, four),
                ("part-two", "2026-09-09T00:08:00+00:00", 360, four),
            ])
            raw = mne.io.read_raw_edf(snapshots[0].path / "eeg.edf", preload=True, verbose=False)
            data = raw.get_data()
            data[0, :] = 900e-6  # part one is all artifact, so misplaced epochs are visible
            mne.io.RawArray(data, raw.info, verbose=False).export(snapshots[0].path / "eeg.edf", fmt="edf", overwrite=True, verbose=False)
            result, _ = self._run_fixture_night(store, snapshots)
            store.night = {**store.night, "part_session_ids": ["part-two"], "part_summaries": store.night["part_summaries"][1:]}
            rebuilt = reaggregate_cached_night_analysis(result["outputs"]["night_analysis_json"], store)

        original_two = [(row["onset_s"], row["stage"]) for row in result["hypnogram"] if row["part_session_id"] == "part-two"]
        self.assertNotIn("ART", {stage for _, stage in original_two})
        self.assertEqual({row["part_session_id"] for row in rebuilt["hypnogram"]}, {"part-two"})
        self.assertEqual([(row["onset_s"], row["stage"]) for row in rebuilt["hypnogram"]], original_two)
        self.assertEqual(rebuilt["parts"][0]["scored_duration_s"], result["parts"][1]["scored_duration_s"])

    def test_parts_are_only_materialized_and_status_comes_from_the_whole_night_mapping(self) -> None:
        # Staging parts one at a time was the superseded pipeline. Exactly one
        # YASA run may happen per night, and no per-part scorer output may
        # appear in a snapshot or decide a part's status.
        four = ["TP9", "AF7", "AF8", "TP10"]
        with tempfile.TemporaryDirectory() as tmp:
            store, snapshots = self._whole_night_fixture(Path(tmp), [
                ("odd", "2026-09-09T00:00:00+00:00", 120, ["TP9", "AF8", "TP10"]),
                ("part-one", "2026-09-09T00:03:00+00:00", 360, four),
                ("part-two", "2026-09-09T00:10:00+00:00", 360, four),
            ])
            with mock.patch("muse_sleep_lab.scoring.yasa.SleepStaging", wraps=scoring.yasa.SleepStaging) as staging:
                result, _ = self._run_fixture_night(store, snapshots)
            snapshot_files = [sorted(path.name for path in snapshot.path.iterdir()) for snapshot in snapshots]

        staging.assert_called_once()
        self.assertEqual(snapshot_files, [["eeg.edf", "metadata.json"]] * 3)
        parts = {part["session_id"]: part for part in result["parts"]}
        self.assertEqual({key: part["status"] for key, part in parts.items()}, {"odd": "partial", "part-one": "done", "part-two": "done"})
        self.assertTrue(all("eeg_channel" not in part and "steps" not in part and "hypnogram_rows" not in part for part in parts.values()))
        self.assertEqual(parts["part-one"]["scored_duration_s"], 360.0)
        self.assertEqual(result["summary"]["successful_part_count"], 2)
        self.assertEqual(sorted({row["part_session_id"] for row in result["hypnogram"]}), ["part-one", "part-two"])


if __name__ == "__main__":
    unittest.main()
