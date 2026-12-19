#!/usr/bin/env python3
"""Verify an installed Muse Sleep Lab package outside its source checkout."""

from __future__ import annotations

import argparse
import http.cookiejar
import importlib
import importlib.metadata
import json
import os
import selectors
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import TextIO, cast
from urllib.request import build_opener, HTTPCookieProcessor

from muse_sleep_lab import __version__
from muse_sleep_lab.storage import LabStore


REQUIRED_ENTRY_POINTS = {
    "muse-sleep-lab",
    "muse-sleep-lab-export",
    "muse-sleep-lab-record",
    "muse-sleep-lab-smoke",
}


def _wait_for_server_url(process: subprocess.Popen[str], timeout_s: float) -> str:
    if process.stdout is None:
        raise RuntimeError("installed backend stdout was not captured")
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    deadline = time.monotonic() + timeout_s
    try:
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"installed backend exited during startup with status {process.returncode}")
            events = selector.select(timeout=min(0.25, max(0.0, deadline - time.monotonic())))
            for key, _ in events:
                line = cast(TextIO, key.fileobj).readline()
                if line.startswith("MUSE_SLEEP_LAB_URL=http://127.0.0.1:"):
                    return line.removeprefix("MUSE_SLEEP_LAB_URL=").strip()
    finally:
        selector.close()
    raise RuntimeError("installed backend did not report a loopback URL before timeout")


def verify_installed_release(*, timeout_s: float = 30.0) -> dict[str, object]:
    distribution = importlib.metadata.distribution("muse-sleep-lab")
    entry_points = {entry.name for entry in distribution.entry_points if entry.group == "console_scripts"}
    missing_entry_points = sorted(REQUIRED_ENTRY_POINTS - entry_points)
    if missing_entry_points:
        raise RuntimeError("installed package is missing entry points: " + ", ".join(missing_entry_points))
    if distribution.version != __version__:
        raise RuntimeError(f"installed version mismatch: metadata={distribution.version}, package={__version__}")

    with tempfile.TemporaryDirectory(prefix="muse-sleep-lab-installed-") as tmp:
        work = Path(tmp)
        os.environ.setdefault("MPLCONFIGDIR", str(work / "matplotlib-verifier"))
        static_dir = Path(importlib.import_module("muse_sleep_lab.server").STATIC_DIR)
        index = static_dir / "index.html"
        if not index.is_file() or not (static_dir / "assets").is_dir():
            raise RuntimeError("installed backend web assets are incomplete")
        recordings = work / "recordings"
        environment = os.environ.copy()
        environment["MPLCONFIGDIR"] = str(work / "matplotlib")
        environment["MUSE_SLEEP_LAB_LAUNCHED_BY_APP"] = "1"
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "scripts.run_lab_center",
                "--host",
                "127.0.0.1",
                "--port",
                "0",
                "--recordings-dir",
                str(recordings),
            ],
            cwd=work,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        try:
            url = _wait_for_server_url(process, timeout_s)
            cookie_jar = http.cookiejar.CookieJar()
            opener = build_opener(HTTPCookieProcessor(cookie_jar))
            with opener.open(url + "/", timeout=5) as response:
                shell = response.read().decode("utf-8")
                if response.status != 200 or '<div id="app">' not in shell:
                    raise RuntimeError("installed backend did not serve the application shell")
            with opener.open(url + "/api/preflight", timeout=5) as response:
                payload = json.loads(response.read())
                preflight = payload.get("preflight") if isinstance(payload, dict) else None
                if response.status != 200 or not isinstance(preflight, dict):
                    raise RuntimeError("installed backend preflight contract is unavailable")
                defaults = preflight.get("defaults")
                if not isinstance(defaults, dict) or defaults.get("board") != "muse-s":
                    raise RuntimeError("installed backend preflight defaults are invalid")
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

        if stat.S_IMODE(recordings.stat().st_mode) != 0o700:
            raise RuntimeError("installed backend recordings directory is not private")
        catalog = recordings / "muse_sleep_lab.sqlite3"
        if stat.S_IMODE(catalog.stat().st_mode) != 0o600:
            raise RuntimeError("installed backend catalog is not private")

        export_session_id = "installed-export-verification"
        export_source = recordings / export_session_id
        export_source.mkdir(mode=0o700)
        (export_source / "metadata.json").write_text(
            json.dumps({"session_id": export_session_id, "output_dir": str(export_source)}),
            encoding="utf-8",
        )
        LabStore(recordings).create_session(
            session_id=export_session_id,
            label="installed export verification",
            board="synthetic",
            board_id=None,
            preset=None,
            output_dir=export_source,
            requested_duration_s=None,
            started_at=None,
            status="finished",
        )
        export_command = Path(sys.executable).parent / "muse-sleep-lab-export"
        if export_command.is_file():
            export_launcher = [str(export_command)]
        else:
            # The standalone app deliberately copies only its three Python
            # runtime wrappers; the console-script contract remains present in
            # package metadata and is exercised through its packaged module.
            export_launcher = [sys.executable, "-m", "scripts.export_session"]
        export_destination = work / "private-session-snapshot"
        completed = subprocess.run(
            [
                *export_launcher,
                export_session_id,
                "--recordings-dir",
                str(recordings),
                "--destination",
                str(export_destination),
            ],
            cwd=work,
            env=environment,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        if completed.returncode != 0:
            raise RuntimeError(f"installed export command failed: {completed.stderr.strip()}")
        export_manifest = json.loads((export_destination / "export_manifest.json").read_text(encoding="utf-8"))
        if export_manifest.get("scope") != "terminal_session_part":
            raise RuntimeError("installed export command produced an invalid manifest")
        if str(work) in json.dumps(export_manifest):
            raise RuntimeError("installed export manifest disclosed its local verification path")
        if stat.S_IMODE(export_destination.stat().st_mode) != 0o700:
            raise RuntimeError("installed export directory is not private")

    return {
        "status": "ok",
        "version": __version__,
        "entry_points": sorted(REQUIRED_ENTRY_POINTS),
        "static_index": "muse_sleep_lab/static/index.html",
        "backend": "loopback application shell and authenticated preflight passed",
        "data_permissions": "recordings=0700 catalog=0600",
        "private_session_export": "installed command, manifest, redaction, and 0700 destination passed",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout-s", type=float, default=30.0)
    args = parser.parse_args(argv)
    try:
        result = verify_installed_release(timeout_s=args.timeout_s)
    except Exception as exc:
        print(f"installed release verification failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
