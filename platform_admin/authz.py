"""Server-side authorization for the dashboard."""

from __future__ import annotations

import time
from functools import wraps

from flask import abort, current_app, g, redirect, request, session, url_for

from saas import platform as platform_db
from saas import tenant_membership
from saas.tenant_context import shared_tenant_scope, tenant_transaction

from . import plan_gate
from .app import PlatformContext


def context() -> PlatformContext:
    return current_app.extensions["platform"]


#: Every session key the admin console owns. The admin console and the tenant
#: portal share one signed cookie, so admin sign-in, sign-out and a failed admin
#: check remove only these keys: a business user's portal session (``t_*``)
#: survives an admin visit, exactly as an admin session survives the portal.
ADMIN_SESSION_KEYS = ("user_id", "email", "exp", "playground_histories", "playground_carts")


def clear_admin_session() -> None:
    """Discard only the admin-namespace keys; the tenant namespace is untouched."""
    for key in ADMIN_SESSION_KEYS:
        session.pop(key, None)


def admin_required(view):
    """Allow only an active platform administrator, re-checked in the database each request."""

    @wraps(view)
    def wrapped(*args, **kwargs):
        user_id = session.get("user_id")
        if not user_id or session.get("exp", 0) < time.time():
            clear_admin_session()
            return redirect(url_for("auth.login"))
        try:
            allowed = platform_db.is_platform_admin(
                user_id, url=context().settings.platform_database_url
            )
        except Exception:  # noqa: BLE001 - fail closed when the database is unreachable
            abort(503)
        if not allowed:
            clear_admin_session()
            abort(403)
        g.admin_id = user_id
        return view(*args, **kwargs)

    return wrapped


# ---------------------------------------------------------------------------
# Tenant portal (namespaced ``t_*`` session keys)
# ---------------------------------------------------------------------------
#
# The admin console and the tenant portal share one signed cookie but use
# disjoint key namespaces: ``ADMIN_SESSION_KEYS`` for platform admins and
# ``t_*`` for tenant users. Neither side calls ``session.clear()``: a sign-in,
# sign-out or failed check touches only its own keys, so the other session survives.

#: Includes the short-lived password-setup keys (``t_pw_*``), so signing in or out of the
#: portal also ends any half-finished invitation or reset.
TENANT_SESSION_KEYS = (
    "t_user_id", "t_email", "t_exp", "t_tenant_id", "t_pw_user_id", "t_pw_email", "t_pw_exp",
)


def clear_tenant_session() -> None:
    """Discard only the tenant-namespace keys; the admin namespace is untouched."""
    for key in TENANT_SESSION_KEYS:
        session.pop(key, None)


def tenant_session_user_id() -> str | None:
    """The verified tenant user id, or None when the session is absent or expired."""
    user_id = session.get("t_user_id")
    if not isinstance(user_id, str) or not user_id:
        return None
    exp = session.get("t_exp", 0)
    if not isinstance(exp, (int, float)) or exp < time.time():
        return None
    return user_id


def _tenant_guard(view, *, owner_only: bool | None):
    """Per-request tenant authorization.

    ``owner_only=None``: any signed-in tenant session (no specific tenant).
    ``owner_only=False``: an active membership of the URL's tenant (any role).
    ``owner_only=True``: an active ``owner`` membership of the URL's tenant.

    The tenant id comes from the URL but is only ever trusted after a
    server-side membership re-check against the database; if that check fails
    the request is denied (fail closed).
    """

    @wraps(view)
    def wrapped(*args, **kwargs):
        user_id = tenant_session_user_id()
        if user_id is None:
            clear_tenant_session()
            return redirect(url_for("tenant_auth.login"))
        g.tenant_user_id = user_id
        g.tenant_email = session.get("t_email", "")
        if owner_only is not None:
            tenant_id = kwargs.get("tenant_id")
            if tenant_id is None:
                abort(404)
            tenant_id = str(tenant_id)
            try:
                membership = tenant_membership.membership_for(
                    user_id, tenant_id, url=context().settings.app_database_url
                )
            except Exception:  # noqa: BLE001 - fail closed when the database is unreachable
                abort(503)
            if membership is None:
                abort(403)
            if owner_only and membership["role"] != "owner":
                abort(403)
            g.tenant_id = tenant_id
            g.tenant_role = membership["role"]
            # One server-side plan gate for every tenant route, GET and POST (T1032). Runs only
            # after the membership check, so a non-member learns nothing about a tenant's plan.
            blocked = plan_gate.gate(request.endpoint, request.view_args)
            if blocked is not None:
                return blocked
        return view(*args, **kwargs)

    return wrapped


def tenant_session_required(view):
    """Allow only a signed-in tenant session (any membership; no tenant selected yet)."""
    return _tenant_guard(view, owner_only=None)


def member_required(view):
    """Allow only an active member of the URL's tenant (re-checked every request)."""
    return _tenant_guard(view, owner_only=False)


def member_required_shared(view):
    """``member_required`` for a read-only view that runs on ONE database connection (T1030).

    Same rules as ``member_required`` (signed-in session, active membership of the URL's tenant
    re-checked on every request, 403 for strangers, 503 when the database cannot answer), but the
    membership check (``app.my_tenant_membership`` under the verified user id) and every tenant
    read the view makes share a single read-only connection. The view runs INSIDE the scope, so
    it must not open another ``shared_tenant_scope`` and must not write.
    """

    @wraps(view)
    def wrapped(*args, **kwargs):
        user_id = tenant_session_user_id()
        if user_id is None:
            clear_tenant_session()
            return redirect(url_for("tenant_auth.login"))
        g.tenant_user_id = user_id
        g.tenant_email = session.get("t_email", "")
        tenant_id = kwargs.get("tenant_id")
        if tenant_id is None:
            abort(404)
        tenant_id = str(tenant_id)
        url = context().settings.app_database_url
        with shared_tenant_scope(tenant_id, url, user_id=user_id):
            try:
                with tenant_transaction(tenant_id, url) as cursor:
                    cursor.execute("select app.my_tenant_membership(%s)", (tenant_id,))
                    row = cursor.fetchone()
            except Exception:  # noqa: BLE001 - fail closed when the database is unreachable
                abort(503)
            role = row[0] if row else None
            if role not in ("owner", "staff"):
                abort(403)
            g.tenant_id = tenant_id
            g.tenant_role = role
            return view(*args, **kwargs)

    return wrapped


def owner_required(view):
    """Allow only an active owner of the URL's tenant (re-checked every request)."""
    return _tenant_guard(view, owner_only=True)
