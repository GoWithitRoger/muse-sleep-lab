#!/usr/bin/env python3
"""Copy the built Svelte app into the backend static directory."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "web" / "dist"
STATIC = ROOT / "muse_sleep_lab" / "static"


def install_web_build(dist: Path = DIST, static: Path = STATIC) -> None:
    if not dist.exists():
        raise SystemExit("Missing web/dist. Run `npm run build` from web/ first.")
    index = dist / "index.html"
    if not index.is_file():
        raise SystemExit("Missing web/dist/index.html. Run `npm run build` from web/ first.")

    static.mkdir(parents=True, exist_ok=True)
    sources = sorted(path for path in dist.rglob("*") if path.is_file())
    expected = {source.relative_to(dist) for source in sources}

    # Copy content-addressed assets first and publish the index last. If the
    # install is interrupted, the previous index and its assets remain usable.
    for source in sources:
        relative = source.relative_to(dist)
        if relative == Path("index.html"):
            continue
        _copy_file_atomically(source, static / relative)
    _copy_file_atomically(index, static / "index.html")

    for target in sorted((path for path in static.rglob("*") if path.is_file()), reverse=True):
        relative = target.relative_to(static)
        if relative not in expected:
            target.unlink()
    for directory in sorted((path for path in static.rglob("*") if path.is_dir()), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass


def _copy_file_atomically(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        shutil.copy2(source, temporary)
        os.replace(temporary, target)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def main() -> None:
    install_web_build()
    print(f"Installed web build into {STATIC}")


if __name__ == "__main__":
    main()
