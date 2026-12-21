"""Server-side tenant context.

The application must never accept a tenant id from a browser or any other client. The
backend derives the tenant itself:

    WhatsApp  -> metadata.phone_number_id -> tenant_channels -> tenant_id  (see routing)
    dashboard -> authenticated session    -> tenant_users membership       (RLS policies)

...and then scopes all work with the transaction-local setting that the RLS policies
read.
"""

from __future__ import annotations

import contextlib
import contextvars
import itertools
import json
from typing import Any, Iterator

from . import db_errors
from .config import TENANT_CONTEXT_SETTING
from .db import connect

# set_config(name, value, is_local) is the parameterised equivalent of SET LOCAL:
#   * `SET LOCAL app.tenant_id = '<uuid>'` cannot take a bound parameter, and
#   * the third argument `true` is what makes the setting transaction-local.
# A session-level setting would survive the end of the transaction and leak into the next
# request served by the same pooled connection -- potentially another tenant's. The
# transaction-local form is therefore the only form used anywhere in this codebase.
SET_TENANT_CONTEXT_SQL = "select set_config(%s, %s, true)"


class _SharedScope:
    """One tenant, one connection, one READ ONLY transaction, shared by the reads of one request.

    The connection is opened lazily by the first read, with exactly the checks a normal
    ``tenant_transaction`` makes: ``connect`` (role verification), the transaction-local
    ``app.tenant_id`` and the statement/lock limits. Each later ``tenant_transaction`` for the SAME
    tenant and URL runs inside its own SAVEPOINT on that connection, so a failing read rolls back
    only itself. A different tenant or URL never uses it (it opens its own connection as before).
    """

    def __init__(self, tenant_id: str, url: str | None, user_id: str | None = None) -> None:
        self.tenant_id = str(tenant_id)
        self.url = url
        self.user_id = user_id
        self.conn: Any = None
        self.cursor: Any = None
        self._ids = itertools.count(1)

    def matches(self, tenant_id: str, url: str | None) -> bool:
        return str(tenant_id) == self.tenant_id and url == self.url

    def _open(self) -> Any:
        if self.conn is not None:
            return self.cursor
        conn = connect(self.url)
        try:
            # READ ONLY is sent with the transaction's BEGIN (no statement of its own): nothing in
            # the scope may write. It is cleared again in close() so a parked connection stays clean.
            conn.read_only = True
            cursor = conn.cursor()
            # The tenant context and the statement/lock limits in ONE round trip, all
            # transaction-local (same settings as a normal tenant_transaction).
            if self.user_id:
                # T1030: the verified identity rides on the same statement so the membership check
                # can run on this connection too (see authz.member_required_shared).
                cursor.execute(
                    "select set_config(%s, %s, true), set_config('statement_timeout', %s, true), "
                    "set_config('lock_timeout', %s, true), set_config('request.jwt.claims', %s, true)",
                    (TENANT_CONTEXT_SETTING, self.tenant_id, *db_errors.session_limits_params(),
                     json.dumps({"sub": self.user_id})),
                )
            else:
                cursor.execute(
                    "select set_config(%s, %s, true), set_config('statement_timeout', %s, true), "
                    "set_config('lock_timeout', %s, true)",
                    (TENANT_CONTEXT_SETTING, self.tenant_id, *db_errors.session_limits_params()),
                )
        except Exception:
            conn.close()
            raise
        self.conn, self.cursor = conn, cursor
        return cursor

    @contextlib.contextmanager
    def savepoint(self) -> Iterator[Any]:
        cursor = self._open()
        name = f"samma_sp_{next(self._ids)}"
        cursor.execute(f"savepoint {name}")
        try:
            yield cursor
        except Exception as error:
            db_errors.note(error, "query")
            try:
                cursor.execute(f"rollback to savepoint {name}")
                cursor.execute(f"release savepoint {name}")
            except Exception as rollback_error:  # noqa: BLE001 - keep the original error
                db_errors.note(rollback_error, "query")
            raise
        # No RELEASE on success: it would cost a statement per panel for nothing (the savepoints
        # end with the transaction), and the failure path above still rolls back to its own name.

    def close(self, ok: bool) -> None:
        conn, self.conn, self.cursor = self.conn, None, None
        if conn is None:
            return
        try:
            if ok:
                conn.commit()
            else:
                conn.rollback()
        except Exception as error:  # noqa: BLE001
            db_errors.note(error, "query")
            if ok:
                raise
        finally:
            try:
                conn.read_only = None  # idle now; leave nothing behind for a reused connection
            except Exception:  # noqa: BLE001
                pass
            conn.close()


