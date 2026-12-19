#!/usr/bin/env python3
"""Run the local Muse Sleep Lab Center web service."""

from __future__ import annotations

import argparse
import os
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from muse_sleep_lab.paths import default_recordings_dir
from muse_sleep_lab.server import run_server


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Muse Sleep Lab Center.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--allow-port-fallback",
        action="store_true",
        help="Only for the macOS launcher: use an OS-selected port if --port is occupied.",
    )
    parser.add_argument(
        "--recordings-dir",
        default=str(default_recordings_dir(module_file=Path(__file__))),
        help=(
            "Private recording data directory. Source checkouts default to ./recordings; "
            "installed commands use the platform application-data directory."
        ),
    )
    return parser.parse_args()


def main() -> None:
    os.umask(0o077)
    if hasattr(signal, "pthread_sigmask"):
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT, signal.SIGTERM})
    args = parse_args()
    run_server(
        host=args.host,
        port=args.port,
        recordings_dir=Path(args.recordings_dir),
        allow_port_fallback=args.allow_port_fallback,
    )


if __name__ == "__main__":
    main()
