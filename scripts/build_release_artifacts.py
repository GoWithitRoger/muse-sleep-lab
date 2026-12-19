#!/usr/bin/env python3
"""Build versioned Python release artifacts with a verified manifest."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import stat
import subprocess
import tarfile
import tomllib
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any


DENIED_ARCHIVE_PARTS = frozenset(
    {
        ".build",
        ".codex",
        ".git",
        ".venv",
        ".worktrees",
        "AGENTS.md",
        "recordings",
    }
)
REQUIRED_WHEEL_PATHS = frozenset(
    {
        "muse_sleep_lab/__init__.py",
        "muse_sleep_lab/static/index.html",
        "scripts/run_lab_center.py",
        "scripts/record_muse_sleep.py",
        "scripts/export_session.py",
        "scripts/public_smoke.py",
        "scripts/verify_installed_release.py",
    }
)
REQUIRED_SDIST_PATHS = frozenset(
    {
        "README.md",
        "PRIVACY.md",
        "LICENSE",
        "pyproject.toml",
        "muse_sleep_lab/__init__.py",
        "muse_sleep_lab/static/index.html",
        "scripts/verify_installed_release.py",
        "docs/distribution.md",
    }
)
REQUIRED_ENTRY_POINTS = frozenset(
    {
        "muse-sleep-lab",
        "muse-sleep-lab-record",
        "muse-sleep-lab-export",
        "muse-sleep-lab-smoke",
    }
)
SENSITIVE_CONTENT_RULES = (
    ("absolute-user-path", re.compile(r"(?:/" + "Users/|/" + "home/|[A-Z]:\\\\" + "Users\\\\)")),
    ("real-muse-identifier", re.compile(r"\bMuseS-(?!(?:1234|XXXX)\b)[A-Za-z0-9]{4,}\b", re.IGNORECASE)),
    ("credential-marker", re.compile(r"\b(?:ghp_|github_pat_|sk-)[A-Za-z0-9_-]{20,}\b")),
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_member_name(name: str, *, strip_first: bool) -> str:
    if "\\" in name:
        raise ValueError(f"unsafe archive member: {name}")
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"unsafe archive member: {name}")
    parts = list(path.parts)
    if strip_first and parts:
        parts = parts[1:]
    if any(part in DENIED_ARCHIVE_PARTS for part in parts):
        raise ValueError(f"private path present in release artifact: {name}")
    return PurePosixPath(*parts).as_posix()


def _version_from_init(payload: str) -> str | None:
    match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', payload, re.MULTILINE)
    return match.group(1) if match else None


def _metadata_version(payload: str) -> str | None:
    for line in payload.splitlines():
        if line.startswith("Version: "):
            return line.removeprefix("Version: ").strip()
    return None


def _reject_sensitive_content(payloads: dict[str, bytes]) -> None:
    for name, payload in payloads.items():
        if b"\x00" in payload:
            continue
        text = payload.decode("utf-8", errors="replace")
        for rule, pattern in SENSITIVE_CONTENT_RULES:
            if pattern.search(text):
                raise ValueError(f"release artifact contains {rule}: {name}")


def validate_wheel(path: Path, version: str) -> dict[str, Any]:
    with zipfile.ZipFile(path) as archive:
        names: set[str] = set()
        for info in archive.infolist():
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise ValueError(f"wheel contains a link: {info.filename}")
            names.add(_safe_member_name(info.filename, strip_first=False))
        payloads = {name: archive.read(name) for name in names if name and not name.endswith("/")}
        _reject_sensitive_content(payloads)
        missing = sorted(REQUIRED_WHEEL_PATHS - names)
        if missing:
            raise ValueError("wheel is missing required files: " + ", ".join(missing))
        init_version = _version_from_init(archive.read("muse_sleep_lab/__init__.py").decode("utf-8"))
        metadata_name = next((name for name in names if name.endswith(".dist-info/METADATA")), None)
        entry_points_name = next((name for name in names if name.endswith(".dist-info/entry_points.txt")), None)
        if metadata_name is None or entry_points_name is None:
            raise ValueError("wheel metadata or console entry points are missing")
        metadata_version = _metadata_version(archive.read(metadata_name).decode("utf-8"))
        entry_points = archive.read(entry_points_name).decode("utf-8")
        missing_entry_points = sorted(name for name in REQUIRED_ENTRY_POINTS if f"{name} =" not in entry_points)
        if missing_entry_points:
            raise ValueError("wheel is missing console entry points: " + ", ".join(missing_entry_points))
        index = archive.read("muse_sleep_lab/static/index.html").decode("utf-8")
        referenced_assets = set(re.findall(r'["\']/?(assets/[^"\']+)["\']', index))
        missing_assets = sorted(
            asset for asset in referenced_assets if f"muse_sleep_lab/static/{asset}" not in names
        )
        if missing_assets:
            raise ValueError("wheel static index references missing assets: " + ", ".join(missing_assets))
    if init_version != version or metadata_version != version:
        raise ValueError(
            f"wheel version mismatch: project={version}, package={init_version}, metadata={metadata_version}"
        )
    return {
        "kind": "wheel",
        "members": len(names),
        "static_assets": len(referenced_assets),
        "entry_points": sorted(REQUIRED_ENTRY_POINTS),
    }


def validate_sdist(path: Path, version: str) -> dict[str, Any]:
    payloads: dict[str, bytes] = {}
    with tarfile.open(path, mode="r:gz") as archive:
        members = archive.getmembers()
        roots = {
            PurePosixPath(member.name).parts[0]
            for member in members
            if PurePosixPath(member.name).parts
        }
        if len(roots) != 1:
            raise ValueError("source archive must contain exactly one top-level package directory")
        for member in members:
            if not (member.isfile() or member.isdir()):
                raise ValueError(f"source archive contains an unsupported member: {member.name}")
            relative = _safe_member_name(member.name, strip_first=True)
            if member.isfile():
                extracted = archive.extractfile(member)
                if extracted is not None:
                    payloads[relative] = extracted.read()
    _reject_sensitive_content(payloads)
    missing = sorted(REQUIRED_SDIST_PATHS - payloads.keys())
    if missing:
        raise ValueError("source archive is missing required files: " + ", ".join(missing))
    init_version = _version_from_init(payloads["muse_sleep_lab/__init__.py"].decode("utf-8"))
    metadata_version = _metadata_version(payloads.get("PKG-INFO", b"").decode("utf-8"))
    if init_version != version or metadata_version != version:
        raise ValueError(
            f"source archive version mismatch: project={version}, package={init_version}, metadata={metadata_version}"
        )
    index = payloads["muse_sleep_lab/static/index.html"].decode("utf-8")
    referenced_assets = set(re.findall(r'["\']/?(assets/[^"\']+)["\']', index))
    missing_assets = sorted(
        asset for asset in referenced_assets if f"muse_sleep_lab/static/{asset}" not in payloads
    )
    if missing_assets:
        raise ValueError("source archive static index references missing assets: " + ", ".join(missing_assets))
    return {"kind": "sdist", "members": len(members), "static_assets": len(referenced_assets)}


def _git_state(root: Path) -> dict[str, Any]:
    def git(*args: str) -> str | None:
        try:
            return subprocess.run(
                ["git", "-C", str(root), *args],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            ).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            return None

    commit = git("rev-parse", "HEAD")
    status = git("status", "--porcelain")
    tag = git("describe", "--tags", "--exact-match", "HEAD")
    return {"commit": commit, "dirty": bool(status) if status is not None else None, "tag": tag}


def build_release_artifacts(root: Path, output_dir: Path, *, require_clean: bool = False) -> dict[str, Any]:
    root = root.resolve()
    output_dir = (output_dir if output_dir.is_absolute() else root / output_dir).resolve()
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    package_name = str(project["name"])
    version = str(project["version"])
    git_state = _git_state(root)
    if require_clean and git_state["dirty"] is not False:
        raise ValueError("release artifacts require a clean Git worktree")

    output_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["uv", "build", "--out-dir", str(output_dir)], cwd=root, check=True)
    normalized_name = package_name.replace("-", "_")
    wheel = output_dir / f"{normalized_name}-{version}-py3-none-any.whl"
    sdist = output_dir / f"{normalized_name}-{version}.tar.gz"
    if not wheel.is_file() or not sdist.is_file():
        raise FileNotFoundError("uv build did not produce the expected versioned wheel and source archive")

    validations = [validate_wheel(wheel, version), validate_sdist(sdist, version)]
    artifacts = [
        {
            "filename": artifact.name,
            "kind": kind,
            "bytes": artifact.stat().st_size,
            "sha256": sha256_file(artifact),
        }
        for artifact, kind in ((wheel, "wheel"), (sdist, "sdist"))
    ]
    manifest = {
        "schema_version": 1,
        "product": "Muse Sleep Lab",
        "package": package_name,
        "version": version,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": git_state,
        "artifacts": artifacts,
        "archive_validation": validations,
        "claims": {
            "clinical": False,
            "hardware_acceptance": False,
            "standalone_macos_app": False,
        },
    }
    manifest_path = output_dir / "release-manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    checksummed = [wheel, sdist, manifest_path]
    (output_dir / "SHA256SUMS").write_text(
        "".join(f"{sha256_file(path)}  {path.name}\n" for path in checksummed),
        encoding="utf-8",
    )
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output-dir", type=Path, default=Path("dist/release"))
    parser.add_argument("--require-clean", action="store_true")
    args = parser.parse_args(argv)
    try:
        manifest = build_release_artifacts(args.root, args.output_dir, require_clean=args.require_clean)
    except (FileNotFoundError, ValueError, subprocess.CalledProcessError, tarfile.TarError, zipfile.BadZipFile) as exc:
        print(f"release artifact build failed: {exc}")
        return 2
    print(json.dumps(manifest, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
