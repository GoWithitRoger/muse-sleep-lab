#!/usr/bin/env python3
"""Assemble post-capture session artifacts from durable segment files."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from muse_sleep_lab.paths import default_recordings_dir
from muse_sleep_lab.recording import assemble_session_artifacts_from_segments
from muse_sleep_lab.storage import LabStore


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Assemble Muse Sleep Lab artifacts from durable session segments.")
    parser.add_argument("session", help="Session id, or a path to a session directory under --recordings-dir.")
    parser.add_argument("--recordings-dir", default=default_recordings_dir(module_file=Path(__file__)), help="Base recordings directory.")
    parser.add_argument(
        "--reason",
        default="Explicit post-capture artifact assembly requested from CLI.",
        help="Reason recorded in session metadata.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    store = LabStore(args.recordings_dir)
    session_id = _resolve_session_id(args.session, store.base_dir)
    try:
        result = assemble_session_artifacts_from_segments(store, session_id, reason=args.reason)
    except Exception as exc:
        print(json.dumps({"session_id": session_id, "status": "failed", "error": str(exc)}, indent=2, sort_keys=True))
        return 1
    print(json.dumps({"session_id": session_id, "status": "done", **result}, indent=2, sort_keys=True))
    return 0


def _resolve_session_id(value: str, recordings_dir: Path) -> str:
    path = Path(value)
    if path.exists():
        return path.name
    candidate = recordings_dir / value
    if candidate.exists():
        return candidate.name
    return value


if __name__ == "__main__":
    raise SystemExit(main())
