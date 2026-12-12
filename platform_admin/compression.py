"""Transparent gzip for text responses (HTML, CSS, JS, JSON, SVG).

Measured in the T1025 audit: HTML compresses 4-6x and ``app.css`` 58 KB -> 13 KB. Compression
is applied only when the client accepts gzip, the body is a fully buffered text type of a
useful size and nothing has encoded it already. It never touches status, cookies or the
``Cache-Control`` policy (authenticated HTML stays ``no-store``). Disable with
``HTTP_COMPRESSION=0`` if the platform edge already compresses.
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
    if (
        response.status_code != 200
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
