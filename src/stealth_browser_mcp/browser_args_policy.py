"""Allowlist and confinement for spawn_browser Chrome flags (SB-81 / review F3).

Caller-supplied browser_args are not passed through. A small documented
allowlist is accepted; known process-control and debug flags are always
rejected. user_data_dir must stay under the managed profiles root.
sandbox=false is denied unless the platform already forces the sandbox off.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterable, List, Optional

from .local_access import is_local_caller
from .paths import data_dir, is_network_path
from .platform_utils import sandbox_must_be_disabled

MANAGED_PROFILES_ROOT_ENV = "STEALTH_MANAGED_PROFILES_ROOT"

# Always rejected, even if later added to the allowlist.
ALWAYS_DENY_FLAGS = frozenset({
    "renderer-cmd-prefix",
    "utility-cmd-prefix",
    "gpu-launcher",
    "browser-subprocess-path",
    "load-extension",
    "load-extensions",
    "remote-debugging-address",
    "remote-debugging-port",
    "remote-debugging-pipe",
    "user-data-dir",
    "disable-web-security",
    "allow-file-access-from-files",
    "proxy-server",
    "proxy-pac-url",
    "proxy-auto-detect",
    "no-zygote",
    "no-sandbox",
    "disable-setuid-sandbox",
    "single-process",
    "no-or-process-sandbox",
})

# Flags a caller may set. True means a value is required; False means a bare flag.
ALLOWED_FLAGS = {
    "window-size": True,
    "window-position": True,
    "lang": True,
    "accept-lang": True,
    "user-agent": True,
    "force-device-scale-factor": True,
    "disable-features": True,
    "blink-settings": True,
    "mute-audio": False,
    "disable-gpu": False,
    "disable-dev-shm-usage": False,
    "no-first-run": False,
    "no-default-browser-check": False,
    "disable-default-apps": False,
    "disable-sync": False,
    "disable-component-update": False,
    "disable-hang-monitor": False,
    "disable-background-timer-throttling": False,
    "disable-backgrounding-occluded-windows": False,
    "disable-renderer-backgrounding": False,
    "hide-scrollbars": False,
    "disable-infobars": False,
    "disable-notifications": False,
    "disable-translate": False,
    "incognito": False,
    "start-maximized": False,
}

# Flags that run programs, replace the debugging connection, or write to a chosen file.
LOCAL_DENY_FLAGS = frozenset({
    "browser-subprocess-path", "remote-debugging-address", "remote-debugging-port", "remote-debugging-pipe",
    "remote-debugging-socket-name", "user-data-dir", "print-to-pdf", "screenshot", "log-file", "log-net-log",
    "ssl-key-log-file", "trace-startup-file", "register-pepper-plugins", "crash-dumps-dir", "diagnostics",
    "nacl-gdb", "nacl-gdb-script",
})
LOCAL_DENY_PATTERN = re.compile(r"(-launcher|-cmd-prefix|^type$)$")
LOCAL_FOLDER_FLAGS = frozenset({"load-extension", "disable-extensions-except", "disk-cache-dir"})
PROFILE_MARKERS = ("Local State", "Default", "First Run", "Last Version", "Crashpad", "lockfile", "SingletonLock")
_PATHISH = re.compile(r"[\\/]|\.exe$|\.bat$|\.cmd$|\.sh$|\.ps1$", re.IGNORECASE)


class BrowserArgsPolicyError(ValueError):
    """Raised when spawn_browser options violate the launch policy."""


def managed_profiles_root() -> Path:
    """Return the directory that user_data_dir must stay under."""
    configured = os.getenv(MANAGED_PROFILES_ROOT_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return (data_dir() / "profiles").resolve()


def _flag_name_and_value(arg: str) -> tuple[str, Optional[str]]:
    if not isinstance(arg, str) or not arg.startswith("--") or len(arg) < 3:
        raise BrowserArgsPolicyError(
            "rejected browser_arg {!r}: flags must start with --".format(arg)
        )
    body = arg[2:]
    if body.startswith("-"):
        raise BrowserArgsPolicyError(
            "rejected browser_arg {!r}: unknown flag".format(arg)
        )
    if "=" in body:
        name, value = body.split("=", 1)
        return name.lower(), value
    return body.lower(), None


def _validate_local_arg(arg: str) -> str:
    """
    Check one Chrome flag from a local caller.

    Args:
        arg (str): Flag with an optional value.

    Returns:
        str: The unchanged flag.
    """
    name, value = _flag_name_and_value(arg)
    if name in LOCAL_DENY_FLAGS or LOCAL_DENY_PATTERN.search(name):
        raise BrowserArgsPolicyError(
            "rejected browser_arg --{}: it can run programs, write files, or take over the browser "
            "connection. Use the spawn_browser options instead".format(name)
        )
    if name == "app":
        from .path_policy import reject_blocked_url

        reject_blocked_url(value or "")
    if name in LOCAL_FOLDER_FLAGS and any(is_network_path(folder.strip()) for folder in (value or "").split(",")):
        raise BrowserArgsPolicyError("rejected browser_arg --{}: network paths are not allowed".format(name))
    return arg


def validate_browser_args(args: Optional[Iterable[str]]) -> List[str]:
    """Return allowed args, or raise BrowserArgsPolicyError naming the bad flag."""
    if is_local_caller():
        return [_validate_local_arg(raw) for raw in args or []]
    validated: List[str] = []
    for raw in list(args or []):
        name, value = _flag_name_and_value(raw)
        if name in ALWAYS_DENY_FLAGS:
            raise BrowserArgsPolicyError(
                "rejected browser_arg --{}: this flag is never allowed".format(name)
            )
        if name not in ALLOWED_FLAGS:
            raise BrowserArgsPolicyError(
                "rejected browser_arg --{}: not in the spawn_browser allowlist".format(name)
            )
        needs_value = ALLOWED_FLAGS[name]
        if needs_value and (value is None or value == ""):
            raise BrowserArgsPolicyError(
                "rejected browser_arg --{}: a value is required".format(name)
            )
        if not needs_value and value not in (None, ""):
            raise BrowserArgsPolicyError(
                "rejected browser_arg --{}: this flag does not take a value".format(name)
            )
        if value and name not in {"user-agent", "blink-settings"} and _PATHISH.search(value):
            raise BrowserArgsPolicyError(
                "rejected browser_arg --{}: values may not contain a path".format(name)
            )
        validated.append(raw)
    return validated


def validate_user_data_dir(user_data_dir: Optional[str]) -> Optional[str]:
    """Require user_data_dir to resolve under the managed profiles root."""
    if user_data_dir is None or str(user_data_dir).strip() == "":
        return None
    root = managed_profiles_root()
    candidate = Path(str(user_data_dir)).expanduser()
    if is_local_caller():
        return _validate_local_profile(candidate, root)
    if not candidate.is_absolute():
        candidate = root / candidate
    if is_network_path(candidate) and not candidate.is_relative_to(root):
        raise BrowserArgsPolicyError(
            "rejected user_data_dir {!r}: must stay under the managed profiles root ({})".format(user_data_dir, root)
        )
    try:
        resolved = candidate.resolve()
        root_resolved = root.resolve()
    except OSError as exc:
        raise BrowserArgsPolicyError(
            "rejected user_data_dir {!r}: {}".format(user_data_dir, exc)
        ) from exc
    try:
        resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise BrowserArgsPolicyError(
            "rejected user_data_dir {!r}: must stay under the managed profiles "
            "root ({})".format(user_data_dir, root_resolved)
        ) from exc
    # If the path exists, reject a direct symlink that escaped before resolve.
    if candidate.exists() and candidate.is_symlink():
        link_target = candidate.resolve()
        try:
            link_target.relative_to(root_resolved)
        except ValueError as exc:
            raise BrowserArgsPolicyError(
                "rejected user_data_dir {!r}: symlink escapes the managed "
                "profiles root".format(user_data_dir)
            ) from exc
    return str(resolved)


def split_user_data_dir(args: Iterable[str], user_data_dir: Optional[str]) -> tuple[List[str], Optional[str]]:
    """
    Treat a --user-data-dir flag from a local caller as the user_data_dir option.

    Args:
        args (Iterable[str]): Requested Chrome flags.
        user_data_dir (Optional[str]): Requested profile folder, which takes priority.

    Returns:
        tuple[List[str], Optional[str]]: Remaining flags and the profile folder.
    """
    prefix = "--user-data-dir="
    folders = [arg[len(prefix):] for arg in args if isinstance(arg, str) and arg.startswith(prefix)]
    if not folders or not is_local_caller():
        return list(args), user_data_dir
    return [arg for arg in args if not str(arg).startswith(prefix)], user_data_dir or folders[-1].strip('"')


def _validate_local_profile(folder: Path, root: Path) -> str:
    """
    Check a browser profile folder from a local caller.

    Args:
        folder (Path): Requested folder, absolute or relative to the working directory.
        root (Path): Managed profiles folder, where every path is accepted.

    Returns:
        str: Resolved folder that is new, empty, or already a browser profile.
    """
    from .seed_tools import is_allowed_seed_source_dir

    if is_network_path(folder) and not folder.is_relative_to(root):
        raise BrowserArgsPolicyError("rejected user_data_dir {!r}: network paths are not allowed".format(str(folder)))
    try:
        resolved = folder.resolve()
        if resolved.is_relative_to(root):
            return str(resolved)
        if is_allowed_seed_source_dir(resolved):
            raise BrowserArgsPolicyError(
                "rejected user_data_dir {!r}: this is your everyday browser profile. Use another folder, "
                "or set {} to allow it".format(str(folder), MANAGED_PROFILES_ROOT_ENV)
            )
        unrelated = (
            resolved.exists()
            and any(resolved.iterdir())
            and not any((resolved / marker).exists() for marker in PROFILE_MARKERS)
        )
    except OSError as exc:
        raise BrowserArgsPolicyError("rejected user_data_dir {!r}: {}".format(str(folder), exc)) from exc
    if unrelated:
        raise BrowserArgsPolicyError(
            "rejected user_data_dir {!r}: the folder has other files in it. Use an empty or new "
            "folder".format(str(folder))
        )
    return str(resolved)


def validate_sandbox(sandbox: bool, http_mode: bool = True) -> bool:
    """Deny sandbox=false unless the platform already forces the sandbox off."""
    if sandbox is False and not is_local_caller() and not sandbox_must_be_disabled():
        # Same tool serves HTTP and stdio, so the HTTP rule applies to both.
        raise BrowserArgsPolicyError(
            "sandbox=false is not allowed unless the platform requires it"
            + (" (HTTP caller)" if http_mode else "")
        )
    return sandbox
