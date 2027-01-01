"""Decide whether the current caller is the owner of this machine."""

import os

from .http_auth import request_appears_proxied

STRICT_ENV = "STEALTH_STRICT"
_state = {"exposed": False}


def set_exposed(exposed: bool) -> None:
    """
    Record whether other machines or websites can reach the server.

    Args:
        exposed (bool): True when HTTP listens beyond loopback or accepts extra hosts or origins.
    """
    _state["exposed"] = bool(exposed)


def is_local_caller() -> bool:
    """
    Check whether the caller is a local client of a server only this machine can reach.

    Returns:
        bool: False in strict mode, on an exposed server, and for proxied requests.
    """
    if _state["exposed"] or os.getenv(STRICT_ENV, "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    return not request_appears_proxied()
