#!/usr/bin/env python3
"""Run gap-aware aggregate analysis for one logical recording night."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from muse_sleep_lab.night_analysis import reaggregate_cached_night_analysis, run_night_analysis
from muse_sleep_lab.paths import default_recordings_dir
from muse_sleep_lab.storage import LabStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("night_id", nargs="?")
    parser.add_argument("--cached-json", help="Reaggregate an existing night_analysis.json without rerunning the scorer")
    parser.add_argument("--recordings-dir", default=default_recordings_dir(module_file=Path(__file__)))
    parser.add_argument("--eeg", default="auto", help="EEG channel name or auto")
    args = parser.parse_args(argv)
    if args.cached_json:
        result = reaggregate_cached_night_analysis(Path(args.cached_json))
    else:
        if not args.night_id:
            parser.error("night_id is required unless --cached-json is supplied")
        result = run_night_analysis(
            LabStore(Path(args.recordings_dir)),
            args.night_id,
            eeg=args.eeg,
        )
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0 if result.get("status") in {"done", "partial"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
