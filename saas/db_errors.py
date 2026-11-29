"""Database limits and "database unavailable" detection (Phase 1, S1).

Three limits bound every wait on PostgreSQL so a stalled database can never hold a web
worker past its own timeout (gunicorn kills a worker after 120 s; psycopg's own default
connect timeout is 130 s):

* ``SAAS_DB_CONNECT_TIMEOUT``   seconds to establish a connection   (default 5, 2..30)
* ``SAAS_DB_STATEMENT_TIMEOUT`` seconds for any one statement        (default 15, 1..60)
* ``SAAS_STATE_LOCK_TIMEOUT``   seconds to wait for a row lock       (default 5, 1..30)

The statement and lock limits are applied transaction-locally (``set_config(..., true)``),
the same way the tenant context is, so they can never leak to another request through a
pooled server connection.

``is_db_unavailable`` classifies an exception as "the database could not serve this
request" (connection failure or timeout, statement or lock timeout, lost connection).
Ordinary errors (constraint violations, programming errors) are *not* unavailability.

A request-scoped flag records that some database access in the current request failed
that way, even when the caller swallowed the exception. The WhatsApp webhook reads it
before any automated reply so that a swallowed failure can never be followed by an
unconstrained AI answer.
"""

from __future__ import annotations

import contextvars
import os
from typing import Any

CONNECT_TIMEOUT_ENV = "SAAS_DB_CONNECT_TIMEOUT"
STATEMENT_TIMEOUT_ENV = "SAAS_DB_STATEMENT_TIMEOUT"
LOCK_TIMEOUT_ENV = "SAAS_STATE_LOCK_TIMEOUT"

DEFAULT_CONNECT_TIMEOUT = 5
DEFAULT_STATEMENT_TIMEOUT = 15
DEFAULT_LOCK_TIMEOUT = 5

# Statement + lock limits for one transaction, in one round trip. Values are
# milliseconds as text, bound as parameters (never interpolated).
SESSION_LIMITS_SQL = (
    "select set_config('statement_timeout', %s, true), "
    "set_config('lock_timeout', %s, true)"
)

_unavailable: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "saas_db_unavailable", default=None
)
_lock_timeout_seen: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "saas_db_lock_timeout_seen", default=False
)


def _bounded_int(name: str, default: int, low: int, high: int) -> int:
    raw = os.environ.get(name, "")
    try:
        value = int(str(raw).strip()) if str(raw).strip() else default
    except ValueError:
        value = default
    return max(low, min(high, value))


def connect_timeout_seconds() -> int:
    return _bounded_int(CONNECT_TIMEOUT_ENV, DEFAULT_CONNECT_TIMEOUT, 2, 30)


def statement_timeout_ms() -> int:
    return _bounded_int(STATEMENT_TIMEOUT_ENV, DEFAULT_STATEMENT_TIMEOUT, 1, 60) * 1000


def lock_timeout_ms() -> int:
    return _bounded_int(LOCK_TIMEOUT_ENV, DEFAULT_LOCK_TIMEOUT, 1, 30) * 1000


def session_limits_params() -> tuple[str, str]:
    return (str(statement_timeout_ms()), str(lock_timeout_ms()))


def apply_session_limits(cursor: Any) -> None:
    """Bound the current transaction's statements and lock waits."""
    cursor.execute(SESSION_LIMITS_SQL, session_limits_params())


def _unavailable_types() -> tuple[type[BaseException], ...]:
    try:
        import psycopg  # noqa: PLC0415 - optional driver, see saas/db.py
    except ModuleNotFoundError:  # pragma: no cover - driver absent
        return ()
    # OperationalError covers connection failures and ConnectionTimeout (class 08),
    # QueryCanceled from statement_timeout (57014), LockNotAvailable from lock_timeout
    # (55P03), admin shutdown and resource exhaustion. InterfaceError is raised when a
    # connection was lost or closed underneath us.
    return (psycopg.OperationalError, psycopg.InterfaceError)


def _chain(error: BaseException | None):
    seen: set[int] = set()
    current = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def is_db_unavailable(error: BaseException | None) -> bool:
    """True when ``error`` (or anything in its cause chain) means the DB is unavailable."""
    types = _unavailable_types()
    return bool(types) and any(isinstance(item, types) for item in _chain(error))


def is_lock_timeout(error: BaseException | None) -> bool:
    """True when the cause chain contains a ``lock_timeout`` (SQLSTATE 55P03)."""
    try:
        from psycopg import errors as pg_errors  # noqa: PLC0415
    except ModuleNotFoundError:  # pragma: no cover
        return False
    return any(isinstance(item, pg_errors.LockNotAvailable) for item in _chain(error))


def note(error: BaseException | None, stage: str = "query") -> bool:
    """Record ``error`` in the request flag when it is unavailability. Returns the test."""
    if is_db_unavailable(error):
        if _unavailable.get() is None:
            _unavailable.set(stage)
        if is_lock_timeout(error):
            _lock_timeout_seen.set(True)
        return True
    return False


def lock_timeout_seen() -> bool:
    """True if a row-lock wait timed out in this request (state may be changing)."""
    return _lock_timeout_seen.get()


def unavailable_stage() -> str | None:
    """The first stage that saw the database unavailable in this request, if any."""
    return _unavailable.get()


def reset() -> None:
    """Start a new request with a clean flag (called at the top of the webhook)."""
    _unavailable.set(None)
    _lock_timeout_seen.set(False)
