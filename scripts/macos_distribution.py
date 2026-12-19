#!/usr/bin/env python3
"""Prepare and verify a relocatable Muse Sleep Lab macOS application bundle."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from email.parser import BytesParser
from pathlib import Path, PurePosixPath
from typing import Any


BUNDLE_MARKER = "__BUNDLE_RESOURCE_ROOT__"
PACKAGE_NAME = "muse-sleep-lab"
REQUIRED_ENTRY_POINTS = {
    "muse-sleep-lab",
    "muse-sleep-lab-export",
    "muse-sleep-lab-record",
    "muse-sleep-lab-smoke",
}
RUNTIME_IMPORTS = ("brainflow", "edfio", "matplotlib", "mne", "numpy", "pandas", "scipy", "yasa")
ALLOWED_ABSOLUTE_DEPENDENCY_PREFIXES = ("/System/Library/", "/usr/lib/")
SENSITIVE_PATH_PATTERNS = (
    (re.compile(rb"(?<![A-Za-z]:)/" + rb"Users/[A-Za-z0-9._-]+/"), "macOS user home"),
    (re.compile(rb"/" + rb"home/[A-Za-z0-9._-]+/"), "Unix user home"),
    (re.compile(rb"/(?:private/)?var/folders/[^/\x00\s]+/[^/\x00\s]+/T/"), "macOS build temp"),
    (
        re.compile(rb"/(?:private/)?tmp/(?:gcc|clang|llvm|pip-|uv-|tmp)[^/\x00\s]*/", re.IGNORECASE),
        "compiler or package-build temp",
    ),
)
CACHE_FILE_SUFFIXES = (".pyc", ".pyo", ".nbi", ".nbc")


def _run(*args: str, cwd: Path | None = None, capture: bool = False) -> str:
    completed = subprocess.run(
        list(args),
        cwd=cwd,
        check=True,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
    )
    return completed.stdout or ""


def _is_allowed_system_path(value: str) -> bool:
    return value in {"/System/Library", "/usr/lib"} or value.startswith(ALLOWED_ABSOLUTE_DEPENDENCY_PREFIXES)


def _resource_root(app: Path) -> Path:
    return app / "Contents" / "Resources" / "MuseSleepLab"


def _site_packages(app: Path) -> Path:
    return _resource_root(app) / ".venv" / "lib" / "python3.12" / "site-packages"


def _bundled_python(app: Path) -> Path:
    return _resource_root(app) / ".venv" / "bin" / "python3"


def _materialize_symlinks(root: Path) -> None:
    links = sorted((path for path in root.rglob("*") if path.is_symlink()), key=lambda path: len(path.parts), reverse=True)
    for link in links:
        if link.is_dir():
            resolved = link.resolve(strict=True)
            replacement = link.with_name(link.name + ".materialized")
            shutil.copytree(resolved, replacement, symlinks=False)
            link.unlink()
            replacement.replace(link)
        else:
            payload = link.read_bytes()
            mode = stat.S_IMODE(link.resolve(strict=True).stat().st_mode)
            link.unlink()
            link.write_bytes(payload)
            link.chmod(mode)


def _remove_build_location_metadata(root: Path) -> None:
    for path in root.rglob("direct_url.json"):
        path.unlink()
    for path in root.rglob("*_editable*.pth"):
        path.unlink()
    for directory in sorted(root.rglob("__pycache__"), reverse=True):
        shutil.rmtree(directory)
    for suffix in CACHE_FILE_SUFFIXES:
        for path in root.rglob(f"*{suffix}"):
            path.unlink()


def _scrub_text_build_paths(root: Path, prefixes: list[Path]) -> None:
    """Redact local build prefixes from UTF-8 metadata shipped in the app."""

    replacements = {
        value: f"/redacted-build/{index}"
        for index, path in enumerate(prefixes, start=1)
        for value in {str(path.absolute()), str(path.resolve())}
        if value not in {"", "/"}
    }
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        try:
            payload = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        scrubbed = payload
        for source, replacement in replacements.items():
            scrubbed = scrubbed.replace(source, replacement)
        if scrubbed != payload:
            path.write_text(scrubbed, encoding="utf-8")


def _same_length_redaction(payload: bytes) -> bytes:
    if len(payload) < 3:
        return b"x" * len(payload)
    return b"/" + (b"x" * (len(payload) - 2)) + b"/"


def _scrub_binary_build_paths(root: Path, prefixes: list[Path]) -> None:
    """Erase build-only path prefixes without changing native-file offsets."""

    needles = {
        encoded
        for path in prefixes
        for encoded in (str(path.absolute()).encode(), str(path.resolve()).encode())
        if encoded not in {b"", b"/"}
    }
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        payload = path.read_bytes()
        scrubbed = payload
        for needle in needles:
            scrubbed = scrubbed.replace(needle, _same_length_redaction(needle))
        for pattern, _ in SENSITIVE_PATH_PATTERNS:
            while pattern.search(scrubbed):
                scrubbed = pattern.sub(lambda match: _same_length_redaction(match.group(0)), scrubbed)
        if scrubbed != payload:
            path.write_bytes(scrubbed)


def _bundle_openmp(site_packages: Path) -> dict[str, str]:
    source = site_packages / "sklearn" / ".dylibs" / "libomp.dylib"
    lightgbm = site_packages / "lightgbm" / "lib" / "lib_lightgbm.dylib"
    if not source.is_file() or not lightgbm.is_file():
        raise FileNotFoundError("locked scikit-learn OpenMP runtime or LightGBM library is missing")
    destination = lightgbm.parent / "libomp.dylib"
    shutil.copy2(source, destination)
    _run("install_name_tool", "-id", "@loader_path/libomp.dylib", str(destination))
    _run(
        "install_name_tool",
        "-change",
        "@rpath/libomp.dylib",
        "@loader_path/libomp.dylib",
        str(lightgbm),
    )
    load_commands = _run("otool", "-l", str(lightgbm), capture=True)
    for external_rpath in ("/opt/homebrew/opt/libomp/lib", "/opt/local/lib/libomp"):
        if f"path {external_rpath} " in load_commands:
            _run("install_name_tool", "-delete_rpath", external_rpath, str(lightgbm))
    dependencies = _run("otool", "-L", str(lightgbm), capture=True)
    if "@loader_path/libomp.dylib" not in dependencies:
        raise RuntimeError("LightGBM did not retain its bundle-relative OpenMP dependency")
    return {
        "source": "scikit-learn wheel runtime",
        "library": "lightgbm/lib/libomp.dylib",
        "dependency": "@loader_path/libomp.dylib",
    }


def _dylib_ids(path: Path) -> set[str]:
    output = _run("otool", "-D", str(path), capture=True)
    identifiers: set[str] = set()
    for line in output.splitlines()[1:]:
        value = line.strip()
        if not value or " (architecture " in value or value.endswith(":"):
            continue
        identifiers.add(value)
    return identifiers


def _rpaths(path: Path) -> set[str]:
    load_commands = _run("otool", "-l", str(path), capture=True).splitlines()
    results: set[str] = set()
    for index, line in enumerate(load_commands):
        if line.strip() != "cmd LC_RPATH":
            continue
        for candidate in load_commands[index + 1 : index + 5]:
            value = candidate.strip()
            if value.startswith("path "):
                results.add(value.removeprefix("path ").split(" (offset ", 1)[0])
                break
    return results


def _sanitize_native_paths(app: Path) -> None:
    for path in _mach_o_files(app):
        for rpath in sorted(_rpaths(path)):
            if rpath.startswith("/") and not _is_allowed_system_path(rpath):
                _run("install_name_tool", "-delete_rpath", rpath, str(path))
        identifiers = _dylib_ids(path)
        if any(identifier.startswith("/") and not _is_allowed_system_path(identifier) for identifier in identifiers):
            _run("install_name_tool", "-id", f"@loader_path/{path.name}", str(path))


def _license_files(dist_info: Path) -> list[Path]:
    candidates: list[Path] = []
    licenses = dist_info / "licenses"
    if licenses.is_dir():
        candidates.extend(path for path in licenses.rglob("*") if path.is_file())
    for path in dist_info.iterdir():
        if path.is_file() and path.name.upper().startswith(("LICENSE", "COPYING", "NOTICE")):
            candidates.append(path)
    return sorted(set(candidates))


def _write_license_inventory(app: Path) -> dict[str, Any]:
    site_packages = _site_packages(app)
    destination = app / "Contents" / "Resources" / "ThirdPartyLicenses"
    destination.mkdir(parents=True, exist_ok=True)
    packages: list[dict[str, Any]] = []
    for dist_info in sorted(site_packages.glob("*.dist-info")):
        metadata_path = dist_info / "METADATA"
        if not metadata_path.is_file():
            continue
        metadata = BytesParser().parsebytes(metadata_path.read_bytes())
        name = str(metadata.get("Name") or dist_info.name.removesuffix(".dist-info"))
        version = str(metadata.get("Version") or "unknown")
        expression = metadata.get("License-Expression") or metadata.get("License") or None
        package_dir = destination / "-".join(part for part in name.lower().replace("_", "-").split("-") if part)
        copied: list[str] = []
        for index, source in enumerate(_license_files(dist_info), start=1):
            package_dir.mkdir(parents=True, exist_ok=True)
            target_name = source.name if index == 1 else f"{index}-{source.name}"
            shutil.copy2(source, package_dir / target_name)
            copied.append(f"{package_dir.name}/{target_name}")
        if not expression and not copied:
            raise RuntimeError(f"installed dependency has no license metadata or included license file: {name} {version}")
        packages.append(
            {
                "name": name,
                "version": version,
                "license_expression": str(expression).strip() if expression else None,
                "license_files": copied,
            }
        )
    if not packages:
        raise RuntimeError("no installed dependency license metadata was found")
    inventory = {
        "schema_version": 1,
        "package_count": len(packages),
        "packages": sorted(packages, key=lambda item: (str(item["name"]).lower(), str(item["version"]))),
    }
    (destination / "inventory.json").write_text(json.dumps(inventory, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return inventory


def _git_state(source_root: Path) -> dict[str, object]:
    commit = _run("git", "-C", str(source_root), "rev-parse", "HEAD", capture=True).strip()
    dirty = bool(_run("git", "-C", str(source_root), "status", "--porcelain", capture=True).strip())
    return {"commit": commit, "dirty": dirty}


def _runtime_identity(app: Path) -> dict[str, Any]:
    code = (
        "import importlib, importlib.metadata, json, platform; "
        f"names={RUNTIME_IMPORTS!r}; "
        "modules={name:str(importlib.import_module(name).__file__) for name in names}; "
        f"eps=sorted(ep.name for ep in importlib.metadata.distribution({PACKAGE_NAME!r}).entry_points "
        "if ep.group=='console_scripts'); "
        f"print(json.dumps({{'version':importlib.metadata.version({PACKAGE_NAME!r}),"
        "'python':platform.python_version(),'machine':platform.machine(),'modules':modules,'entry_points':eps}))"
    )
    with tempfile.TemporaryDirectory(prefix="muse-app-runtime-") as tmp:
        environment = os.environ.copy()
        environment["MPLCONFIGDIR"] = str(Path(tmp) / "matplotlib")
        environment["NUMBA_CACHE_DIR"] = str(Path(tmp) / "numba")
        environment["PYTHONPYCACHEPREFIX"] = str(Path(tmp) / "python")
        environment["XDG_CACHE_HOME"] = str(Path(tmp) / "xdg")
        environment["MUSE_SLEEP_LAB_CACHE_DIR"] = str(Path(tmp) / "cache")
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment.pop("PYTHONPATH", None)
        try:
            completed = subprocess.run(
                [str(_bundled_python(app)), "-c", code],
                cwd=tmp,
                env=environment,
                check=True,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or "no runtime output").strip()[-4000:]
            raise RuntimeError(f"bundled runtime import failed with status {exc.returncode}: {detail}") from exc
    return json.loads(completed.stdout)


def prepare_bundle(
    app: Path,
    source_root: Path,
    *,
    signing_mode: str,
    notarization_requested: bool,
    build_paths: list[Path] | None = None,
) -> dict[str, Any]:
    app = app.resolve()
    source_root = source_root.resolve()
    _remove_build_location_metadata(_resource_root(app))
    scrub_paths = [source_root, Path.home(), *(build_paths or [])]
    openmp = _bundle_openmp(_site_packages(app))
    bundled_libpython = _resource_root(app) / ".runtime" / "lib" / "libpython3.12.dylib"
    _run("install_name_tool", "-id", "@rpath/libpython3.12.dylib", str(bundled_libpython))
    _materialize_symlinks(app)
    licenses = _write_license_inventory(app)
    identity = _runtime_identity(app)
    _remove_build_location_metadata(_resource_root(app))
    _scrub_binary_build_paths(_resource_root(app), scrub_paths)
    _scrub_text_build_paths(
        _resource_root(app),
        scrub_paths,
    )
    # Native load-command edits invalidate upstream wheel signatures. Keep
    # them last so the shell builder can immediately re-sign every Mach-O
    # before the next runtime import or launch.
    _sanitize_native_paths(app)
    plist = plistlib.loads((app / "Contents" / "Info.plist").read_bytes())
    manifest = {
        "schema_version": 1,
        "product": "Muse Sleep Lab",
        "package_version": identity["version"],
        "python_version": identity["python"],
        "architecture": identity["machine"],
        "minimum_macos": plist.get("LSMinimumSystemVersion"),
        "source": _git_state(source_root),
        "build": {
            "signing_mode": signing_mode,
            "notarization_requested": notarization_requested,
            "locked_environment": True,
            "editable_install": False,
        },
        "runtime": {
            "entry_points": identity["entry_points"],
            "imports": sorted(identity["modules"]),
            "openmp": openmp,
        },
        "licenses": {"package_count": licenses["package_count"], "inventory": "ThirdPartyLicenses/inventory.json"},
        "claims": {
            "relocatable_app_candidate": True,
            "standalone_runtime": True,
            "public_installer": False,
            "clinical": False,
            "hardware_acceptance": False,
        },
    }
    manifest_path = app / "Contents" / "Resources" / "distribution-manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def _mach_o_files(app: Path) -> list[Path]:
    results: list[Path] = []
    for path in app.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix not in {".so", ".dylib"} and not os.access(path, os.X_OK):
            continue
        output = _run("file", "-b", str(path), capture=True)
        if "Mach-O" in output:
            results.append(path)
    return results


def _external_native_dependencies(app: Path) -> list[str]:
    violations: list[str] = []
    for path in _mach_o_files(app):
        identifiers = _dylib_ids(path)
        output = _run("otool", "-L", str(path), capture=True)
        for line in output.splitlines()[1:]:
            if " (architecture " in line or line.rstrip().endswith(":"):
                continue
            dependency = line.strip().split(" (", 1)[0]
            if dependency in identifiers:
                continue
            if dependency.startswith("/") and not _is_allowed_system_path(dependency):
                violations.append(f"{path.relative_to(app)} -> {dependency}")
        for rpath in _rpaths(path):
            if rpath.startswith("/") and not _is_allowed_system_path(rpath):
                violations.append(f"{path.relative_to(app)} LC_RPATH -> {rpath}")
    return violations


def _sensitive_payload_reason(payload: bytes, needles: set[bytes]) -> str | None:
    if any(needle and needle in payload for needle in needles):
        return "explicit build path"
    for pattern, label in SENSITIVE_PATH_PATTERNS:
        if pattern.search(payload):
            return label
    return None


def _forbidden_path_hits(app: Path, forbidden_paths: list[Path]) -> list[str]:
    needles = {
        encoded
        for path in forbidden_paths
        for encoded in (str(path.absolute()).encode(), str(path.resolve()).encode())
    }
    hits: list[str] = []
    for path in app.rglob("*"):
        if not path.is_file():
            continue
        reason = _sensitive_payload_reason(path.read_bytes(), needles)
        if reason:
            hits.append(f"{path.relative_to(app).as_posix()} ({reason})")
    return hits


def validate_bundle(app: Path, *, forbidden_paths: list[Path]) -> dict[str, Any]:
    app = app.resolve()
    required = (
        app / "Contents" / "Info.plist",
        app / "Contents" / "MacOS" / "MuseSleepLabCenter",
        app / "Contents" / "Resources" / "project_path.txt",
        app / "Contents" / "Resources" / "distribution-manifest.json",
        app / "Contents" / "Resources" / "ThirdPartyLicenses" / "inventory.json",
        _bundled_python(app),
        _site_packages(app) / "muse_sleep_lab" / "static" / "index.html",
    )
    missing = [path.relative_to(app).as_posix() for path in required if not path.is_file()]
    if missing:
        raise RuntimeError("standalone bundle is missing required files: " + ", ".join(missing))
    marker = (app / "Contents" / "Resources" / "project_path.txt").read_text(encoding="utf-8").strip()
    if marker != BUNDLE_MARKER:
        raise RuntimeError("standalone bundle does not carry the bundle-relative launcher marker")
    links = [path.relative_to(app).as_posix() for path in app.rglob("*") if path.is_symlink()]
    if links:
        raise RuntimeError("standalone bundle contains symbolic links: " + ", ".join(links[:10]))
    hits = _forbidden_path_hits(app, forbidden_paths)
    if hits:
        raise RuntimeError("standalone bundle contains a build-machine path in: " + ", ".join(hits[:10]))
    native_violations = _external_native_dependencies(app)
    if native_violations:
        raise RuntimeError("standalone bundle has external native dependencies: " + ", ".join(native_violations[:10]))
    identity = _runtime_identity(app)
    if not REQUIRED_ENTRY_POINTS.issubset(set(identity["entry_points"])):
        missing_entries = sorted(REQUIRED_ENTRY_POINTS - set(identity["entry_points"]))
        raise RuntimeError("standalone runtime is missing entry points: " + ", ".join(missing_entries))
    resource_root = _resource_root(app).resolve()
    outside = [path for path in identity["modules"].values() if resource_root not in Path(path).resolve().parents]
    if outside:
        raise RuntimeError("standalone runtime imported modules outside the bundle")
    return {
        "status": "ok",
        "package_version": identity["version"],
        "python_version": identity["python"],
        "architecture": identity["machine"],
        "native_file_count": len(_mach_o_files(app)),
        "runtime_imports": sorted(identity["modules"]),
        "entry_points": identity["entry_points"],
        "build_path_hits": [],
        "external_native_dependencies": [],
    }


def validate_archive(archive: Path, *, forbidden_paths: list[Path]) -> dict[str, Any]:
    """Validate archive names, links, required content, and private path leakage."""

    archive = archive.resolve()
    needles = {
        encoded
        for path in forbidden_paths
        for encoded in (str(path.absolute()).encode(), str(path.resolve()).encode())
    }
    required = "Muse Sleep Lab.app/Contents/Resources/distribution-manifest.json"
    file_count = 0
    with zipfile.ZipFile(archive) as bundle_zip:
        members = bundle_zip.infolist()
        member_names = [member.filename for member in members]
        if len(member_names) != len(set(member_names)):
            raise RuntimeError("standalone archive contains duplicate member names")
        names = set(member_names)
        if required not in names:
            raise RuntimeError("standalone archive is missing its distribution manifest")
        for member in members:
            name = member.filename
            pure = PurePosixPath(name)
            if (
                not name.startswith("Muse Sleep Lab.app/")
                or name.startswith("/")
                or "\\" in name
                or "\x00" in name
                or ".." in pure.parts
            ):
                raise RuntimeError(f"standalone archive contains an unsafe member name: {name!r}")
            mode = member.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise RuntimeError(f"standalone archive contains a symbolic link: {name}")
            if member.is_dir():
                continue
            file_count += 1
            overlap = b""
            with bundle_zip.open(member) as handle:
                while chunk := handle.read(1024 * 1024):
                    payload = overlap + chunk
                    reason = _sensitive_payload_reason(payload, needles)
                    if reason:
                        raise RuntimeError(f"standalone archive contains {reason} in: {name}")
                    overlap = payload[-1024:]
    return {"status": "ok", "archive": archive.name, "file_count": file_count, "symbolic_links": 0}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def write_release_metadata(app: Path, archive: Path, output: Path, *, notarized: bool) -> dict[str, Any]:
    manifest_path = app / "Contents" / "Resources" / "distribution-manifest.json"
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    if archive.resolve() == output.resolve():
        raise ValueError("release metadata output must not replace the archive")
    archive_manifest = "Muse Sleep Lab.app/Contents/Resources/distribution-manifest.json"
    try:
        with zipfile.ZipFile(archive) as bundle_zip:
            archived_manifest_bytes = bundle_zip.read(archive_manifest)
    except (KeyError, zipfile.BadZipFile) as exc:
        raise ValueError("release archive does not contain a valid distribution manifest") from exc
    if archived_manifest_bytes != manifest_bytes:
        raise ValueError("release archive manifest does not match the application being described")
    if notarized:
        build = manifest.get("build", {})
        if build.get("signing_mode") != "developer-id" or build.get("notarization_requested") is not True:
            raise ValueError("notarized metadata requires a Developer ID build that requested notarization")
        _run("codesign", "--verify", "--deep", "--strict", str(app))
        _run("xcrun", "stapler", "validate", str(app))
    digest = _sha256(archive)
    metadata = {
        "schema_version": 1,
        "product": manifest["product"],
        "package_version": manifest["package_version"],
        "architecture": manifest["architecture"],
        "minimum_macos": manifest["minimum_macos"],
        "source": manifest["source"],
        "archive": {"name": archive.name, "size": archive.stat().st_size, "sha256": digest},
        "signing_mode": manifest["build"]["signing_mode"],
        "notarized": notarized,
        "stapled": notarized,
        "claims": {
            **manifest["claims"],
            # Signing and notarization are necessary but not sufficient: a
            # quarantined clean-machine launch remains a separate release gate.
            "public_installer": False,
        },
    }
    output.write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return metadata


def run_launcher_self_test(app: Path, *, timeout_s: float) -> dict[str, Any]:
    """Exercise the signed Swift launcher against its embedded authenticated backend."""

    app = app.resolve()
    executable = app / "Contents" / "MacOS" / "MuseSleepLabCenter"
    if not executable.is_file():
        raise FileNotFoundError(f"launcher executable is missing: {executable}")
    if timeout_s <= 0:
        raise ValueError("launcher self-test timeout must be positive")

    with tempfile.TemporaryDirectory(prefix="muse-launcher-self-test-") as tmp:
        private_root = Path(tmp)
        recordings = private_root / "recordings"
        environment = os.environ.copy()
        for name in ("PYTHONHOME", "PYTHONPATH", "PYTHONUSERBASE", "VIRTUAL_ENV"):
            environment.pop(name, None)
        environment.update(
            {
                "MUSE_SLEEP_LAB_LAUNCHER_SELF_TEST": "1",
                "MUSE_SLEEP_LAB_RECORDINGS_DIR": str(recordings),
                "MUSE_SLEEP_LAB_CACHE_DIR": str(private_root / "cache"),
                "MPLCONFIGDIR": str(private_root / "matplotlib"),
            }
        )
        process = subprocess.Popen(
            [str(executable)],
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            output, _ = process.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired as exc:
            os.killpg(process.pid, signal.SIGKILL)
            output, _ = process.communicate()
            raise RuntimeError(f"launcher self-test timed out after {timeout_s:g}s; output: {output[-2000:]}") from exc

        marker = "MUSE_SLEEP_LAB_LAUNCHER_SELF_TEST=ok authenticated readiness passed"
        if process.returncode != 0 or marker not in output:
            raise RuntimeError(
                f"launcher self-test failed with status {process.returncode}; output: {output[-2000:]}"
            )
        group_deadline = time.monotonic() + 2.0
        while time.monotonic() < group_deadline:
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            os.killpg(process.pid, signal.SIGKILL)
            raise RuntimeError("launcher self-test left its backend process group running")
        catalog = recordings / "muse_sleep_lab.sqlite3"
        if not catalog.is_file():
            raise RuntimeError("launcher self-test did not create its isolated SQLite catalog")
        if stat.S_IMODE(recordings.stat().st_mode) != 0o700:
            raise RuntimeError("launcher self-test recordings directory is not mode 0700")
        if stat.S_IMODE(catalog.stat().st_mode) != 0o600:
            raise RuntimeError("launcher self-test catalog is not mode 0600")
        return {
            "status": "ok",
            "launcher": "swift-app",
            "authenticated_preflight": True,
            "browser_opened": False,
            "bluetooth_prompted": False,
            "data_permissions": "recordings=0700 catalog=0600",
        }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    prepare = subparsers.add_parser("prepare")
    prepare.add_argument("--app", type=Path, required=True)
    prepare.add_argument("--source-root", type=Path, required=True)
    prepare.add_argument("--signing-mode", choices=("ad-hoc", "developer-id"), required=True)
    prepare.add_argument("--notarization-requested", action="store_true")
    prepare.add_argument("--build-path", type=Path, action="append", default=[])
    verify = subparsers.add_parser("verify")
    verify.add_argument("--app", type=Path, required=True)
    verify.add_argument("--forbid-path", type=Path, action="append", default=[])
    launcher = subparsers.add_parser("launcher-self-test")
    launcher.add_argument("--app", type=Path, required=True)
    launcher.add_argument("--timeout-s", type=float, default=45.0)
    archive = subparsers.add_parser("verify-archive")
    archive.add_argument("--archive", type=Path, required=True)
    archive.add_argument("--forbid-path", type=Path, action="append", default=[])
    release = subparsers.add_parser("release-metadata")
    release.add_argument("--app", type=Path, required=True)
    release.add_argument("--archive", type=Path, required=True)
    release.add_argument("--output", type=Path, required=True)
    release.add_argument("--notarized", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "prepare":
            result = prepare_bundle(
                args.app,
                args.source_root,
                signing_mode=args.signing_mode,
                notarization_requested=args.notarization_requested,
                build_paths=args.build_path,
            )
        elif args.command == "verify":
            result = validate_bundle(args.app, forbidden_paths=args.forbid_path)
        elif args.command == "launcher-self-test":
            result = run_launcher_self_test(args.app, timeout_s=args.timeout_s)
        elif args.command == "verify-archive":
            result = validate_archive(args.archive, forbidden_paths=args.forbid_path)
        else:
            result = write_release_metadata(args.app, args.archive, args.output, notarized=args.notarized)
    except (FileNotFoundError, RuntimeError, ValueError, subprocess.CalledProcessError, json.JSONDecodeError) as exc:
        print(f"macOS distribution check failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
