import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from muse_sleep_lab.storage import Artifact, LabStore
from scripts.move_legacy_part_analysis import main, run

PROTECTED = [
    "brainflow_eeg.csv",
    "eeg.edf",
    "signal_quality.json",
    "metadata.json",
    "night_analysis.json",
    "night_report.html",
    "night_yasa_hypnogram.csv",
    "segments/segment_index.jsonl",
    "segments/default/brainflow_default_segment_000001.csv",
    # A night-analysis snapshot has its own hypnogram-named files; they are not session-level output.
    "partial_analysis/run1/hypnogram.csv",
    "aisleep_experiment_af8/analysis_aisleep_experiment.json",
]
LEGACY = ["hypnogram.csv", "analysis_yasa_baseline.json", "muse_heuristic_epochs.csv", "report.html", "aisleep_spike_hypnogram_AF8.csv"]


class MoveLegacyPartAnalysisTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "recordings"
        self.store = LabStore(self.root)
        self.session_dir = self.root / "part-1"
        self.store.create_session(
            session_id="part-1", label="part", board="synthetic", board_id=-1, preset=None,
            output_dir=self.session_dir, requested_duration_s=60, started_at="2026-01-01T00:00:00+00:00", status="finished",
        )
        for name in [*PROTECTED, *LEGACY]:
            path = self.session_dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"content of {name}", encoding="utf-8")
        for name in ["eeg.edf", "signal_quality.json", "hypnogram.csv", "analysis_yasa_baseline.json", "report.html", "night_analysis.json"]:
            self.store.add_artifact("part-1", Artifact(f"kind_{name}", str(self.session_dir / name)))
        self.store.add_artifact("part-1", Artifact("snapshot_hypnogram", str(self.session_dir / "partial_analysis/run1/hypnogram.csv")))

    def _artifact_names(self) -> list[str]:
        with sqlite3.connect(self.root / "muse_sleep_lab.sqlite3") as conn:
            return sorted(Path(row[0]).as_posix() for row in conn.execute("SELECT path FROM artifacts"))

    def test_dry_run_changes_nothing(self) -> None:
        before = self._artifact_names()
        result = run(self.root, apply=False, stamp="20260101")
        self.assertTrue(result["dry_run"])
        self.assertEqual(sorted(result["sessions"][0]["files"]), sorted(LEGACY))
        self.assertEqual(self._artifact_names(), before)
        self.assertTrue(all((self.session_dir / name).is_file() for name in LEGACY))
        self.assertFalse(any(self.root.glob("_legacy_part_analysis_backup_*")))

    def test_apply_moves_only_listed_files_and_is_idempotent(self) -> None:
        result = run(self.root, apply=True, stamp="20260101")
        backup = self.root / "_legacy_part_analysis_backup_20260101" / "part-1"
        self.assertEqual(sorted(path.name for path in backup.iterdir()), sorted(LEGACY))
        self.assertEqual((backup / "hypnogram.csv").read_text(encoding="utf-8"), "content of hypnogram.csv")
        for name in LEGACY:
            self.assertFalse((self.session_dir / name).exists(), name)
        for name in PROTECTED:
            self.assertEqual((self.session_dir / name).read_text(encoding="utf-8"), f"content of {name}")
        self.assertEqual(result["artifact_rows_removed"], 3)
        remaining = self._artifact_names()
        self.assertEqual(
            sorted(Path(path).name for path in remaining),
            ["eeg.edf", "hypnogram.csv", "night_analysis.json", "signal_quality.json"],
        )
        manifest = json.loads((self.session_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["session"]["artifacts"]), 4)

        again = run(self.root, apply=True, stamp="20260101")
        self.assertEqual(again["file_count"], 0)
        self.assertEqual(again["files_moved"], [])
        self.assertEqual(self._artifact_names(), remaining)

    def test_conflict_leaves_source_in_place_and_fails(self) -> None:
        backup = self.root / "_legacy_part_analysis_backup_20260101" / "part-1"
        backup.mkdir(parents=True)
        (backup / "hypnogram.csv").write_text("older backup", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            status = main(["--recordings-dir", str(self.root), "--apply"], today=datetime(2026, 1, 1))
        self.assertEqual(status, 1)
        self.assertEqual((self.session_dir / "hypnogram.csv").read_text(encoding="utf-8"), "content of hypnogram.csv")
        self.assertEqual((backup / "hypnogram.csv").read_text(encoding="utf-8"), "older backup")


if __name__ == "__main__":
    unittest.main()