_SHARED: contextvars.ContextVar[_SharedScope | None] = contextvars.ContextVar(
    "tenant_shared_scope", default=None)


@contextlib.contextmanager
def shared_tenant_scope(
    tenant_id: str | None, url: str | None = None, user_id: str | None = None
) -> Iterator[None]:
    """Let the READ-ONLY ``tenant_transaction`` calls made inside this block share one connection.

    Use it for a request that reads several panels of ONE tenant (the chat workspace). It is not
    a cache and holds nothing across requests: the connection and transaction end with the block
    (``DB_POOL_MAX_IDLE`` still decides whether the closed connection is parked). Every call keeps
    its own SAVEPOINT, so an exception in one panel is rolled back to that panel's savepoint and
    does not abort the others. The transaction is READ ONLY, so a write attempted here fails
    instead of silently joining a long read transaction. Writes keep using ``tenant_transaction``
    outside any scope. The tenant authorisation (membership) check is NOT part of the scope: run
    it before entering, unless ``user_id`` (the server-verified identity, never request input) is
    given: the identity is then set on this same connection so the caller can run the membership
    check here and keep a whole request to ONE connection (the inbox poll, T1030).
    """
    if not tenant_id:
        raise ValueError("tenant_id is required; refusing to run without tenant context.")
    scope = _SharedScope(tenant_id, url, user_id)
    token = _SHARED.set(scope)
    ok = False
    try:
        yield
        ok = True
    finally:
        _SHARED.reset(token)
        scope.close(ok)


@contextlib.contextmanager
def outside_shared_scope() -> Iterator[None]:
    """Make ``tenant_transaction`` calls inside this block open their OWN connection and
    transaction even when a read-only ``shared_tenant_scope`` is active.

    For the rare write a read-only request must make (T1053: storing that a chat was opened).
    The scope's own connection stays read-only and is not touched; nothing is shared with it."""
    token = _SHARED.set(None)
    try:
        yield
    finally:
        _SHARED.reset(token)


@contextlib.contextmanager
def tenant_transaction(tenant_id: str | None, url: str | None = None) -> Iterator[Any]:
    """Yield a cursor scoped to exactly one tenant. Commits on success, rolls back on error.

    Passing an empty tenant id raises immediately rather than running without context.
    That is deliberate: a query with no tenant context returns zero rows, which looks
    like "no data" instead of the real problem ("this code path forgot the tenant"), and
    silently returning nothing in the middle of an order flow is worse than failing loudly.
    """
    if not tenant_id:
        raise ValueError("tenant_id is required; refusing to run without tenant context.")

    shared = _SHARED.get()
    if shared is not None and shared.matches(tenant_id, url):
        with shared.savepoint() as cursor:
            yield cursor
        return

    conn = connect(url)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                SET_TENANT_CONTEXT_SQL, (TENANT_CONTEXT_SETTING, str(tenant_id))
            )
            # Inside this transaction app.current_tenant_id() returns the value above, so
            # every RLS policy is filtered to this tenant for the rest of the block.
            # S1: bound every statement and row-lock wait (e.g. the conversation lock
            # taken by outbound_dispatch) for this transaction only.
            db_errors.apply_session_limits(cursor)
            yield cursor
        conn.commit()
    except Exception as error:
        db_errors.note(error, "query")
        try:
            conn.rollback()
        except Exception as rollback_error:  # noqa: BLE001 - keep the original error
            db_errors.note(rollback_error, "query")
        raise
    finally:
        conn.close()


def current_tenant_id(cursor: Any) -> str | None:
    """Return the tenant context the database currently sees.

    Diagnostics and tests only -- never a basis for a security decision, because a client
    must not be able to influence it.
    """
    cursor.execute("select app.current_tenant_id()")
    row = cursor.fetchone()
    return str(row[0]) if row and row[0] is not None else None