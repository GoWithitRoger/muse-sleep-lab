import tempfile
import unittest
from pathlib import Path
from muse_sleep_lab.review_notes import ReviewConflict, read_notes, save_note

class ReviewNotesTests(unittest.TestCase):
    def test_history_survives_reload_and_conflicts_preserve_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / 'eeg.edf'
            raw.write_bytes(b'unchanged')
            first = save_note(root, {'epoch_index': 2, 'revision': 0, 'text': 'movement'})
            self.assertEqual(first['entries'][0]['onset_s'], 60)
            with self.assertRaises(ReviewConflict):
                save_note(root, {'epoch_index': 2, 'revision': 0, 'text': 'stale'})
            second = save_note(root, {'epoch_index': 2, 'revision': 1, 'text': 'revised observation'})
            self.assertEqual(len(read_notes(root)['entries']), 2)
            self.assertEqual(second['entries'][0]['text'], 'movement')
            self.assertEqual(raw.read_bytes(), b'unchanged')

    def test_invalid_input_and_existing_malformed_notes_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                save_note(root, {'epoch_index': True, 'revision': 0, 'text': 'no'})
            notes = root / 'review_annotations.json'
            notes.write_text('{broken')
            with self.assertRaises(ValueError):
                save_note(root, {'epoch_index': 0, 'revision': 0, 'text': 'no'})
            self.assertEqual(notes.read_text(), '{broken')
