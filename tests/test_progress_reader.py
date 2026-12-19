import json
import tempfile
import unittest
from pathlib import Path

from muse_sleep_lab.progress_reader import RecorderProgressReader


class RecorderProgressReaderTests(unittest.TestCase):
    def test_incremental_log_and_index_parsing_preserves_incomplete_lines(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            session = Path(raw_dir)
            log = session / "record_worker.log"
            index = session / "segments" / "segment_index.jsonl"
            index.parent.mkdir()
            log.write_text("Found Muse ", encoding="utf-8")
            index.write_text(json.dumps({"stream_kind": "default", "segment_index": 1}), encoding="utf-8")
            reader = RecorderProgressReader(session, log)
            first = reader.read()
            self.assertFalse(first["has_found_muse_device"])
            self.assertTrue(first["has_durable_segments"])
            log.write_text("Found Muse device\nStream started\n", encoding="utf-8")
            with index.open("a", encoding="utf-8") as handle:
                handle.write("\n" + json.dumps({"stream_kind": "default", "segment_index": 2, "sample_count": 20}))
            second = reader.read()
            self.assertTrue(second["has_found_muse_device"])
            self.assertTrue(second["has_stream_started"])
            self.assertEqual(second["default_signature"], ("default_segments", 1, 1, 0))
            with index.open("a", encoding="utf-8") as handle:
                handle.write("\n")
            self.assertEqual(reader.read()["default_signature"], ("default_segments", 2, 2, 20))

    def test_atomic_replacement_and_truncation_reset_previous_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            session = Path(raw_dir)
            log = session / "record_worker.log"
            index = session / "segments" / "segment_index.jsonl"
            index.parent.mkdir()
            log.write_text("Found Muse device\n", encoding="utf-8")
            index.write_text(json.dumps({"stream_kind": "default", "segment_index": 3, "sample_count": 30}) + "\n", encoding="utf-8")
            reader = RecorderProgressReader(session, log)
            self.assertEqual(reader.read()["default_signature"], ("default_segments", 1, 3, 30))
            replacement = session / "replacement.jsonl"
            replacement.write_text(json.dumps({"stream_kind": "default", "segment_index": 1, "sample_count": 5}) + "\n", encoding="utf-8")
            replacement.replace(index)
            log.write_text("", encoding="utf-8")
            state = reader.read()
            self.assertEqual(state["default_signature"], ("default_segments", 1, 1, 5))
            self.assertFalse(state["has_found_muse_device"])

    def test_malformed_complete_index_row_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            session = Path(raw_dir)
            log = session / "record_worker.log"
            index = session / "segments" / "segment_index.jsonl"
            index.parent.mkdir()
            log.touch()
            index.write_text("not json\n" + json.dumps({"stream_kind": "auxiliary", "segment_index": 9}) + "\n", encoding="utf-8")
            state = RecorderProgressReader(session, log).read()
            self.assertTrue(state["has_durable_segments"])
            self.assertIsNone(state["default_signature"])


if __name__ == "__main__":
    unittest.main()
