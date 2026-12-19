"""Readiness check for the isolated AISleep spike checkout.

The night-level experiment itself runs through ``scripts/prepare_aisleep_night.py``,
``scripts/run_aisleep_experiment.py``, and ``scripts/attach_aisleep_night.py``.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any


def aisleep_environment_status(*, spike_dir: Path | str | None = None) -> dict[str, Any]:
    """Return static readiness for the isolated AISleep spike checkout."""

    spike_path = _resolve_spike_dir(spike_dir)
    python = spike_path / ".venv310" / "bin" / "python"
    runner = spike_path / "run_muse_aisleep_spike.py"
    missing = []
    if not spike_path.exists():
        missing.append(str(spike_path))
    if not python.exists():
        missing.append(str(python))
    if not runner.exists():
        missing.append(str(runner))
    ready = not missing
    if ready:
        status = "ready"
        summary = "AISleep Spike environment is available."
        detail = f"Using AISleep Spike checkout at {spike_path}."
    else:
        status = "not_configured"
        summary = "AISleep Spike environment is not configured."
        detail = (
            "AISleep Spike requires an isolated checkout with .venv310/bin/python "
            f"and run_muse_aisleep_spike.py. Checked {spike_path}."
        )
    return {
        "ready": ready,
        "status": status,
        "summary": summary,
        "detail": detail,
        "spike_dir": str(spike_path),
        "python": str(python),
        "runner": str(runner),
        "missing": missing,
    }


def _resolve_spike_dir(spike_dir: Path | str | None) -> Path:
    candidates = []
    if spike_dir is not None:
        candidates.append(Path(spike_dir).expanduser())
    env_path = os.environ.get("MUSE_AISLEEP_SPIKE_DIR")
    if env_path:
        candidates.append(Path(env_path).expanduser())
    candidates.append(Path.home() / "Projects" / "AISleep-spike")
    for candidate in candidates:
        if (candidate / "run_muse_aisleep_spike.py").exists():
            return candidate
    return candidates[0]
