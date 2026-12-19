#!/usr/bin/env python3
"""Rewrite stored recording paths relative to the recordings root (one time, backed up)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from muse_sleep_lab.path_migration import apply_path_migration, plan_path_migration
from muse_sleep_lab.paths import default_recordings_dir


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--recordings-dir",
        default=None,
        help="Recordings root holding muse_sleep_lab.sqlite3 (default: the app's recordings directory).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Back up and rewrite. Without this flag, only report what would change.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    root = Path(args.recordings_dir).expanduser() if args.recordings_dir else default_recordings_dir()
    try:
        result = apply_path_migration(root) if args.apply else {**plan_path_migration(root).summary(), "applied": False, "dry_run": True}
    except (FileNotFoundError, RuntimeError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, indent=2, sort_keys=True))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
