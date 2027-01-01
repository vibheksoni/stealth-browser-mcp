"""Server-side fetching of page assets without reaching private networks."""

import ipaddress
import socket
from dataclasses import dataclass
from typing import Optional, Tuple
from urllib.parse import urljoin, urlsplit

import requests

MAX_REDIRECTS = 5
MAX_BYTES = 10 * 1024 * 1024
DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass(frozen=True)
class FetchedAsset:
    """Response of an asset fetched by the server."""

    status: int
    content_type: Optional[str]
    content: bytes
    text: str


def _endpoint(url: str) -> Tuple[str, str, int]:
    """
    Return the scheme, host, and port of an HTTP URL.

    Args:
        url (str): Absolute URL.

    Returns:
        Tuple[str, str, int]: Scheme, lowercase host, and port.
    """
    parts = urlsplit(url)
    if parts.scheme not in DEFAULT_PORTS or not parts.hostname:
        raise ValueError("Only absolute http and https URLs can be fetched")
    return parts.scheme, parts.hostname.lower(), parts.port or DEFAULT_PORTS[parts.scheme]


def _is_public(address: str) -> bool:
    """
    Check whether an IP address is on the public internet.

    Args:
        address (str): IP address text.

    Returns:
        bool: True for a global unicast address.
    """
    parsed = ipaddress.ip_address(address.split("%", 1)[0])
    parsed = getattr(parsed, "ipv4_mapped", None) or parsed
    return parsed.is_global and not parsed.is_multicast


def _is_page_origin(url: str, page_url: str) -> bool:
    """
    Check whether a URL has the same origin as the page that references it.

    Args:
        url (str): Asset URL.
        page_url (str): URL of the page.

    Returns:
        bool: True when scheme, host, and port match.
    """
    try:
        return _endpoint(url) == _endpoint(page_url)
    except ValueError:
        return False


def _require_public_host(url: str) -> None:
    """
    Reject a URL whose host resolves to a private or local address.

    Args:
        url (str): Absolute URL.
    """
    _, host, port = _endpoint(url)
    addresses = {info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
    if not addresses or not all(_is_public(address) for address in addresses):
        raise ValueError(f"Refusing to fetch from a private or local address: {host}")


def _require_public_peer(response: requests.Response) -> None:
    """
    Reject a response whose connection reached a private or local address.

    This covers a host name that changes its address after the first check.

    Args:
        response (requests.Response): Streamed response with an open connection.
    """
    connection = getattr(response.raw, "connection", None) or getattr(response.raw, "_connection", None)
    peer = getattr(connection, "sock", None)
    if peer is None or not _is_public(peer.getpeername()[0]):
        raise ValueError("Refusing to read a response from a private or local address")


def fetch_asset(url: str, page_url: str = "", timeout: float = 10) -> FetchedAsset:
    """
    Fetch an asset a page references.

    Assets on the page's own origin are allowed, so local development pages
    work. Every other URL, including each redirect, must be on a public address.

    Args:
        url (str): Absolute http or https URL.
        page_url (str): URL of the page that references the asset.
        timeout (float): Timeout in seconds for each request.

    Returns:
        FetchedAsset: Status, content type, and body.
    """
    with requests.Session() as session:
        session.trust_env = False
        for _ in range(MAX_REDIRECTS + 1):
            same_origin = _is_page_origin(url, page_url)
            if not same_origin:
                _require_public_host(url)
            with session.get(url, timeout=timeout, allow_redirects=False, stream=True) as response:
                if not same_origin:
                    _require_public_peer(response)
                if response.is_redirect:
                    url = urljoin(url, response.headers["location"])
                    continue
                content = bytearray()
                for chunk in response.iter_content(65536):
                    content.extend(chunk)
                    if len(content) > MAX_BYTES:
                        raise ValueError(f"Asset is larger than {MAX_BYTES} bytes")
                body = bytes(content)
                return FetchedAsset(
                    status=response.status_code,
                    content_type=response.headers.get("content-type"),
                    content=body,
                    text=body.decode(response.encoding or "utf-8", errors="replace"),
                )
    raise ValueError("Too many redirects")
