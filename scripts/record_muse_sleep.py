#!/usr/bin/env python3
"""Record a Muse S sleep or nap session with durable artifacts."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, cast

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from muse_sleep_lab.paths import default_recordings_dir
from muse_sleep_lab.recording import RecorderConfig, board_id_for, clean_label, preset_for, record_session
from muse_sleep_lab.storage import LabStore
from muse_sleep_lab.timeutils import local_session_stamp


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Record a Muse S sleep or nap session.")
    parser.add_argument(
        "--board",
        choices=["muse-s", "muse-s-bled", "muse-s-athena", "synthetic-headband", "synthetic"],
        default="muse-s",
    )
    parser.add_argument("--session-id", default=None, help="Use a caller-provided session id.")
    parser.add_argument("--run-until-stopped", action="store_true", default=True, help="Record until stopped manually or by a safety cap.")
    parser.add_argument("--safety-cap-s", type=float, default=None, help="Optional safety cap in seconds.")
    parser.add_argument("--safety-cap-minutes", type=float, default=None, help="Optional safety cap in minutes.")
    parser.add_argument("--label", default="sleep", help="Short label used in output folder name.")
    parser.add_argument(
        "--output-dir",
        default=str(default_recordings_dir(module_file=Path(__file__))),
        help="Private recording data directory. Installed commands use the platform application-data directory.",
    )
    parser.add_argument("--serial-number", default=None, help="Muse device name/serial for discovery.")
    parser.add_argument("--mac-address", default=None, help="BLE MAC address if known.")
    parser.add_argument("--preset", default=None, help="Muse startup preset, e.g. p61 or p1041.")
    parser.add_argument("--timeout-s", type=float, default=15.0, help="BrainFlow discovery/connection timeout in seconds.")
    parser.add_argument(
        "--low-latency",
        choices=["true", "false"],
        default="false",
        help="Athena low-latency mode. false is conservative for unattended recordings.",
    )
    parser.add_argument("--include-other-eeg", action="store_true", help="Export BrainFlow 'other' EEG-like rows to EDF.")
    parser.add_argument("--checkpoint-interval-s", type=float, default=60.0, help="Seconds between raw checkpoint segments.")
    parser.add_argument("--checkpoint-window-s", type=float, default=None, help="Seconds of raw data per checkpoint segment.")
    parser.add_argument("--live-events-jsonl", action="store_true", help="Emit live events as JSON lines for the Lab Center UI.")
    return parser.parse_args()


def main() -> None:
    os.umask(0o077)
    args = parse_args()
    label = clean_label(args.label)
    session_id = clean_label(args.session_id) if args.session_id else f"{local_session_stamp()}-{label}-{uuid.uuid4().hex[:6]}"
    stop_event = threading.Event()

    def handle_signal(signum: int, frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    store = LabStore(args.output_dir)
    config = RecorderConfig(
        session_id=session_id,
        label=label,
        board=args.board,
        output_dir=store.base_dir,
        run_until_stopped=args.run_until_stopped,
        safety_cap_s=args.safety_cap_s if args.safety_cap_s is not None else (args.safety_cap_minutes * 60 if args.safety_cap_minutes is not None else None),
        serial_number=args.serial_number,
        mac_address=args.mac_address,
        preset=args.preset,
        timeout_s=args.timeout_s,
        low_latency=args.low_latency,
        include_other_eeg=args.include_other_eeg,
        synthetic=args.board == "synthetic",
        checkpoint_interval_s=args.checkpoint_interval_s,
        checkpoint_window_s=args.checkpoint_window_s,
    )
    print(f"Output: {config.output_dir / session_id}")
    print(f"Board: {config.board} ({board_id_for('synthetic' if config.synthetic else config.board)}), preset: {preset_for(config.board, config.preset)}")
    print(f"Timeout: {config.timeout_s:g}s")
    print("Safety cap: " + (f"{config.safety_cap_s:g}s" if config.safety_cap_s is not None else "none (run until stopped)"))
    print("Preparing session...")

    def live(event: dict[str, object]) -> None:
        if event.get("type") != "live":
            return
        if args.live_events_jsonl:
            print("__MUSE_LIVE__ " + json.dumps(event, separators=(",", ":"), sort_keys=True), flush=True)
            return
        remaining = int(_float_or_zero(event.get("remaining_s")))
        quality = event.get("quality") or []
        quality_text = ""
        if isinstance(quality, list) and quality:
            quality_text = " | " + " ".join(
                f"{item.get('channel')}:{item.get('quality')}" for item in (_as_dict(row) for row in quality) if item
            )
        print(f"\rRecording... {remaining}s remaining{quality_text}", end="", flush=True)

    result = record_session(config, store, stop_event=stop_event, on_live=live)
    print()
    print(f"Saved session: {result['session_dir']}")
    for key, value in result.get("files", {}).items():
        print(f"  {key}: {value}")
    print("Next: open the Lab Center and run night analysis for this recording.")
    if result.get("status") == "failed":
        raise SystemExit(1)


def _float_or_zero(value: object) -> float:
    try:
        return float(cast(Any, value))
    except (TypeError, ValueError):
        return 0.0


def _as_dict(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


if __name__ == "__main__":
    main()
