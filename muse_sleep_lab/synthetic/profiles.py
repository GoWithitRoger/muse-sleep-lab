"""Named synthetic sleep profiles for Muse-shaped full-night generation."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

StageName = Literal["W", "N1", "N2", "N3", "REM"]


@dataclass(frozen=True)
class StageBlock:
    stage: StageName
    duration_s: float


@dataclass(frozen=True)
class SyntheticEvent:
    kind: str
    start_s: float
    duration_s: float
    channels: tuple[str, ...] = ()
    intensity: float = 1.0
    note: str = ""

    @property
    def end_s(self) -> float:
        return self.start_s + self.duration_s


@dataclass(frozen=True)
class SleepProfile:
    name: str
    description: str
    default_duration_s: float
    stage_blocks: tuple[StageBlock, ...]
    events: tuple[SyntheticEvent, ...] = ()
    tags: tuple[str, ...] = ()

    def clipped(self, duration_s: float) -> "SleepProfile":
        return replace(
            self,
            default_duration_s=duration_s,
            stage_blocks=_clip_blocks(self.stage_blocks, duration_s),
            events=tuple(event for event in self.events if event.start_s < duration_s),
        )


def available_profiles() -> list[str]:
    return sorted(_PROFILES)


def get_profile(name: str, *, duration_s: float | None = None) -> SleepProfile:
    try:
        profile = _PROFILES[name]
    except KeyError as exc:
        choices = ", ".join(available_profiles())
        raise ValueError(f"Unknown synthetic profile {name!r}. Available profiles: {choices}") from exc
    if duration_s is None:
        return profile
    if duration_s <= 0:
        raise ValueError("Synthetic profile duration must be positive.")
    return profile.clipped(duration_s)


def _block(stage: StageName, minutes: float) -> StageBlock:
    return StageBlock(stage=stage, duration_s=minutes * 60.0)


def _event(
    kind: str,
    minute: float,
    duration_s: float,
    *,
    channels: tuple[str, ...] = (),
    intensity: float = 1.0,
    note: str = "",
) -> SyntheticEvent:
    return SyntheticEvent(
        kind=kind,
        start_s=minute * 60.0,
        duration_s=duration_s,
        channels=channels,
        intensity=intensity,
        note=note,
    )


def _clip_blocks(blocks: tuple[StageBlock, ...], duration_s: float) -> tuple[StageBlock, ...]:
    clipped: list[StageBlock] = []
    elapsed = 0.0
    for block in blocks:
        if elapsed >= duration_s:
            break
        remaining = duration_s - elapsed
        clipped_duration = min(block.duration_s, remaining)
        if clipped_duration > 0:
            clipped.append(StageBlock(stage=block.stage, duration_s=clipped_duration))
            elapsed += clipped_duration
    if elapsed < duration_s:
        clipped.append(StageBlock(stage="W", duration_s=duration_s - elapsed))
    return tuple(clipped)


def _adult_cycles() -> tuple[StageBlock, ...]:
    return (
        _block("W", 12),
        _block("N1", 8),
        _block("N2", 26),
        _block("N3", 42),
        _block("N2", 22),
        _block("REM", 12),
        _block("W", 3),
        _block("N1", 5),
        _block("N2", 38),
        _block("N3", 28),
        _block("N2", 24),
        _block("REM", 20),
        _block("W", 5),
        _block("N1", 4),
        _block("N2", 46),
        _block("N3", 14),
        _block("N2", 22),
        _block("REM", 28),
        _block("W", 6),
        _block("N1", 5),
        _block("N2", 38),
        _block("N3", 6),
        _block("N2", 22),
        _block("REM", 34),
        _block("W", 4),
        _block("N2", 26),
        _block("REM", 38),
        _block("W", 10),
    )


def _first_night_blocks() -> tuple[StageBlock, ...]:
    return (
        _block("W", 28),
        _block("N1", 10),
        _block("W", 8),
        _block("N1", 8),
        _block("N2", 22),
        _block("W", 6),
        _block("N2", 30),
        _block("N3", 20),
        _block("N2", 26),
        _block("REM", 10),
        _block("W", 12),
        _block("N1", 5),
        _block("N2", 42),
        _block("N3", 18),
        _block("N2", 30),
        _block("REM", 18),
        _block("W", 9),
        _block("N2", 60),
        _block("REM", 26),
        _block("W", 7),
        _block("N1", 4),
        _block("N2", 42),
        _block("REM", 30),
        _block("W", 17),
    )


def _soremp_series_blocks() -> tuple[StageBlock, ...]:
    blocks: list[StageBlock] = []
    for _ in range(5):
        blocks.extend([_block("W", 4), _block("N1", 4), _block("REM", 7), _block("N2", 8), _block("W", 12)])
    return tuple(blocks)


_CLEAN_EVENTS = (
    _event("posture_shift", 125, 20, intensity=0.5),
    _event("brief_arousal", 247, 45, intensity=0.7),
    _event("posture_shift", 365, 25, intensity=0.6),
)

_PROFILES: dict[str, SleepProfile] = {
    "clean-adult-night": SleepProfile(
        name="clean-adult-night",
        description="Eight-hour adult night with plausible N3 early, REM later, and only minor arousals.",
        default_duration_s=8 * 3600.0,
        stage_blocks=_adult_cycles(),
        events=_CLEAN_EVENTS,
        tags=("night", "baseline"),
    ),
    "first-night-anxious": SleepProfile(
        name="first-night-anxious",
        description="Long sleep latency, wake intrusions, lighter early sleep, and more movement.",
        default_duration_s=8 * 3600.0,
        stage_blocks=_first_night_blocks(),
        events=(
            _event("motion_burst", 8, 30, intensity=1.4),
            _event("motion_burst", 31, 40, intensity=1.2),
            _event("brief_arousal", 77, 60, intensity=1.0),
            _event("brief_arousal", 180, 90, intensity=1.1),
            _event("posture_shift", 300, 40, intensity=1.0),
        ),
        tags=("night", "fragmented"),
    ),
    "fragmented-june1": SleepProfile(
        name="fragmented-june1",
        description="Fragmented long night shaped for the June 1 evidence pattern: good physiology with restart gaps and late instability.",
        default_duration_s=8 * 3600.0,
        stage_blocks=_adult_cycles(),
        events=(
            *_CLEAN_EVENTS,
            _event("transport_gap", 58, 35, intensity=1.0, note="Simulated child restart gap."),
            _event("transport_gap", 126, 25, intensity=1.0, note="Simulated reconnect gap."),
            _event("repeated_timestamp", 214, 45, intensity=1.0),
            _event("contact_loss", 336, 120, channels=("AF7",), intensity=1.0),
            _event("motion_burst", 401, 50, intensity=1.5),
        ),
        tags=("night", "failure", "restart"),
    ),
    "bad-contact-night": SleepProfile(
        name="bad-contact-night",
        description="Otherwise usable night with long forehead/ear contact degradation and high-impedance noise.",
        default_duration_s=8 * 3600.0,
        stage_blocks=_adult_cycles(),
        events=(
            _event("contact_loss", 34, 9 * 60, channels=("AF7",), intensity=1.0),
            _event("high_impedance", 96, 18 * 60, channels=("TP9", "TP10"), intensity=1.2),
            _event("contact_loss", 286, 22 * 60, channels=("AF8",), intensity=1.0),
            _event("motion_burst", 310, 35, intensity=1.4),
        ),
        tags=("night", "quality"),
    ),
    "channel-disagreement": SleepProfile(
        name="channel-disagreement",
        description="Four-channel night where temporal channels look sleep-like but frontal channels disagree for long stretches.",
        default_duration_s=8 * 3600.0,
        stage_blocks=_adult_cycles(),
        events=(
            _event("channel_disagreement", 82, 55 * 60, channels=("AF7", "AF8"), intensity=1.0),
            _event("channel_disagreement", 300, 40 * 60, channels=("TP9",), intensity=0.8),
            _event("brief_arousal", 372, 60, intensity=1.1),
        ),
        tags=("night", "quality", "scoring"),
    ),
    "short-restorative-nap": SleepProfile(
        name="short-restorative-nap",
        description="Forty-five-minute nap with wake, N1, stable N2, and no REM.",
        default_duration_s=45 * 60.0,
        stage_blocks=(_block("W", 6), _block("N1", 7), _block("N2", 28), _block("W", 4)),
        events=(_event("motion_burst", 3, 12, intensity=0.8),),
        tags=("nap", "baseline"),
    ),
    "sleep-deprived-nap": SleepProfile(
        name="sleep-deprived-nap",
        description="Sleep-deprived nap with fast sleep onset, deeper N2/N3 pressure, and short wake tail.",
        default_duration_s=60 * 60.0,
        stage_blocks=(_block("W", 2), _block("N1", 3), _block("N2", 18), _block("N3", 24), _block("N2", 9), _block("W", 4)),
        events=(_event("brief_arousal", 38, 25, intensity=0.8),),
        tags=("nap", "sleep-pressure"),
    ),
    "soremp-nap-series": SleepProfile(
        name="soremp-nap-series",
        description="Five nap-opportunity series with sleep-onset REM episodes for scorer and reporting stress tests.",
        default_duration_s=175 * 60.0,
        stage_blocks=_soremp_series_blocks(),
        events=(
            _event("motion_burst", 35, 20, intensity=1.0),
            _event("motion_burst", 70, 20, intensity=1.0),
            _event("motion_burst", 105, 20, intensity=1.0),
            _event("motion_burst", 140, 20, intensity=1.0),
        ),
        tags=("nap", "soremp", "anomaly"),
    ),
    "rem-onset-night": SleepProfile(
        name="rem-onset-night",
        description="Night with REM near sleep onset, then a more conventional cycling structure.",
        default_duration_s=8 * 3600.0,
        stage_blocks=(
            _block("W", 6),
            _block("N1", 4),
            _block("REM", 18),
            _block("W", 3),
            _block("N2", 32),
            _block("N3", 38),
            _block("N2", 30),
            _block("REM", 20),
            _block("N2", 55),
            _block("N3", 14),
            _block("REM", 30),
            _block("W", 8),
            _block("N2", 62),
            _block("REM", 40),
            _block("N2", 42),
            _block("REM", 42),
            _block("W", 36),
        ),
        events=(_event("brief_arousal", 30, 45, intensity=0.9), _event("posture_shift", 260, 25, intensity=0.8)),
        tags=("night", "soremp", "anomaly"),
    ),
    "rem-rebound": SleepProfile(
        name="rem-rebound",
        description="Suppressed early REM followed by dense late-night REM pressure.",
        default_duration_s=8 * 3600.0,
        stage_blocks=(
            _block("W", 10),
            _block("N1", 6),
            _block("N2", 38),
            _block("N3", 48),
            _block("N2", 55),
            _block("N3", 28),
            _block("N2", 45),
            _block("REM", 16),
            _block("W", 4),
            _block("N2", 35),
            _block("REM", 42),
            _block("N2", 25),
            _block("REM", 58),
            _block("W", 6),
            _block("N2", 20),
            _block("REM", 54),
            _block("W", 30),
        ),
        events=(_event("brief_arousal", 390, 60, intensity=1.0),),
        tags=("night", "rem-heavy"),
    ),
    "plm-like-motion": SleepProfile(
        name="plm-like-motion",
        description="N2-heavy night with periodic limb-movement-like accelerometer bursts and EEG arousals.",
        default_duration_s=8 * 3600.0,
        stage_blocks=_adult_cycles(),
        events=tuple(
            _event("plm_burst", minute, 8, intensity=1.0 + (index % 3) * 0.2)
            for index, minute in enumerate(range(92, 380, 7))
        ),
        tags=("night", "motion", "anomaly"),
    ),
    "osa-like-fragmentation": SleepProfile(
        name="osa-like-fragmentation",
        description="Sleep-disordered-breathing-like stress case with repeated arousals and PPG amplitude dips.",
        default_duration_s=8 * 3600.0,
        stage_blocks=_adult_cycles(),
        events=tuple(
            _event("respiratory_arousal", minute, 35, intensity=0.9 + (index % 4) * 0.15)
            for index, minute in enumerate(range(74, 430, 9))
        ),
        tags=("night", "ppg", "fragmented", "anomaly"),
    ),
    "rbd-like-rem-motion": SleepProfile(
        name="rbd-like-rem-motion",
        description="REM periods with abnormal movement bursts for motion-vs-REM robustness checks.",
        default_duration_s=8 * 3600.0,
        stage_blocks=_adult_cycles(),
        events=(
            _event("rem_motion", 115, 18, intensity=1.0),
            _event("rem_motion", 236, 25, intensity=1.2),
            _event("rem_motion", 347, 32, intensity=1.4),
            _event("rem_motion", 438, 40, intensity=1.5),
        ),
        tags=("night", "rem", "motion", "anomaly"),
    ),
    "transport-chaos": SleepProfile(
        name="transport-chaos",
        description="Physiology plus timestamp repeats, gaps, and contact artifacts for recorder and assembler stress.",
        default_duration_s=8 * 3600.0,
        stage_blocks=_adult_cycles(),
        events=(
            _event("transport_gap", 45, 30, intensity=1.0),
            _event("repeated_timestamp", 91, 50, intensity=1.0),
            _event("transport_gap", 158, 40, intensity=1.0),
            _event("contact_loss", 212, 6 * 60, channels=("TP9",), intensity=1.0),
            _event("motion_burst", 280, 45, intensity=1.6),
            _event("repeated_timestamp", 373, 60, intensity=1.0),
        ),
        tags=("night", "failure", "transport"),
    ),
}
