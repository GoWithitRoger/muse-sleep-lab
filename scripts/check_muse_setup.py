#!/usr/bin/env python3
"""Check that the Muse Sleep Lab Python environment can load its core stack."""

from __future__ import annotations

import json
import platform
import sys
import tempfile
import time
from pathlib import Path

import mne
import yasa
from brainflow.board_shim import BoardIds, BoardShim, BrainFlowInputParams


def _board_id(*names: str) -> int | None:
    for name in names:
        item = getattr(BoardIds, name, None)
        if item is not None:
            return int(item.value)
    return None


def main() -> None:
    print("Python:", sys.version.split()[0], sys.executable)
    print("macOS:", platform.mac_ver()[0])
    print("MNE:", getattr(mne, "__version__", "unknown"))
    print("YASA:", yasa.__version__)

    board_ids = {
        "MUSE_S_BOARD": _board_id("MUSE_S_BOARD"),
        "MUSE_S_BLED_BOARD": _board_id("MUSE_S_BLED_BOARD"),
        "MUSE_S_ATHENA_BOARD": _board_id("MUSE_S_ATHENA_BOARD", "MUSE_S_ANTHENA_BOARD"),
        "SYNTHETIC_BOARD": _board_id("SYNTHETIC_BOARD"),
    }
    print("BrainFlow board ids:")
    print(json.dumps(board_ids, indent=2, sort_keys=True))

    if board_ids["MUSE_S_BOARD"] is None:
        raise SystemExit("BrainFlow does not expose MUSE_S_BOARD.")
    if board_ids["MUSE_S_ATHENA_BOARD"] is None:
        raise SystemExit("BrainFlow does not expose the Muse S Athena/Anthena board; need BrainFlow 5.22.0+.")
    synthetic_board_id = board_ids["SYNTHETIC_BOARD"]
    if synthetic_board_id is None:
        raise SystemExit("BrainFlow does not expose SYNTHETIC_BOARD.")

    params = BrainFlowInputParams()
    board = BoardShim(synthetic_board_id, params)
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "smoke.edf"
        board.prepare_session()
        try:
            board.start_stream()
            time.sleep(2)
            data = board.get_board_data()
        finally:
            if board.is_prepared():
                try:
                    board.stop_stream()
                except Exception:
                    pass
                board.release_session()

        sfreq = BoardShim.get_sampling_rate(synthetic_board_id)
        eeg_rows = BoardShim.get_eeg_channels(synthetic_board_id)
        eeg_uv = data[eeg_rows[:2], :]
        raw = mne.io.RawArray(
            eeg_uv * 1e-6,
            mne.create_info(["SYNTH1", "SYNTH2"], sfreq=sfreq, ch_types=["eeg", "eeg"]),
            verbose=False,
        )
        raw.export(out, fmt="edf", overwrite=True, verbose=False)
        if not out.exists() or out.stat().st_size == 0:
            raise SystemExit("EDF smoke export failed.")

    print("Setup smoke test: OK")
    print("Next: power on the Muse S and use dist/Muse Sleep Lab Center.app for real hardware.")


if __name__ == "__main__":
    main()
