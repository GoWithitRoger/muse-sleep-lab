#!/usr/bin/env python3
"""Create a redacted Muse Sleep Lab support bundle."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from muse_sleep_lab.support_bundle import build_support_bundle  # noqa: E402


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Create a redacted support bundle for one session directory.")
    parser.add_argument("session_dir", help="Session directory to summarize.")
    parser.add_argument("-o", "--output", default=None, help="Output .zip path. Defaults next to the session directory.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    bundle = build_support_bundle(Path(args.session_dir), None if args.output is None else Path(args.output))
    print(bundle)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
