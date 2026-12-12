"""CSRF protection: a per-session secret, shown to the browser only in a freshly masked form.

Why masked: the edge proxy gzips dynamic HTML itself, so a token that is the same string on
every page, next to attacker-influenced text, can be recovered from compressed lengths (BREACH).
The session keeps ONE secret; every render outputs ``base64url(pad || pad XOR secret)`` with a
new random pad, so the page never contains the secret and no two renders look alike.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import logging
import secrets

from flask import abort, request, session

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SESSION_KEY = "csrf_token"
SECRET_BYTES = 32

_log = logging.getLogger("platform_admin.csrf")


def _secret_bytes() -> bytes:
    """The session secret as bytes (created on first use). Never rendered."""
    if SESSION_KEY not in session:
        session[SESSION_KEY] = secrets.token_urlsafe(SECRET_BYTES)
    return str(session[SESSION_KEY]).encode("ascii", "ignore")


def mask(secret: bytes) -> str:
    pad = secrets.token_bytes(len(secret))
    masked = bytes(a ^ b for a, b in zip(pad, secret))
    return base64.urlsafe_b64encode(pad + masked).decode("ascii")


def unmask(value: str, length: int) -> bytes | None:
    """Return the secret bytes hidden in ``value``, or None if it is malformed."""
    try:
        raw = base64.b64decode(value.encode("ascii"), altchars=b"-_", validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError):
        return None
    if len(raw) != 2 * length:
        return None
    pad, masked = raw[:length], raw[length:]
    return bytes(a ^ b for a, b in zip(pad, masked))


def token() -> str:
    """A fresh masked token for this session; different on every call, valid every time."""
    return mask(_secret_bytes())


def rotate() -> None:
    session[SESSION_KEY] = secrets.token_urlsafe(SECRET_BYTES)


def protect() -> None:
    """Abort with 400 unless the request carries a valid token for the session's secret."""
    if request.path == "/webhooks/whatsapp":
        return
    if request.method in SAFE_METHODS:
        return
    expected = session.get(SESSION_KEY)
    supplied = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
    if not expected or not supplied:
        abort(400, description="Invalid CSRF token.")
    expected_bytes = str(expected).encode("ascii", "ignore")
    if len(supplied) == len(expected_bytes):
        # TODO(2026-12-26, remove after one release): accept the raw secret so forms that were
        # open across the deploy still submit. Delete this branch and its test
        # (test_raw_secret_is_accepted_during_transition) once that window has passed.
        if hmac.compare_digest(expected_bytes, supplied.encode("utf-8", "ignore")):
            _log.info("csrf: raw (unmasked) token accepted during the transition window")
            return
        abort(400, description="Invalid CSRF token.")
    unmasked = unmask(supplied, len(expected_bytes))
    if unmasked is None or not hmac.compare_digest(expected_bytes, unmasked):
        abort(400, description="Invalid CSRF token.")
