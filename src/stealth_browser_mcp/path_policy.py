"""Confine caller file paths to data_dir and block dangerous URL schemes (SB-83 / F7, F12)."""
from __future__ import annotations

import hashlib
import ipaddress
import os
import re
from pathlib import Path
from typing import List, Optional, Sequence, Union
from urllib.parse import unquote, urlsplit

from .export_files import allowed_local_suffixes, can_replace, save_export
from .file_upload_security import FILE_UPLOAD_ALLOWED_DIRS_ENV, _split_configured_roots
from .local_access import is_local_caller
from .paths import data_dir, is_network_path

ALLOW_FILE_URLS_ENV = "STEALTH_ALLOW_FILE_URLS"
EXPORT_DIRS_ENV = "STEALTH_EXPORT_DIRS"
ALLOWED_URL_SCHEMES = frozenset({"http", "https", "data", "blob"})
ALLOWED_ABOUT_URLS = frozenset({"about:blank", "about:srcdoc"})
LOCAL_PAGE_SUFFIXES = (
    ".html", ".htm", ".xhtml", ".svg", ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp",
)
BROWSER_INFO_PAGES = frozenset({"version", "gpu", "newtab", "new-tab-page", "media-internals", "webrtc-internals"})
METADATA_HOSTS = frozenset({"metadata", "metadata.google.internal", "metadata.goog"})
METADATA_ADDRESSES = frozenset({"100.100.100.200", "fd00:ec2::254"})
EXPORTS_DIR = "exports"
SAVED_SESSIONS_DIR = "saved_sessions"
JSON_SUFFIXES = (".json",)
HAR_SUFFIXES = (".har", ".json")
DEBUG_LOG_SUFFIXES = (".json", ".pkl", ".pkl.gz")
SCREENSHOT_SUFFIXES = {"png": (".png",), "jpeg": (".jpg", ".jpeg")}


class PathPolicyError(ValueError):
    """Raised when a caller path or URL is not allowed."""


