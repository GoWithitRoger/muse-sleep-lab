"""Run the supported no-hardware capture, whole-night analysis, and report smoke path."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.synthetic_full_night import (
    run_synthetic_analysis_report_summary,
    run_synthetic_full_night,
)


def run_public_smoke(
    *,
    output_dir: Path,
    duration_s: float = 90.0,
    seed: int = 20260711,
) -> dict[str, Any]:
    session_id = f"synthetic-public-smoke-{seed}"
    capture = run_synthetic_full_night(
        output_dir=output_dir,
        session_id=session_id,
        scenario="clean-adult-night",
        duration_s=duration_s,
        seed=seed,
        drain_interval_s=30.0,
        epoch_s=30.0,
        export_edf=True,
    )
    if capture.status != "finished":
        raise RuntimeError(capture.error or "synthetic capture did not finish")
    analysis = run_synthetic_analysis_report_summary(
        capture.session_dir,
        eeg_name="AF8",
    )
    if analysis.get("status") != "done":
        raise RuntimeError(f"synthetic analysis/report smoke failed: {analysis}")
    report_path = capture.session_dir / "night_report.html"
    if not report_path.exists():
        raise RuntimeError(f"synthetic report was not written: {report_path}")
    return {
        "status": "done",
        "session_dir": str(capture.session_dir),
        "capture": {
            "status": capture.status,
            "files": capture.files,
            "validation": capture.validation,
        },
        "analysis": analysis,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("/private/tmp/muse-sleep-lab-public-smoke"))
    parser.add_argument("--duration-s", type=float, default=90.0)
    parser.add_argument("--seed", type=int, default=20260711)
    args = parser.parse_args(argv)
    result = run_public_smoke(output_dir=args.output_dir, duration_s=args.duration_s, seed=args.seed)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
