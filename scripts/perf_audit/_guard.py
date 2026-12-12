"""PERFORMANCE AUDIT (T1025): shared loopback-only guard for the audit tooling.

Explicit runtime check (never `assert`, which `python -O` strips). Raises SystemExit on any
database URL whose host is not a loopback address, or that has no host at all.
"""
from urllib.parse import urlsplit

LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def require_loopback(url, label="database URL"):
    try:
        host = urlsplit(url).hostname
    except ValueError:
        host = None
    if host not in LOOPBACK_HOSTS:
        raise SystemExit(f"refusing to run: {label} must point at a loopback host (127.0.0.1/localhost/::1)")
    return url
