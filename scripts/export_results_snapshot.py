#!/usr/bin/env python3
"""Export analyzed nights as one results snapshot for the phone results viewer.

The snapshot is how results reach a phone: move the file with AirDrop or Files
and import it in the viewer, so the Lab Center stays loopback-only. It holds
sleep-stage estimates and night start times, but no recordings or file paths;
treat it like a report (see PRIVACY.md).
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path

from muse_sleep_lab.paths import default_recordings_dir
from muse_sleep_lab.results_summary import build_snapshot


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recordings-dir", type=Path, default=default_recordings_dir(module_file=Path(__file__)), help="Recordings root to scan for analyzed nights")
    parser.add_argument("--output", type=Path, default=Path("muse-sleep-results.json"))
    args = parser.parse_args(argv)

    night_dirs = sorted(path.parent for path in args.recordings_dir.glob("*/night_analysis.json"))
    snapshot = build_snapshot(night_dirs)
    output = args.output.expanduser()
    with tempfile.NamedTemporaryFile("w", dir=output.parent, delete=False, encoding="utf-8", suffix=".tmp") as handle:
        temporary = Path(handle.name)
        try:
            json.dump(snapshot, handle, separators=(",", ":"))
        except BaseException:
            handle.close()
            temporary.unlink(missing_ok=True)
            raise
    os.chmod(temporary, 0o600)
    temporary.replace(output)
    print(f"Wrote {len(snapshot['summaries'])} analyzed night(s) to {output}")
    if snapshot["skipped"]:
        print(
            f"Skipped {len(snapshot['skipped'])} night(s) without whole-night staging; re-run night analysis for: "
            + ", ".join(snapshot["skipped"])
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
