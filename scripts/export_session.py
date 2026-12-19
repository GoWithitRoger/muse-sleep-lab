"""Export one terminal recording session as a private filesystem snapshot."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from muse_sleep_lab.paths import default_recordings_dir
from muse_sleep_lab.session_export import SessionExportRequest, export_session
from muse_sleep_lab.storage import LabStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export a terminal Muse session as a private snapshot.")
    parser.add_argument("session_id", metavar="SESSION_ID")
    parser.add_argument(
        "--recordings-dir",
        type=Path,
        default=default_recordings_dir(module_file=Path(__file__)),
        help=(
            "private recordings directory; source checkouts default to ./recordings "
            "and installed commands use platform application data"
        ),
    )
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--no-raw", action="store_true", help="exclude durable raw capture files")
    parser.add_argument("--no-derived", action="store_true", help="exclude reports and analysis outputs")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        result = export_session(
            LabStore(args.recordings_dir),
            SessionExportRequest(args.session_id, args.destination, not args.no_raw, not args.no_derived),
        )
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(2, f"Export failed: {exc}\n")
    print(f"Exported {result.session_id}: {result.member_count} files, {result.total_bytes} bytes to {result.destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
