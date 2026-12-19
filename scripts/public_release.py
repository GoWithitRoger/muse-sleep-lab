"""Build and validate a deliberately allowlisted public source tree.

The working repository contains private maintainer evidence and history. This
module keeps that repository intact while providing a fail-closed export and
scrub check for a separate public staging tree.
"""

from __future__ import annotations

import argparse
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


PUBLIC_FILES = (
    ".github",
    ".gitignore",
    ".python-version",
    "CHANGELOG.md",
    "CODE_OF_CONDUCT.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "PRIVACY.md",
    "README.md",
    "SECURITY.md",
    "SUPPORT.md",
    "THIRD_PARTY_NOTICES.md",
    "pyproject.toml",
    "uv.lock",
)

PUBLIC_DIRECTORIES = ("macos", "muse_sleep_lab", "scripts", "tests", "web")

PUBLIC_DOC_FILES = (
    "docs/adr/0001-bounded-durable-recording-pipeline.md",
    "docs/capture-integrity.md",
    "docs/architecture.md",
    "docs/dependency-policy.md",
    "docs/distribution.md",
    "docs/hardware-compatibility.md",
    "docs/index.md",
    "docs/project-scope.md",
    "docs/public-release-contract.md",
    "docs/public-release-manifest.md",
    "docs/public-roadmap.md",
    "docs/results-viewer.md",
    "docs/scorer-result-schema.md",
    "docs/synthetic-fixtures.md",
    "docs/synthetic-showcase.md",
    "docs/troubleshooting.md",
)

DENIED_PATH_PARTS = (
    ".codex",
    ".venv",
    ".worktrees",
    "AGENTS.md",
    "CLAUDE.md",
    "log.md",
    "recordings",
    "dist",
    ".build",
)

DENIED_PATH_PREFIXES = (
    "docs/history/",
    "docs/hardware-acceptance.md",
    "docs/agent-playbook.md",
    "docs/orchestration.md",
    "docs/going-public-readiness.html",
    "docs/aisleep-integration-spike-plan.md",
)

_CONTENT_RULES = (
    (
        "absolute-user-path",
        re.compile(r"(?:/" + "Users/|/" + "home/|[A-Z]:\\\\" + "Users\\\\)"),
    ),
    (
        "real-muse-identifier",
        re.compile(r"\bMuseS-(?!(?:1234|XXXX)\b)[A-Za-z0-9]{4,}\b", re.IGNORECASE),
    ),
    ("recording-session-path", re.compile(r"\brecordings/20\d{6}-\d{6}\b")),
    (
        "credential-marker",
        re.compile(r"\b(?:ghp_|github_pat_|sk-)[A-Za-z0-9_-]{20,}\b"),
    ),
)

_IGNORED_TREE_PARTS = {
    ".git",
    ".venv",
    ".worktrees",
    ".build",
    "dist",
    "node_modules",
    "recordings",
    "__pycache__",
}


@dataclass(frozen=True)
class Violation:
    path: str
    rule: str
    line: int | None = None


def _is_denied_path(relative_path: str) -> str | None:
    path = relative_path.replace("\\", "/").strip("/")
    parts = set(path.split("/"))
    for denied in DENIED_PATH_PARTS:
        if denied in parts or path == denied:
            return "denied-path"
    for prefix in DENIED_PATH_PREFIXES:
        if path == prefix.rstrip("/") or path.startswith(prefix):
            return "denied-path"
    return None


def _scan_bytes(relative_path: str, payload: bytes) -> list[Violation]:
    if b"\x00" in payload:
        return []
    text = payload.decode("utf-8", errors="replace")
    violations: list[Violation] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for rule, pattern in _CONTENT_RULES:
            if pattern.search(line):
                violations.append(Violation(relative_path, rule, line_number))
    return violations


def scan_tree(root: Path) -> list[Violation]:
    """Scan a checkout without printing sensitive matching content."""

    root = root.resolve()
    if not root.is_dir():
        raise ValueError(f"scan root is not a directory: {root}")
    violations: list[Violation] = []
    for directory, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        directory_path = Path(directory)
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            path = directory_path / dirname
            relative_path = path.relative_to(root).as_posix()
            if dirname in _IGNORED_TREE_PARTS:
                continue
            if path.is_symlink():
                violations.append(Violation(relative_path, "symlink"))
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs
        for filename in sorted(filenames):
            path = directory_path / filename
            relative_path = path.relative_to(root).as_posix()
            if path.is_symlink():
                violations.append(Violation(relative_path, "symlink"))
                continue
            denied_rule = _is_denied_path(relative_path)
            if denied_rule:
                violations.append(Violation(relative_path, denied_rule))
            violations.extend(_scan_bytes(relative_path, path.read_bytes()))
    return violations


def _run_git(repository: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repository), *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ).stdout


