import tempfile
import unittest
import json
from pathlib import Path

from muse_sleep_lab.storage import LabStore


class NightMembershipTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = LabStore(self.temp.name)

    def part(self, name, hour, board="muse-s", status="failed"):
        self.store.create_session(session_id=name, label="sleep", board=board,
                                  board_id=39, preset="p61", output_dir=Path(self.temp.name) / name,
                                  requested_duration_s=None, started_at=f"2026-09-09T{hour:02}:00:00+00:00", status=status)
        return name

    def test_merge_preserves_capture_states_and_persists_across_store_reopen(self):
        early, late = self.part("early", 3), self.part("late", 6)
        merged = self.store.merge_logical_nights(late, [early])
        self.assertEqual(merged["id"], late)
        self.assertEqual(merged["part_session_ids"], [early, late])
        reopened = LabStore(self.temp.name)
        self.assertEqual(len(reopened.list_logical_nights()), 1)
        self.assertEqual(reopened.get_session(early)["status"], "failed")
        self.assertEqual(reopened.get_logical_night(late)["membership_source"], "explicit")

    def test_active_or_different_device_nights_cannot_be_combined(self):
        first = self.part("first", 3)
        active = self.part("active", 4, status="recording")
        with self.assertRaisesRegex(ValueError, "End recording"):
            self.store.merge_logical_nights(first, [active])
        other = self.part("other", 5, board="synthetic")
        with self.assertRaisesRegex(ValueError, "same board"):
            self.store.merge_logical_nights(first, [other])
        self.assertEqual(len(self.store.list_logical_nights()), 3)

    def test_merge_includes_entire_restart_chains(self):
        first, retry, later = self.part("first", 3), self.part("retry", 4), self.part("later", 6)
        self.store.upsert_job(job_id=f"{first}:record", session_id=first, kind="recording", lane="acquisition", title="Recording", status="failed", result={"restarted_as": retry})
        merged = self.store.merge_logical_nights(first, [later])
        self.assertEqual(merged["part_session_ids"], [first, retry, later])

    def test_analysis_exclusion_persists_without_discarding_raw_part(self):
        root, redundant = self.part("root", 3), self.part("redundant", 4)
        for name, seconds in ((root, 10.0), (redundant, 8.7)):
            output = Path(self.temp.name) / name
            (output / "metadata.json").write_text(json.dumps({"capture_summary": {"eeg_capture_duration_s": seconds}}))
        self.store.merge_logical_nights(root, [redundant])
        self.store.set_night_membership_exclusion(redundant, "redundant concurrent startup capture; overlapping durable EEG")
        merged = self.store.get_logical_night(root)
        self.assertEqual(merged["part_count"], 2)
        self.assertAlmostEqual(merged["recorded_duration_s"], 10.0)
        excluded = next(part for part in merged["part_summaries"] if part["id"] == redundant)
        self.assertAlmostEqual(excluded["verified_recorded_duration_s"], 8.7)
        self.assertIn("redundant concurrent startup", excluded["analysis_exclusion_reason"])
        reopened = LabStore(self.temp.name)
        self.assertEqual(reopened.get_logical_night(root)["recorded_duration_s"], 10.0)
        later = self.part("later", 5)
        reopened.merge_logical_nights(root, [later])
        excluded = next(part for part in reopened.get_logical_night(root)["part_summaries"] if part["id"] == redundant)
        self.assertIn("redundant concurrent startup", excluded["analysis_exclusion_reason"])


if __name__ == "__main__":
    unittest.main()
