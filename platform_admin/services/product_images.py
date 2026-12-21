"""Product photo links: one validation rule shared by the catalogue editor, the menu, the AI
and the templates.

A product's picture is a link stored in ``attributes.image_url`` (the same key the Excel
import writes). Only ``https`` links are ever sent to WhatsApp: no credentials in the link,
a host, at most 2000 characters. Nothing here fetches the link.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from .validation import ServiceError

MAX_IMAGE_URL = 2000


def check_image_url(value: Any) -> str | None:
    """The link when it is a sendable https URL, otherwise ``None`` (never raises)."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > MAX_IMAGE_URL or any(ch.isspace() or ord(ch) < 32 for ch in text):
        return None
    try:
        parsed = urlparse(text)
        host = parsed.hostname
        port = parsed.port  # raises ValueError for a non-numeric or out-of-range port
    except ValueError:
        return None
    if port is not None and not 1 <= port <= 65535:
        return None
    if parsed.scheme != "https" or not host:
        return None
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return None
    return text


def validate_image_url(value: Any, label: str = "Image") -> str | None:
    """Form validation: blank = no image; otherwise the https link or a readable error."""
    text = str(value or "").strip()
    if not text:
        return None
    if len(text) > MAX_IMAGE_URL:
        raise ServiceError(f"{label} link may be at most {MAX_IMAGE_URL} characters.")
    ok = check_image_url(text)
    if ok is None:
        raise ServiceError(f"{label} must be an https link (no sign-in details in the link).")
    return ok


def product_image_url(product: dict[str, Any] | None) -> str | None:
    """The product's sendable photo link, or ``None``."""
    attributes = (product or {}).get("attributes")
    if not isinstance(attributes, dict):
        return None
    return check_image_url(attributes.get("image_url"))


def url_host(value: Any) -> str:
    """Only the host of a link: the one part of an image URL that may appear in a log."""
    try:
        return (urlparse(str(value or "")).hostname or "unknown")[:100]
    except ValueError:
        return "unknown"


# --------------------------------------------------------------------------- fetching
MAX_IMAGE_BYTES = 5 * 1024 * 1024
FETCH_TIMEOUT_SECONDS = 10
_MAGIC = ((b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG\r\n\x1a\n", "image/png"))


def _resolve_public(host: str) -> str | None:
    """One validated public address for the host, or ``None`` (SSRF guard).

    The caller connects to exactly this address, so a second DNS answer (DNS rebinding) can
    never redirect the fetch to an internal address.
    """
    import ipaddress  # noqa: PLC0415
    import socket  # noqa: PLC0415

    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        return None
    if not infos:
        return None
    chosen = None
    for info in infos:
        text = info[4][0].split("%")[0]
        try:
            address = ipaddress.ip_address(text)
        except ValueError:
            return None
        if not address.is_global:
            return None
        chosen = chosen or text
    return chosen


def _public_host(host: str) -> bool:
    """False when the host resolves to anything but a public address."""
    return _resolve_public(host) is not None


def _fetch(url: str) -> tuple[bytes, str]:
    import http.client  # noqa: PLC0415
    import socket  # noqa: PLC0415
    import ssl  # noqa: PLC0415

    checked = check_image_url(url)
    if checked is None:
        raise ServiceError("The image link must be an https link.", 400)
    parsed = urlparse(checked)
    host = parsed.hostname or ""
    address = _resolve_public(host)
    if address is None:
        raise ServiceError("The image link does not point to a public web address.", 400)
    port = parsed.port or 443

    class _Pinned(http.client.HTTPSConnection):
        """TLS to the validated address, with the original host name for SNI and certificate."""

        def connect(self):  # noqa: ANN202
            sock = socket.create_connection((address, port), self.timeout)
            peer = sock.getpeername()[0].split("%")[0]
            if peer != address:  # defence in depth: the connected peer is the validated one
                sock.close()
                raise OSError("unexpected peer")
            self.sock = self._context.wrap_socket(sock, server_hostname=host)

    path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    conn = _Pinned(host, port, timeout=FETCH_TIMEOUT_SECONDS, context=ssl.create_default_context())
    try:
        conn.request("GET", path, headers={"Accept": "image/jpeg,image/png", "Host": parsed.netloc})
        response = conn.getresponse()
        if response.status != 200:  # redirects (3xx) are never followed
            raise ServiceError("The image could not be downloaded.", 502)
        data = response.read(MAX_IMAGE_BYTES + 1)
    except ServiceError:
        raise
    except (http.client.HTTPException, TimeoutError, OSError):
        raise ServiceError("The image could not be downloaded.", 502) from None
    finally:
        conn.close()
    if len(data) > MAX_IMAGE_BYTES:
        raise ServiceError("The image is larger than 5 MB.", 400)
    for magic, mime in _MAGIC:
        if data.startswith(magic):
            return data, mime
    raise ServiceError("The image must be a JPEG or PNG file.", 400)


#: Replaced by tests. Returns ``(bytes, mime)`` for an https image link or raises ServiceError.
fetcher = _fetch


def fetch_image(url: str) -> tuple[bytes, str]:
    return fetcher(url)