def scan_history(repository: Path, ref: str) -> list[Violation]:
    """Scan every reachable snapshot in one selected Git ref."""

    violations: list[Violation] = []
    commits = _run_git(repository, "rev-list", ref).decode().splitlines()
    for commit in commits:
        archive = _run_git(repository, "archive", "--format=tar", commit)
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as bundle:
            for member in bundle.getmembers():
                relative_path = member.name.replace("\\", "/")
                denied_rule = _is_denied_path(relative_path)
                if denied_rule:
                    violations.append(Violation(relative_path, denied_rule))
                if member.isfile():
                    extracted = bundle.extractfile(member)
                    if extracted is not None:
                        violations.extend(_scan_bytes(relative_path, extracted.read()))
    return violations


def scan_refs(repository: Path) -> list[Violation]:
    """Reject local-only refs that must never be mirrored to a public repo."""

    refs = _run_git(repository, "for-each-ref", "--format=%(refname)").decode().splitlines()
    violations: list[Violation] = []
    for ref in refs:
        if (
            ref == "refs/heads/main"
            or ref.startswith("refs/tags/")
            or ref.startswith("refs/remotes/origin/")
        ):
            continue
        violations.append(Violation(ref, "non-public-ref"))
    return violations


def _copy_path(source: Path, destination: Path, relative: str) -> None:
    source_path = source / relative
    destination_path = destination / relative
    if source_path.is_symlink():
        raise ValueError(f"public export source contains a symlink: {relative}")
    if source_path.is_dir():
        for directory, dirnames, filenames in os.walk(source_path, topdown=True, followlinks=False):
            directory_path = Path(directory)
            kept_directories: list[str] = []
            for name in dirnames:
                if name in _IGNORED_TREE_PARTS:
                    continue
                candidate = directory_path / name
                if candidate.is_symlink():
                    nested = candidate.relative_to(source).as_posix()
                    raise ValueError(f"public export source contains a symlink: {nested}")
                kept_directories.append(name)
            dirnames[:] = kept_directories
            for name in filenames:
                if name == ".DS_Store" or name.endswith(".pyc"):
                    continue
                candidate = directory_path / name
                if candidate.is_symlink():
                    nested = candidate.relative_to(source).as_posix()
                    raise ValueError(f"public export source contains a symlink: {nested}")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    if source_path.is_dir():
        shutil.copytree(
            source_path,
            destination_path,
            dirs_exist_ok=True,
            # Preserve a link if one appears after the preflight walk so a
            # copy race cannot dereference private content into the export.
            symlinks=True,
            ignore=shutil.ignore_patterns(*_IGNORED_TREE_PARTS, ".DS_Store", "*.pyc"),
        )
    else:
        shutil.copy2(source_path, destination_path)


def export_public_tree(source: Path, destination: Path, *, replace: bool = False) -> list[Violation]:
    """Copy the allowlist and return any scrub violations in the result."""

    source = source.resolve()
    destination = destination.resolve()
    if destination == source or source in destination.parents:
        raise ValueError("public export destination must be outside the source checkout")
    if destination.exists():
        if not replace:
            raise FileExistsError(f"destination already exists: {destination}; use --replace")
        shutil.rmtree(destination)
    destination.mkdir(parents=True)

    missing: list[str] = []
    paths = (*PUBLIC_FILES, *PUBLIC_DIRECTORIES, *PUBLIC_DOC_FILES)
    for relative in paths:
        if not (source / relative).exists():
            missing.append(relative)
            continue
        _copy_path(source, destination, relative)
    if missing:
        raise FileNotFoundError("public export prerequisites are missing: " + ", ".join(missing))
    return scan_tree(destination)


def _format_violations(violations: Iterable[Violation]) -> str:
    return "\n".join(
        f"{item.path}:{item.line or '-'}: {item.rule}" for item in violations
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    check = subparsers.add_parser("check", help="scan a tree and optional selected Git history")
    check.add_argument("--root", type=Path, default=Path("."))
    check.add_argument("--history-ref")
    check.add_argument("--repository", type=Path)
    check.add_argument("--require-main-only", action="store_true")

    export = subparsers.add_parser("export", help="copy the public allowlist to a staging directory")
    export.add_argument("--source", type=Path, default=Path("."))
    export.add_argument("--output", type=Path, required=True)
    export.add_argument("--replace", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "check":
            root = args.root.resolve()
            violations = scan_tree(root)
            repository = (args.repository or root).resolve()
            if args.history_ref:
                violations.extend(scan_history(repository, args.history_ref))
            if args.require_main_only:
                violations.extend(scan_refs(repository))
        else:
            violations = export_public_tree(args.source, args.output, replace=args.replace)
    except (FileExistsError, FileNotFoundError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"public release check could not run: {exc}", file=sys.stderr)
        return 2

    if violations:
        print("public release check failed:")
        print(_format_violations(violations))
        return 1
    print("public release check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
