import unittest

from muse_sleep_lab.night_report import render_night_report, _ticks, _night_end


class NightReportRenderTests(unittest.TestCase):
    def test_aisleep_result_remains_experimental(self):
        report = render_night_report({"aisleep_experiment": {"channel": "AF8", "scored_duration_s": 30, "stage_minutes": {"N2": .5}, "hypnogram": [{"stage": "N2", "wall_spans": [{"onset_s": 0, "duration_s": 30}]}], "notes": ["Numerical <warning>"]}})
        self.assertIn("AISleep experiment · AF8", report)
        self.assertIn("accuracy unverified", report)
        self.assertIn("Numerical &lt;warning&gt;", report)

    def test_user_disputed_staging_has_explicit_warning(self):
        report = render_night_report({"stage_validation": {"status": "user_disputed", "message": "Waking is overestimated <user report>"}})
        self.assertIn("Sleep staging unreliable.", report)
        self.assertIn("Waking is overestimated &lt;user report&gt;", report)

    def test_methods_are_distinguished_and_per_part_comparison_is_absent(self):
        report = render_night_report({"parts": [{"analysis_exclusion_reason": "Concurrent duplicate", "session_id": "duplicate"}]})
        self.assertIn("Machine learning · YASA", report)
        self.assertIn("AISleep · experimental", report)
        self.assertNotIn("Muse signal heuristic", report)
        self.assertNotIn("Deterministic Muse", report)
        self.assertIn("Excluded duplicate attempts · 1 parts", report)
        # Per-part channel numbers are superseded by the whole-night scoring.
        self.assertNotIn("Channel comparison", report)
        self.assertNotIn("EEG channel</th>", report)
        self.assertIn("no epochs reach clinical slow-wave amplitude", report)

    def test_recovered_part_count_agrees_in_number(self):
        def note(count: int) -> str:
            report = render_night_report({"whole_night_scoring": {"status": "done", "input": {}, "parts": [{}] * count, "errors": []}})
            return report
        self.assertIn("1 recovered part was scored", note(1))
        self.assertIn("2 recovered parts were scored", note(2))

    def test_method_views_are_accessible_tabs_and_keep_timelines_in_panels(self):
        report = render_night_report({
            "night_started_at": "2026-09-09T01:00:00-05:00",
            "hypnogram": [{"stage": "N2", "wall_spans": [{"onset_s": 0, "duration_s": 30}]}],
            "aisleep_experiment": {"channel": "AF8", "hypnogram": [{"stage": "REM", "wall_spans": [{"onset_s": 0, "duration_s": 30}]}]},
        })
        self.assertIn('id="method-yasa"', report)
        self.assertIn('id="method-aisleep"', report)
        self.assertNotIn('id="method-muse"', report)
        self.assertIn('role="radiogroup"', report)
        self.assertIn("Numerical validity warning", report)

    def test_numerically_suspect_aisleep_is_explicit_and_empty_yasa_is_unavailable(self):
        report = render_night_report({
            "aisleep_experiment": {"numerical_status": "numerically_suspect", "stage_minutes": {}},
        })
        self.assertIn("KDE numerical instability detected", report)
        self.assertIn("N3 absence is uninterpretable", report)
        self.assertIn("AISleep labels are not a reliable measurement", report)
        self.assertIn("YASA hypnogram is unavailable", report)

    def test_axis_ticks_are_seconds_and_end_is_capture_stop(self):
        self.assertEqual(_ticks(8 * 3600), [hour * 3600 for hour in range(9)])
        self.assertEqual(_night_end({"night_stopped_at": "capture-end", "finished_at": "analysis-end"}, None, {}), "capture-end")

    def test_hypnogram_uses_wall_spans_and_preserves_gap(self):
        html = render_night_report(
            {
                "night_id": "night-<unsafe>",
                "status": "partial",
                "night_started_at": "2026-09-09T01:00:00-05:00",
                "summary": {
                    "captured_duration_s": 60,
                    "scored_duration_s": 30,
                    "unscored_duration_s": 30,
                    "gap_duration_s": 120,
                    "estimated_stage_minutes": {"N2": 0.5},
                },
                "gaps": [{"onset_s": 30, "duration_s": 120}],
                "hypnogram": [
                    {"stage": "N2", "duration_s": 60, "wall_spans": [{"onset_s": 0, "duration_s": 30}, {"onset_s": 150, "duration_s": 30}]},
                    {"stage": "REM", "duration_s": 30, "onset_s": 30, "wall_spans": []},
                ],
            }
        )
        self.assertIn("Missing capture", html)
        self.assertIn("&lt;unsafe&gt;", html)
        self.assertNotIn("source_session_dir", html)
        self.assertIn("Research and personal-wellness evidence only.", html)
        self.assertIn("fill=\"#60a5fa\"", html)
        self.assertNotIn('fill="#c084fc"', html)

    def test_failed_part_with_saved_duration_is_interrupted(self):
        html = render_night_report(
            {
                "parts": [{
                    "session_id": "part-1",
                    "source_status": "failed",
                    "captured_duration_s": 90,
                    "scored_duration_s": 60,
                    "eeg_channel": "AF8",
                    "quality": {"signal_quality": "good", "mean_confidence": 0.8},
                    "errors": [{"error": "walked <away>"}],
                }],
                "summary": {},
            }
        )
        self.assertIn("Captured, interrupted", html)
        self.assertIn("walked &lt;away&gt;", html)
        self.assertNotIn("Selected EEG", html)

    def test_many_parts_are_grouped_and_collapsed_with_human_starts(self):
        html = render_night_report({
            "night_started_at": "2026-09-09T01:00:00-05:00",
            "parts": [
                {"session_id": "raw-scored", "wall_start_s": 0, "captured_duration_s": 30, "scored_duration_s": 30, "eeg_channel": "AF7"},
                {"session_id": "raw-empty", "wall_start_s": 60, "captured_duration_s": 0, "scored_duration_s": 0},
                {"session_id": "raw-short", "wall_start_s": 90, "captured_duration_s": 5, "scored_duration_s": 0},
            ],
            "summary": {},
        })
        self.assertIn("scored parts", html)
        self.assertIn("captured but unscored", html)
        self.assertIn("empty attempts", html)
        self.assertIn("Part 1", html)
        self.assertIn("Sep 09", html)
        self.assertIn("5s captured", html)
        self.assertNotIn("raw-scored</td>", html)


if __name__ == "__main__":
    unittest.main()
