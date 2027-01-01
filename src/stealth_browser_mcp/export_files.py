"""Save exports in any local folder without destroying files the server did not write."""

import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Dict, List

from .paths import data_dir

RECORD_NAME = "written_files.json"
BACKUP_DIR = "replaced"
MAX_RECORDS = 2000
MAX_INSPECT_BYTES = 64 * 1024 * 1024
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ""}
DATA_SUFFIXES = {".json", ".har", ".txt", ".log"}
EXPORT_KEYS = ({"requests", "responses"}, {"log"}, {"cookies", "origins"}, {"summary", "all_errors"})


def allowed_local_suffixes(suffixes) -> set:
    """
    Return the file endings a local export may use.

    Args:
        suffixes (Sequence[str]): Endings of the export format.

    Returns:
        set: The format's endings and the other endings of the same kind.
    """
    requested = {Path(f"x{suffix}").suffix for suffix in suffixes}
    return IMAGE_SUFFIXES if requested <= IMAGE_SUFFIXES else requested | DATA_SUFFIXES


def _records() -> Dict[str, List[int]]:
    try:
        records = json.loads((data_dir() / RECORD_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return records if isinstance(records, dict) else {}


def _signature(path: Path) -> List[int]:
    details = path.stat()
    return [details.st_size, details.st_mtime_ns]


def _looks_like_export(path: Path) -> bool:
    """
    Check whether a file holds an image or one of this server's JSON exports.

    Args:
        path (Path): Existing file.

    Returns:
        bool: True when replacing it after a backup is expected.
    """
    if path.suffix.lower() in IMAGE_SUFFIXES:
        with path.open("rb") as handle:
            head = handle.read(12)
        return head.startswith((b"\x89PNG", b"\xff\xd8\xff")) or (head[:4] == b"RIFF" and head[8:] == b"WEBP")
    if path.suffix.lower() not in DATA_SUFFIXES or path.stat().st_size > MAX_INSPECT_BYTES:
        return False
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(content, dict) and any(keys <= set(content) for keys in EXPORT_KEYS)


def can_replace(path: Path) -> bool:
    """
    Check whether an export may use a path that already exists.

    Args:
        path (Path): Resolved existing path.

    Returns:
        bool: True for a file this server wrote, an image, or a JSON export.
    """
    if not path.is_file():
        return False
    return _records().get(str(path)) == _signature(path) or _looks_like_export(path)


def save_export(path: Path, data: bytes) -> Path:
    """
    Write an export that only this user can read, backing up a replaced file the server did not write.

    Args:
        path (Path): Resolved and checked path.
        data (bytes): File content.

    Returns:
        Path: The written path.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    records = _records()
    if path.exists() and records.get(str(path)) != _signature(path):
        backups = data_dir() / BACKUP_DIR
        backups.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, backups / f"{time.time_ns()}-{path.name}")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        os.chmod(path, 0o600)
        handle.write(data)
    records.pop(str(path), None)
    records[str(path)] = _signature(path)
    while len(records) > MAX_RECORDS:
        records.pop(next(iter(records)))
    _save_records(records)
    return path


def _save_records(records: Dict[str, List[int]]) -> None:
    """
    Store the written file records in one step.

    Args:
        records (Dict[str, List[int]]): Size and modification time by path.
    """
    folder = data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=folder, prefix=RECORD_NAME)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(records, handle)
        os.replace(temporary, folder / RECORD_NAME)
    except OSError:
        Path(temporary).unlink(missing_ok=True)
