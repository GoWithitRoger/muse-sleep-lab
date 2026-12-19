"""Synthetic Muse sleep scenario generation."""

from .board import ScenarioMuseBoard, synthetic_muse_channel_map
from .hypnogram import ScenarioTruth, build_truth
from .profiles import SyntheticEvent, SleepProfile, StageBlock, available_profiles, get_profile

__all__ = [
    "ScenarioMuseBoard",
    "ScenarioTruth",
    "SleepProfile",
    "StageBlock",
    "SyntheticEvent",
    "available_profiles",
    "build_truth",
    "get_profile",
    "synthetic_muse_channel_map",
]
