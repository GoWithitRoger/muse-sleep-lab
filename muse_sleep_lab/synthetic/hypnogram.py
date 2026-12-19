"""Truth hypnogram construction for synthetic Muse scenarios."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from .profiles import SleepProfile, StageName, SyntheticEvent

STAGE_TO_INT: dict[StageName, int] = {"W": 0, "N1": 1, "N2": 2, "N3": 3, "REM": 4}
INT_TO_STAGE: dict[int, StageName] = {value: key for key, value in STAGE_TO_INT.items()}


@dataclass(frozen=True)
class HypnogramEpoch:
    epoch_index: int
    start_s: float
    end_s: float
    stage: StageName
    event_kinds: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScenarioTruth:
    profile: SleepProfile
    seed: int
    epoch_s: float
    epochs: tuple[HypnogramEpoch, ...]

    @property
    def duration_s(self) -> float:
        return self.epochs[-1].end_s if self.epochs else 0.0

    def stage_names_for_times(self, times_s: np.ndarray) -> np.ndarray:
        if not self.epochs:
            return np.full(times_s.shape, "W", dtype="<U3")
        indexes = np.floor(np.maximum(times_s, 0.0) / self.epoch_s).astype(int)
        indexes = np.clip(indexes, 0, len(self.epochs) - 1)
        stages = np.array([epoch.stage for epoch in self.epochs], dtype="<U3")
        return stages[indexes]

    def stage_ints_for_times(self, times_s: np.ndarray) -> np.ndarray:
        stages = self.stage_names_for_times(times_s)
        return np.vectorize(lambda stage: STAGE_TO_INT[stage], otypes=[int])(stages)

    def events_for_interval(self, start_s: float, end_s: float) -> tuple[SyntheticEvent, ...]:
        return tuple(event for event in self.profile.events if event.start_s < end_s and event.end_s > start_s)

    def stage_totals_s(self) -> dict[str, float]:
        totals = {stage: 0.0 for stage in STAGE_TO_INT}
        for epoch in self.epochs:
            totals[epoch.stage] += epoch.end_s - epoch.start_s
        return {stage: round(value, 3) for stage, value in totals.items() if value > 0}

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "generator": "muse_sleep_lab.synthetic",
            "scenario": self.profile.name,
            "description": self.profile.description,
            "seed": self.seed,
            "duration_s": round(self.duration_s, 3),
            "epoch_s": self.epoch_s,
            "stage_totals_s": self.stage_totals_s(),
            "tags": list(self.profile.tags),
            "events": [
                {
                    "kind": event.kind,
                    "start_s": round(event.start_s, 3),
                    "duration_s": round(event.duration_s, 3),
                    "end_s": round(event.end_s, 3),
                    "channels": list(event.channels),
                    "intensity": event.intensity,
                    "note": event.note,
                }
                for event in self.profile.events
                if event.start_s < self.duration_s
            ],
            "channels": ["TP9", "AF7", "AF8", "TP10"],
            "limitations": (
                "Synthetic truth is for pipeline, UI, and scorer stress testing. It is not clinical validation "
                "and must not be treated as evidence that Muse EEG can diagnose sleep disorders."
            ),
        }

    def write_sidecars(self, session_dir: Path) -> dict[str, str]:
        session_dir.mkdir(parents=True, exist_ok=True)
        json_path = session_dir / "synthetic_truth.json"
        hypnogram_path = session_dir / "synthetic_truth_hypnogram.csv"
        json_path.write_text(json.dumps(self.to_json_dict(), indent=2, sort_keys=True), encoding="utf-8")
        with hypnogram_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=["epoch_index", "start_s", "end_s", "stage", "stage_int", "event_kinds"],
            )
            writer.writeheader()
            for epoch in self.epochs:
                writer.writerow(
                    {
                        "epoch_index": epoch.epoch_index,
                        "start_s": round(epoch.start_s, 3),
                        "end_s": round(epoch.end_s, 3),
                        "stage": epoch.stage,
                        "stage_int": STAGE_TO_INT[epoch.stage],
                        "event_kinds": "|".join(epoch.event_kinds),
                    }
                )
        return {
            "synthetic_truth_json": json_path.name,
            "synthetic_truth_hypnogram_csv": hypnogram_path.name,
        }


def build_truth(profile: SleepProfile, *, seed: int, epoch_s: float = 30.0) -> ScenarioTruth:
    if epoch_s <= 0:
        raise ValueError("Synthetic epoch length must be positive.")
    epochs: list[HypnogramEpoch] = []
    block_edges: list[tuple[float, float, StageName]] = []
    duration_s = profile.default_duration_s
    cursor = 0.0
    for block in profile.stage_blocks:
        if cursor >= duration_s:
            break
        start_s = cursor
        cursor += min(block.duration_s, duration_s - cursor)
        block_edges.append((start_s, cursor, block.stage))
    if cursor < duration_s:
        block_edges.append((cursor, duration_s, "W"))
    epoch_count = int(np.ceil(duration_s / epoch_s))
    for index in range(epoch_count):
        start_s = index * epoch_s
        end_s = min(duration_s, start_s + epoch_s)
        midpoint_s = start_s + max(0.0, (end_s - start_s) / 2.0)
        stage = _stage_at(block_edges, midpoint_s)
        event_kinds = tuple(
            event.kind for event in profile.events if event.start_s < end_s and event.end_s > start_s
        )
        epochs.append(
            HypnogramEpoch(
                epoch_index=index,
                start_s=start_s,
                end_s=end_s,
                stage=stage,
                event_kinds=event_kinds,
            )
        )
    return ScenarioTruth(profile=profile, seed=seed, epoch_s=epoch_s, epochs=tuple(epochs))


def _stage_at(block_edges: list[tuple[float, float, StageName]], time_s: float) -> StageName:
    for start_s, end_s, stage in block_edges:
        if start_s <= time_s < end_s:
            return stage
    return block_edges[-1][2] if block_edges else "W"
