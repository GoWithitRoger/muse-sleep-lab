"""Canonical sleep-stage vocabulary shared by scoring, analysis, review and reports."""

from __future__ import annotations

ARTIFACT_STAGE = "ART"
UNSCORED_STAGE = "UNS"

# Stages a night analysis can assign to an epoch, in display order.
SCORED_STAGES = ("WAKE", "N1", "N2", "N3", "REM")
SLEEP_STAGES = ("N1", "N2", "N3", "REM")
# Labels for epochs that carry no stage estimate.
UNSCORED_LABELS = frozenset({ARTIFACT_STAGE, UNSCORED_STAGE})

# The results summary and phone viewer contract spells wake as "W".
SUMMARY_STAGE_KEYS = ("W", "N1", "N2", "N3", "REM")

# Spellings scorers emit (YASA writes W and R) mapped to canonical stages.
_SCORER_ALIASES = {"W": "WAKE", "R": "REM"}


def normalize_stage(label: object) -> str | None:
    """Return the canonical scored stage for a scorer label, or None if it is not a scored stage."""

    stage = str(label or "").strip().upper()
    stage = _SCORER_ALIASES.get(stage, stage)
    return stage if stage in SCORED_STAGES else None
