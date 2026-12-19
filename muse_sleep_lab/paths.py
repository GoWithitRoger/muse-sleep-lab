"""Stable locations for private Muse Sleep Lab application data."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any


RECORDINGS_DIR_ENV = "MUSE_SLEEP_LAB_RECORDINGS_DIR"


def default_recordings_dir(
    *,
    module_file: Path | None = None,
    platform_name: str | None = None,
    home: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Return a stable private-data root for source or installed execution."""

    environment = os.environ if environ is None else environ
    override = environment.get(RECORDINGS_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser()

    source_root = _source_checkout_root(module_file or Path(__file__))
    if source_root is not None:
        return source_root / "recordings"

    user_home = (home or Path.home()).expanduser()
    platform = platform_name or sys.platform
    if platform == "darwin":
        return user_home / "Library" / "Application Support" / "Muse Sleep Lab" / "recordings"
    if platform == "win32":
        appdata = environment.get("LOCALAPPDATA", "").strip()
        return (Path(appdata).expanduser() if appdata else user_home / "AppData" / "Local") / "Muse Sleep Lab" / "recordings"
    xdg_data_home = environment.get("XDG_DATA_HOME", "").strip()
    data_home = Path(xdg_data_home).expanduser() if xdg_data_home else user_home / ".local" / "share"
    return data_home / "muse-sleep-lab" / "recordings"


def _source_checkout_root(module_file: Path) -> Path | None:
    resolved = module_file.resolve()
    for candidate in resolved.parents:
        if (
            (candidate / "pyproject.toml").is_file()
            and (candidate / "muse_sleep_lab").is_dir()
            and (candidate / "scripts").is_dir()
        ):
            return candidate
    return None


# Catalog paths (SQLite rows, manifests, analysis JSON) are stored relative to
# the recordings root so the root can be moved or renamed without breaking
# existing sessions. Older data holds absolute paths, or paths relative to the
# project checkout ("recordings/<session>/..."); readers accept all three.
STORE_DB_NAME = "muse_sleep_lab.sqlite3"
LEGACY_ROOT_NAME = "recordings"


def find_recordings_root(path: Path | str) -> Path | None:
    """Return the nearest enclosing directory that holds the lab catalog."""

    candidate = Path(path).expanduser()
    for directory in (candidate, *candidate.parents):
        if (directory / STORE_DB_NAME).is_file():
            return directory
    return None


def stored_path(path: Path | str, root: Path) -> str:
    """Return the catalog form of ``path``: root-relative POSIX when inside ``root``."""

    resolved = resolve_stored_path(path, root)
    relative = _relative_inside(resolved, root)
    return relative if relative is not None else str(path)


def resolve_stored_path(value: Path | str, root: Path) -> Path:
    """Resolve a catalog path written by any version against the current root.

    Relative values are anchored at ``root``. A legacy project-relative value
    ("recordings/<session>/...") drops its leading component. A legacy absolute
    value outside ``root`` maps to the same suffix after a ``recordings`` (or
    current root name) component under ``root`` when that exists, so a copied
    tree never reads from the folder it was copied from; otherwise it is
    returned unchanged. Callers must still apply their own containment checks.
    """

    path = Path(value).expanduser()
    if not path.is_absolute():
        parts = path.parts
        if len(parts) > 1 and parts[0] == LEGACY_ROOT_NAME:
            stripped = root.joinpath(*parts[1:])
            anchored = root / path
            return anchored if anchored.exists() and not stripped.exists() else stripped
        return root / path
    if _relative_inside(path, root) is not None:
        return path
    parts = path.parts
    for index, name in enumerate(parts[:-1]):
        if name in {LEGACY_ROOT_NAME, root.name}:
            remapped = root.joinpath(*parts[index + 1 :])
            if remapped.exists():
                return remapped
    return path


def relativize_tree(value: Any, root: Path) -> Any:
    """Rewrite every string that names a location inside ``root`` as root-relative."""

    if isinstance(value, dict):
        return {key: relativize_tree(item, root) for key, item in value.items()}
    if isinstance(value, list):
        return [relativize_tree(item, root) for item in value]
    if isinstance(value, str) and _looks_like_catalog_path(value):
        relative = _relative_inside(resolve_stored_path(value, root), root)
        if relative is not None:
            return relative
    return value


def _looks_like_catalog_path(value: str) -> bool:
    if "\n" in value or not value:
        return False
    return value.startswith("/") or value.startswith(f"{LEGACY_ROOT_NAME}/")


def _relative_inside(path: Path, root: Path) -> str | None:
    if not path.is_absolute():
        return None
    for candidate in (Path(os.path.normpath(path)), _resolve_quietly(path)):
        try:
            return candidate.relative_to(root).as_posix()
        except ValueError:
            continue
    return None


def _resolve_quietly(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path


def resolve_tree(value: Any, root: Path) -> Any:
    """Expand root-relative path strings written by :func:`relativize_tree`.

    Only strings with a directory separator that name an existing location
    under ``root`` are expanded, so identifiers and labels pass through.
    Values that climb out of ``root`` are never expanded.
    """

    if isinstance(value, dict):
        return {key: resolve_tree(item, root) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_tree(item, root) for item in value]
    if isinstance(value, str) and "/" in value and "\n" not in value and not value.startswith("/") and "://" not in value:
        candidate = resolve_stored_path(value, root)
        if candidate.exists() and _relative_inside(candidate, root) is not None:
            return str(candidate)
    return value


def catalog_json(value: Any, destination: Path | str) -> Any:
    """Prepare a JSON payload for ``destination``: root-relative paths inside a lab root."""

    root = find_recordings_root(Path(destination).expanduser().parent)
    return relativize_tree(value, root.resolve()) if root is not None else value


# JSON fields that always hold a filesystem path, whether or not it exists yet.
# Every string inside an ``outputs`` mapping is a path as well.
PATH_FIELDS = frozenset(
    {
        "analysis_session_dir",
        "capture_chain_file",
        "edf_file",
        "hypnogram_csv",
        "input_snapshot_dir",
        "log_file",
        "manifest_path",
        "output_csv",
        "output_dir",
        "path",
        "session_dir",
        "source_session_dir",
    }
)


def resolve_path_fields(value: Any, root: Path) -> Any:
    """Resolve the known path fields of a JSON payload read from the catalog."""

    return _resolve_path_fields(value, root, is_path=False)


def _resolve_path_fields(value: Any, root: Path, *, is_path: bool) -> Any:
    if isinstance(value, dict):
        return {
            key: _resolve_path_fields(item, root, is_path=is_path or key in PATH_FIELDS or key == "outputs")
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_resolve_path_fields(item, root, is_path=False) for item in value]
    if is_path and isinstance(value, str) and value:
        if escapes_root(value):
            return None
        return str(resolve_stored_path(value, root))
    return value


def escapes_root(value: str) -> bool:
    """True for a relative stored path that climbs out of the directory it is anchored at."""

    path = Path(value)
    return not path.is_absolute() and ".." in path.parts


def resolve_catalog_output(value: str, session_dir: Path) -> Path | None:
    """Return the existing file a stored output path names, if the session's lab root has it."""

    if escapes_root(value):
        return None
    root = find_recordings_root(session_dir)
    if root is None:
        return None
    resolved_root = root.resolve()
    candidate = resolve_stored_path(value, resolved_root)
    if _relative_inside(candidate, resolved_root) is None:
        return None
    return candidate if candidate.exists() else None
