"""gzip for static assets only (CSS, JS, SVG and other text files under ``/static``).

Dynamic responses - every HTML page and every JSON/API answer - are deliberately NEVER
compressed here (T1026 r4). Pages carry the per-session CSRF token and other user-specific data
next to text an attacker can influence (search boxes, names, message previews); compressing the
two together lets the compressed length leak the secret (the BREACH class of attacks). Static
files are the same bytes for everyone and contain no secret, so they are safe to compress, and
they are where the measured win is (``app.css`` 58 KB -> 13 KB). List pages are kept small by
pagination instead.

A response is compressed only when it is the app's (or a blueprint's) static-file endpoint, sets
no cookie, the client accepts gzip, and nothing has encoded it already. Status, caching headers
and cookies are never touched. Disable with ``HTTP_COMPRESSION=0`` if the platform edge already
compresses.
"""

from __future__ import annotations

import gzip
import re

from flask import Flask, Response, request

MIN_BYTES = 500
LEVEL = 5
MAX_STATIC_BYTES = 2 * 1024 * 1024
_TYPES = ("text/", "application/json", "application/javascript", "image/svg+xml",
          "application/manifest+json", "application/xml")
_GZIP = re.compile(r"(^|[\s,])(x-)?gzip\s*(;\s*q=(?P<q>[0-9.]+))?\s*(,|$)", re.I)


def accepts_gzip(header: str) -> bool:
    for part in header.split(","):
        match = _GZIP.search(part.strip())
        if match:
            try:
                return float(match.group("q") or 1) > 0
            except ValueError:
                return False
    return False


def _compress(response: Response) -> Response:
    endpoint = request.endpoint or ""
    if not (endpoint == "static" or endpoint.endswith(".static")):
        return response  # dynamic content is never compressed (BREACH); see the module docstring
    if (
        response.status_code != 200
        or "Set-Cookie" in response.headers
        or response.headers.get("Content-Range")
        or "Content-Encoding" in response.headers
        or request.method == "HEAD"
        or (response.is_streamed and not response.direct_passthrough)  # never drain generators
        or not (response.mimetype or "").startswith(_TYPES)
        or not accepts_gzip(request.headers.get("Accept-Encoding", ""))
    ):
        return response
    response.vary.add("Accept-Encoding")
    if response.direct_passthrough:  # static files: small text assets, safe to buffer
        if int(response.headers.get("Content-Length") or 0) > MAX_STATIC_BYTES:
            return response
        response.direct_passthrough = False
    data = response.get_data()
    if len(data) < MIN_BYTES:
        return response
    response.set_data(gzip.compress(data, compresslevel=LEVEL, mtime=0))
    response.headers["Content-Encoding"] = "gzip"
    if "ETag" in response.headers:  # a weak tag stays valid for the representation
        tag = response.headers["ETag"]
        response.headers["ETag"] = tag if tag.startswith("W/") else "W/" + tag
    return response


def init_app(app: Flask, *, enabled: bool = True) -> None:
    if enabled:
        app.after_request(_compress)
