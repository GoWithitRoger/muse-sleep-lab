import unittest

from muse_sleep_lab.results_summary import canonical_stage
from muse_sleep_lab.stages import normalize_stage


class StageVocabularyTests(unittest.TestCase):
    def test_scorer_aliases_map_to_canonical_stages_and_unscored_labels_do_not(self) -> None:
        self.assertEqual(normalize_stage("W"), "WAKE")
        self.assertEqual(normalize_stage(" r "), "REM")
        self.assertEqual(normalize_stage("n2"), "N2")
        for label in ("ART", "UNS", "", None, "S0"):
            self.assertIsNone(normalize_stage(label))

    def test_results_summary_keeps_its_w_spelling(self) -> None:
        self.assertEqual([canonical_stage(label) for label in ("WAKE", "W", "R", "ART")], ["W", "W", "REM", "?"])


if __name__ == "__main__":
    unittest.main()
