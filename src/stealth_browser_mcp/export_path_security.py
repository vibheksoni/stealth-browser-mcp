"""Path validation for files the tools export and import."""

import os
from pathlib import Path
from typing import List, Sequence

from .paths import data_dir

EXPORT_ALLOWED_DIRS_ENV = "BROWSER_EXPORT_ALLOWED_DIRS"
SCREENSHOT_SUFFIXES = {"png": (".png",), "jpeg": (".jpg", ".jpeg")}
NETWORK_DATA_SUFFIXES = (".json",)
DEBUG_LOG_SUFFIXES = (".json", ".pkl", ".pkl.gz")


def get_export_roots() -> List[Path]:
    """
    Return the directories that export tools may write to.

    Returns:
        List[Path]: Absolute configured directories, or the exports folder in the
            data directory when none are configured.
    """
    configured = [
        item.strip().strip('"')
        for item in os.getenv(EXPORT_ALLOWED_DIRS_ENV, "").split(os.pathsep)
        if item.strip()
    ]
    if not configured:
        return [data_dir() / "exports"]
    roots = [Path(item).expanduser() for item in configured]
    for root in roots:
        if not root.is_absolute():
            raise ValueError(f"Export root must be absolute: {root}")
    return roots


def _resolve_in_roots(path_value: str, suffixes: Sequence[str]) -> Path:
    """
    Resolve a path and require it to be inside an export root.

    The path is compared as text before it is resolved, so a network path
    outside the roots is rejected without contacting its host.

    Args:
        path_value (str): Requested path. Relative paths start at the first root.
        suffixes (Sequence[str]): Allowed file name endings.

    Returns:
        Path: Resolved path inside an export root.
    """
    if not isinstance(path_value, str) or not path_value.strip():
        raise ValueError("File path must be a non-empty string")
    if not path_value.lower().endswith(tuple(suffixes)):
        raise ValueError(f"File path must end with {' or '.join(suffixes)}: {path_value}")

    roots = get_export_roots()
    resolved_roots = [root.resolve() for root in roots]
    requested = Path(os.path.normpath(roots[0] / Path(path_value).expanduser()))
    if any(requested.is_relative_to(root) for root in [*roots, *resolved_roots]):
        resolved = requested.resolve()
        if any(resolved.is_relative_to(root) for root in resolved_roots):
            return resolved

    allowed = ", ".join(str(root) for root in resolved_roots)
    raise ValueError(
        f"File path is outside allowed export directories: {path_value}. "
        f"Use a relative path, or set {EXPORT_ALLOWED_DIRS_ENV} to include its directory. "
        f"Allowed directories: {allowed}"
    )


def resolve_export_path(path_value: str, suffixes: Sequence[str]) -> Path:
    """
    Validate a path for a new export file and create its parent directory.

    Args:
        path_value (str): Requested path. Relative paths start at the first export root.
        suffixes (Sequence[str]): Allowed file name endings.

    Returns:
        Path: Resolved path that does not exist yet.
    """
    path = _resolve_in_roots(path_value, suffixes)
    if path.exists():
        raise ValueError(f"File already exists, choose another name: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def resolve_import_path(path_value: str, suffixes: Sequence[str]) -> Path:
    """
    Validate a path for reading back an exported file.

    Args:
        path_value (str): Requested path. Relative paths start at the first export root.
        suffixes (Sequence[str]): Allowed file name endings.

    Returns:
        Path: Resolved path of an existing file.
    """
    path = _resolve_in_roots(path_value, suffixes)
    if not path.is_file():
        raise ValueError(f"File does not exist: {path_value}")
    return path