def _truthy_env(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on", "enabled"}


def _configured_roots(env_name: str) -> List[Path]:
    roots: List[Path] = []
    configured = _split_configured_roots(os.getenv(env_name))
    if configured:
        for raw in configured:
            try:
                roots.append(Path(raw).expanduser().resolve())
            except OSError:
                continue
    return roots


def session_workspace_dir() -> Path:
    """Return the caller's file workspace.

    stdio (no MCP session) uses data_dir(). HTTP sessions are confined to
    data_dir()/clients/<session>/ so one session cannot read or write
    another's saved sessions, exports, or clone files.
    """
    root = data_dir().resolve()
    try:
        from .mcp_sessions import get_http_session_id
        sid = get_http_session_id()
    except Exception:
        sid = None
    if not sid:
        return root
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", str(sid))[:80].strip("._")
    if not safe:
        safe = hashlib.sha256(str(sid).encode("utf-8")).hexdigest()[:16]
    path = (root / "clients" / safe)
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    try:
        resolved = path.resolve()
    except OSError:
        return path
    clients_root = (root / "clients").resolve()
    if not _is_under(resolved, clients_root):
        fallback = clients_root / hashlib.sha256(str(sid).encode("utf-8")).hexdigest()[:16]
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback
    return resolved


def _workspace_roots() -> List[Path]:
    """
    Return the workspace folders that caller paths may use.

    Returns:
        List[Path]: The session workspace for HTTP callers, otherwise the exports
            and saved session folders, which keeps a source checkout's own files
            out of reach.
    """
    workspace = session_workspace_dir()
    if workspace != data_dir().resolve():
        return [workspace]
    return [workspace / EXPORTS_DIR, workspace / SAVED_SESSIONS_DIR]


def allowed_read_roots() -> List[Path]:
    """
    Return the folders that caller file paths may be read from.

    Returns:
        List[Path]: Workspace and upload folders. The export list is added only for
            local callers, because HTTP clients share it and must not read each
            other's saved sessions.
    """
    roots = _workspace_roots()
    if session_workspace_dir() == data_dir().resolve():
        roots.extend(_configured_roots(EXPORT_DIRS_ENV))
    roots.extend(_configured_roots(FILE_UPLOAD_ALLOWED_DIRS_ENV))
    return roots


def allowed_write_roots() -> List[Path]:
    """Directories that caller file paths may be written under (workspace + export list).

    BROWSER_FILE_UPLOAD_ALLOWED_DIRS is read-only and is not included.
    The shared data_dir() root is replaced by the per-session workspace when
    an MCP session is active, so one session cannot read another session's files.
    """
    roots = _workspace_roots()
    roots.extend(_configured_roots(EXPORT_DIRS_ENV))
    return roots


def allowed_file_roots() -> List[Path]:
    """Backward-compatible alias for read roots."""
    return allowed_read_roots()


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def resolve_under_root(path: Union[str, Path], root: Union[str, Path]) -> Path:
    """Resolve path and require it to stay under root, including symlink escapes."""
    root_path = Path(root).expanduser().resolve()
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = root_path / candidate
    lexical = Path(os.path.normpath(candidate))
    if is_network_path(lexical) and not any(
        _is_under(lexical, base) for base in (Path(root).expanduser(), root_path)
    ):
        raise PathPolicyError(
            "rejected path {!r}: must stay under {}".format(path, root_path)
        )
    try:
        resolved = lexical.resolve()
    except OSError as exc:
        raise PathPolicyError("rejected path {!r}: {}".format(path, exc)) from exc
    if not _is_under(resolved, root_path):
        raise PathPolicyError(
            "rejected path {!r}: must stay under {}".format(path, root_path)
        )
    return resolved


def resolve_managed_path(
    path: Union[str, Path],
    *,
    must_exist: bool = False,
    for_write: bool = False,
) -> Path:
    """Resolve a caller path under the read roots, or the write roots when for_write."""
    last_error: Optional[PathPolicyError] = None
    roots = allowed_write_roots() if for_write else allowed_read_roots()
    for root in roots:
        try:
            resolved = resolve_under_root(path, root)
        except PathPolicyError as exc:
            last_error = exc
            continue
        if must_exist and not resolved.is_file():
            last_error = PathPolicyError("rejected path {!r}: file not found".format(path))
            continue
        return resolved
    if last_error is not None:
        raise last_error
    raise PathPolicyError("rejected path {!r}: no allowed roots".format(path))


def resolve_export_path(path: str, suffixes: Sequence[str]) -> Path:
    """
    Validate a path for a new export file.

    Args:
        path (str): Requested path. Relative paths start at the working directory for
            local callers and at the exports folder otherwise.
        suffixes (Sequence[str]): Allowed file name endings.

    Returns:
        Path: Resolved path that is new, or that a local caller may replace.
    """
    if is_local_caller():
        resolved = _resolve_local_file(path, allowed_local_suffixes(suffixes))
        if resolved.exists() and not can_replace(resolved):
            raise PathPolicyError(
                "rejected path {!r}: the existing file is not an image or an export, choose another name".format(path)
            )
        return resolved
    if not str(path).lower().endswith(tuple(suffixes)):
        raise PathPolicyError("rejected path {!r}: must end with {}".format(path, " or ".join(suffixes)))
    resolved = resolve_managed_path(path, for_write=True)
    if resolved.exists():
        raise PathPolicyError("rejected path {!r}: file already exists, choose another name".format(path))
    return resolved


def _resolve_local_file(path: Union[str, Path], suffixes: set) -> Path:
    """
    Resolve a file path given by a local caller.

    Args:
        path (Union[str, Path]): Requested path, absolute or relative to the working directory.
        suffixes (set): Allowed file name endings.

    Returns:
        Path: Resolved path on this machine.
    """
    candidate = Path(path).expanduser()
    if is_network_path(candidate) and not any(_is_under(candidate, root) for root in allowed_write_roots()):
        raise PathPolicyError("rejected path {!r}: network paths need {}".format(path, EXPORT_DIRS_ENV))
    try:
        resolved = candidate.resolve()
    except (OSError, ValueError) as exc:
        raise PathPolicyError("rejected path {!r}: {}".format(path, exc)) from exc
    name = resolved.name
    if not name or name.startswith(".") or ":" in name or resolved.suffix.lower() not in suffixes:
        raise PathPolicyError(
            "rejected path {!r}: use a file name ending in {}".format(path, ", ".join(sorted(filter(None, suffixes))))
        )
    return resolved


def write_export(path: Union[str, Path], data: bytes, suffixes: Sequence[str]) -> Path:
    """
    Write an export file for the current caller.

    Args:
        path (Union[str, Path]): Requested path.
        data (bytes): File content.
        suffixes (Sequence[str]): File name endings of the export format.

    Returns:
        Path: The written path.
    """
    resolved = resolve_export_path(str(path), suffixes)
    return save_export(resolved, data) if is_local_caller() else write_private_bytes(resolved, data)


def write_private_bytes(path: Union[str, Path], data: bytes) -> Path:
    """Write data to a confined path with mode 0600, refusing symlink escapes."""
    resolved = resolve_managed_path(path, for_write=True)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved = resolve_managed_path(resolved, for_write=True)
    data_root = data_dir().resolve()
    if resolved.exists() and not _is_under(resolved, data_root):
        raise PathPolicyError(
            "refusing to overwrite an existing file outside the data directory: {!r}".format(path)
        )
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(resolved), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            fd = -1
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.chmod(str(resolved), 0o600)
        except OSError:
            pass
    return resolved


def write_private_text(path: Union[str, Path], text: str) -> Path:
    """Write text to a confined path with mode 0600."""
    return write_private_bytes(path, text.encode("utf-8"))


def write_mode_0600(path: Union[str, Path], text: str) -> Path:
    """Write text with mode 0600 at a path the caller already chose.

    Use this for server-chosen output files (element clones, large responses)
    so they are never world-readable. Caller paths still go through
    write_private_text, which confines them to the write roots.
    """
    resolved = Path(path)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(resolved), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            fd = -1
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.chmod(str(resolved), 0o600)
        except OSError:
            pass
    return resolved


def read_managed_text(path: Union[str, Path]) -> str:
    """
    Read an existing data file for the current caller.

    Args:
        path (Union[str, Path]): Requested path.

    Returns:
        str: File content.
    """
    try:
        resolved = resolve_managed_path(path, must_exist=True)
    except PathPolicyError:
        if not is_local_caller():
            raise
        resolved = _resolve_local_file(path, allowed_local_suffixes(HAR_SUFFIXES))
    return resolved.read_text(encoding="utf-8")


def file_urls_allowed() -> bool:
    """True when STEALTH_ALLOW_FILE_URLS=1 permits file:/chrome:/devtools: navigation."""
    return _truthy_env(ALLOW_FILE_URLS_ENV)


def _parse_browser_ip(host: str) -> Optional[Union[ipaddress.IPv4Address, ipaddress.IPv6Address]]:
    """
    Parse an IP host the way browsers do, with short, hex, and octal IPv4 forms.

    Args:
        host (str): Host name without brackets.

    Returns:
        Optional[Union[IPv4Address, IPv6Address]]: Address, or None for a name.
    """
    try:
        return ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        pass
    parts = host.split(".")
    try:
        numbers = [
            int(part[2:] or "0", 16) if part.startswith("0x")
            else int(part, 8 if len(part) > 1 and part.startswith("0") else 10)
            for part in parts
        ]
        if len(parts) > 4 or any(number < 0 or number > 255 for number in numbers[:-1]):
            return None
        value = numbers[-1]
        if value < 0 or value >= 256 ** (5 - len(parts)):
            return None
        for index, number in enumerate(numbers[:-1]):
            value |= number << (8 * (3 - index))
        return ipaddress.IPv4Address(value)
    except ValueError:
        return None


def is_metadata_url(url: str) -> bool:
    """
    Check whether a URL points at a cloud metadata or link-local address.

    Args:
        url (str): URL to check.

    Returns:
        bool: True for known metadata hosts and link-local addresses, in any
            notation a browser accepts.
    """
    try:
        host = unquote(urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if host in METADATA_HOSTS:
        return True
    address = _parse_browser_ip(host)
    if address is None:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    return address.is_link_local or str(address) in METADATA_ADDRESSES


def _is_safe_local_page(url: str) -> bool:
    """
    Check for a local web page or image, or a harmless browser information page.

    Args:
        url (str): URL without control characters.

    Returns:
        bool: True when a local caller may open it without a flag.
    """
    parts = urlsplit(url.replace("\\", "/"))
    if parts.scheme in {"chrome", "about"}:
        return (parts.netloc or parts.path).strip("/").lower() in BROWSER_INFO_PAGES
    path = unquote(parts.path).replace("\\", "/")
    name = path.rsplit("/", 1)[-1]
    return (
        parts.scheme == "file"
        and parts.netloc.lower() in {"", "localhost"}
        and not path.startswith("//")
        and not set(name) & {":", "\0"}
        and name.lower().endswith(LOCAL_PAGE_SUFFIXES)
    )


def reject_blocked_url(url: str) -> str:
    """
    Return a URL that is safe to open, or raise for a blocked one.

    Args:
        url (str): Requested URL.

    Returns:
        str: URL without surrounding control characters and spaces.

    Raises:
        PathPolicyError: If the scheme or the host is blocked.
    """
    if url is None:
        raise PathPolicyError("url is required")
    cleaned = re.sub(r"[\t\r\n]", "", str(url)).strip("".join(map(chr, range(33))))
    if is_metadata_url(cleaned.replace("\\", "/")):
        raise PathPolicyError("navigation to cloud metadata addresses is blocked")
    if file_urls_allowed():
        return cleaned
    scheme, separator, _ = cleaned.partition(":")
    scheme = scheme.lower()
    about = re.split(r"[?#]", cleaned.lower(), maxsplit=1)[0]
    if is_local_caller() and _is_safe_local_page(cleaned):
        return cleaned
    if separator and scheme not in ALLOWED_URL_SCHEMES and about not in ALLOWED_ABOUT_URLS:
        raise PathPolicyError(
            "navigation to this {} URL is blocked. Use an http or https URL or a local web page "
            "such as file:///path/page.html, or set STEALTH_ALLOW_FILE_URLS=1 to open any "
            "local file and browser page.".format(scheme)
        )
    return cleaned
