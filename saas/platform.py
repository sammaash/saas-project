"""Platform-level data access: the app.platform_* functions, via saas_platform_admin.

Every call carries the verified administrator identity as ``request.jwt.claims`` for the
current transaction only. The database re-checks it (``app.require_platform_admin()``), so
authorization does not rest on the web layer alone. This role has no table privileges.
"""

from __future__ import annotations

import contextlib
import json
from typing import Any, Iterator

from .db import connect_platform


@contextlib.contextmanager
def platform_transaction(admin_user_id: str, url: str | None = None) -> Iterator[Any]:
    """Yield a cursor bound to one verified administrator identity; commit or roll back."""
    if not admin_user_id:
        raise ValueError("admin_user_id is required for platform operations.")
    conn = connect_platform(url)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "select set_config('request.jwt.claims', %s, true)",
                (json.dumps({"sub": str(admin_user_id)}),),
            )
            yield cursor
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _rows(cursor: Any) -> list[dict[str, Any]]:
    columns = [column.name for column in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def is_platform_admin(user_id: str, url: str | None = None) -> bool:
    """True only for an active platform administrator. Any failure is treated as False."""
    if not user_id:
        return False
    with platform_transaction(user_id, url) as cursor:
        cursor.execute("select app.is_platform_admin()")
        return bool(cursor.fetchone()[0])


def provision_tenant(
    admin_user_id: str,
    name: str,
    slug: str,
    timezone: str = "Africa/Nairobi",
    currency: str = "KES",
    owner_user_id: str | None = None,
    initial_plan_id: str | None = None,
    url: str | None = None,
) -> str:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute(
            "select app.platform_provision_tenant(%s, %s, %s, %s, %s, %s)",
            (name, slug, timezone, currency, owner_user_id, initial_plan_id),
        )
        return str(cursor.fetchone()[0])


def set_tenant_status(
    admin_user_id: str,
    tenant_id: str,
    status: str,
    waive_owner: bool = False,
    url: str | None = None,
) -> str:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute(
            "select app.platform_set_tenant_status(%s, %s, %s)",
            (tenant_id, status, waive_owner),
        )
        return cursor.fetchone()[0]


def tenant_readiness(admin_user_id: str, tenant_id: str, url: str | None = None) -> dict[str, Any]:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute("select app.platform_tenant_readiness(%s)", (tenant_id,))
        return cursor.fetchone()[0]


def list_tenants(
    admin_user_id: str, status: str | None = None, url: str | None = None
) -> list[dict[str, Any]]:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute("select * from app.platform_list_tenants(null, %s)", (status,))
        return _rows(cursor)


def list_tenants_page(
    admin_user_id: str, status: str | None, token: str | None, size: int, url: str | None = None
) -> Any:
    """One keyset page of tenants, newest first (same order as ``list_tenants``).

    The database function still builds its result inside PostgreSQL (no migration here), but
    only one page of rows ever reaches Python.
    """
    from . import paging

    keys = [paging.Key("created_at", "timestamptz", "desc"), paging.Key("name", "text", "asc"),
            paging.Key("id", "uuid", "asc")]
    pq = paging.PageQuery(keys, token, size)
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute(
            f"select * {pq.select} from app.platform_list_tenants(null, %s) where true "
            f"{pq.where} {pq.order} limit %s",
            (status, *pq.params, pq.fetch),
        )
        return pq.finish(_rows(cursor))


def get_tenant(admin_user_id: str, tenant_id: str, url: str | None = None) -> dict[str, Any] | None:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute("select * from app.platform_list_tenants(%s, null)", (tenant_id,))
        rows = _rows(cursor)
        return rows[0] if rows else None


def list_plans(admin_user_id: str, url: str | None = None) -> list[dict[str, Any]]:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute("select * from app.platform_list_plans()")
        return _rows(cursor)


def create_channel(
    admin_user_id: str,
    tenant_id: str,
    phone_number_id: str,
    waba_id: str | None = None,
    display_phone_number: str | None = None,
    url: str | None = None,
) -> str:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute(
            "select app.platform_create_channel(%s, %s, %s, %s)",
            (tenant_id, phone_number_id, waba_id, display_phone_number),
        )
        return str(cursor.fetchone()[0])


def update_channel(
    admin_user_id: str,
    channel_id: str,
    phone_number_id: str,
    waba_id: str | None = None,
    display_phone_number: str | None = None,
    url: str | None = None,
) -> None:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute(
            "select app.platform_update_channel(%s, %s, %s, %s)",
            (channel_id, phone_number_id, waba_id, display_phone_number),
        )


def set_channel_status(
    admin_user_id: str, channel_id: str, status: str, url: str | None = None
) -> str:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute("select app.platform_set_channel_status(%s, %s)", (channel_id, status))
        return cursor.fetchone()[0]


def record_audit(
    admin_user_id: str,
    tenant_id: str,
    action: str,
    entity_type: str | None = None,
    entity_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    url: str | None = None,
) -> None:
    """Write a platform-attributed audit event; the database takes the actor from the claims."""
    from psycopg.types.json import Jsonb  # noqa: PLC0415  (lazy optional dependency)

    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute(
            "select app.platform_record_audit(%s, %s, %s, %s, %s)",
            (tenant_id, action, entity_type, entity_id, Jsonb(metadata or {})),
        )


def set_bot_quality_rule(admin_user_id: str, tenant_id: str, rule_key: str, enabled: bool,
                         url: str | None = None) -> bool | None:
    """Enable/disable one OPTIONAL critical rule (policy v1, decision D). The database checks the
    administrator, refuses mandatory or unknown rules and audits the change. Returns the previous state."""
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute("select app.platform_set_bot_quality_rule(%s, %s, %s)", (tenant_id, rule_key, bool(enabled)))
        return cursor.fetchone()[0]


def set_bot_quality_owner_cap(admin_user_id: str, cap: int, url: str | None = None) -> int:
    """Change the tenant-owner daily evaluation cap (policy v1, plan section 7). The database
    checks the administrator and the range (0-50) and audits a change. Returns the previous cap."""
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute("select app.platform_set_bot_quality_owner_cap(%s)", (int(cap),))
        return cursor.fetchone()[0]


def bot_quality_owner_cap(admin_user_id: str, url: str | None = None) -> int:
    """The current owner daily cap (read through the platform connection's admin check)."""
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute("select app.platform_bot_quality_owner_cap()")
        return cursor.fetchone()[0]


def bot_quality_leaderboard(admin_user_id: str, policy_version: str, date_from: Any = None, date_to: Any = None,
                            tenant_id: str | None = None, url: str | None = None) -> list[dict[str, Any]]:
    """Leaderboard rows (policy v1, decision E): one summary row per tenant, unordered.
    The database checks the administrator and returns no transcripts or evidence."""
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute("select * from app.platform_bot_quality_leaderboard(%s, %s, %s, %s)",
                       (policy_version, date_from, date_to, tenant_id))
        return _rows(cursor)


def overview(admin_user_id: str, url: str | None = None) -> dict[str, Any]:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute("select app.platform_overview()")
        return cursor.fetchone()[0]


def recent_audit(
    admin_user_id: str,
    tenant_id: str | None = None,
    limit: int = 50,
    url: str | None = None,
) -> list[dict[str, Any]]:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute("select * from app.platform_recent_audit(%s, %s)", (tenant_id, limit))
        return _rows(cursor)


# ---------------------------------------------------------------------------
# Onboarding and member management (migration 0042)
# ---------------------------------------------------------------------------
def onboard_tenant(
    admin_user_id: str,
    *,
    name: str,
    slug: str,
    timezone: str,
    currency: str,
    owner_user_id: str,
    owner_email: str,
    owner_full_name: str | None,
    owner_invited: bool,
    initial_plan_id: str | None = None,
    contact_email: str | None = None,
    contact_phone: str | None = None,
    url: str | None = None,
) -> str:
    """Provision a tenant with its owner in ONE transaction; return the tenant id.

    Reuses ``app.platform_provision_tenant`` (tenant, settings, owner membership, optional
    trial subscription and its audit row) and adds the contact details, the owner's
    directory entry and a ``tenant.onboarded`` audit event. Any failure rolls all of it
    back, so a failed onboarding never leaves a tenant without its owner.
    """
    from psycopg.types.json import Jsonb  # noqa: PLC0415  (lazy optional dependency)

    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute(
            "select app.platform_provision_tenant(%s, %s, %s, %s, %s, %s)",
            (name, slug, timezone, currency, owner_user_id, initial_plan_id),
        )
        tenant_id = str(cursor.fetchone()[0])
        if contact_email or contact_phone:
            cursor.execute(
                "select app.platform_set_tenant_contact(%s, %s, %s)",
                (tenant_id, contact_email, contact_phone),
            )
        cursor.execute(
            "select app.platform_upsert_user_directory(%s, %s, %s, %s)",
            (owner_user_id, owner_email, owner_full_name, owner_invited),
        )
        cursor.execute(
            "select app.platform_record_audit(%s, %s, %s, %s, %s)",
            (tenant_id, "tenant.onboarded", "tenant", tenant_id,
             Jsonb({"owner_user_id": owner_user_id, "owner_invited": owner_invited})),
        )
        return tenant_id


def upsert_user_directory(
    admin_user_id: str,
    user_id: str,
    email: str,
    full_name: str | None = None,
    invited: bool = False,
    url: str | None = None,
) -> None:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute(
            "select app.platform_upsert_user_directory(%s, %s, %s, %s)",
            (user_id, email, full_name, invited),
        )


def list_members(
    admin_user_id: str,
    tenant_id: str | None = None,
    role: str | None = None,
    status: str | None = None,
    search: str | None = None,
    url: str | None = None,
) -> list[dict[str, Any]]:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute(
            "select * from app.platform_list_members(%s, %s, %s, %s)",
            (tenant_id, role, status, search),
        )
        return _rows(cursor)


def add_member(
    admin_user_id: str,
    tenant_id: str,
    user_id: str,
    role: str,
    status: str,
    *,
    email: str | None = None,
    full_name: str | None = None,
    invited: bool = False,
    url: str | None = None,
) -> str:
    """Add a membership (and the user's directory entry, when known) in one transaction."""
    with platform_transaction(admin_user_id, url) as cursor:
        if email:
            cursor.execute(
                "select app.platform_upsert_user_directory(%s, %s, %s, %s)",
                (user_id, email, full_name, invited),
            )
        cursor.execute(
            "select app.platform_add_member(%s, %s, %s, %s)", (tenant_id, user_id, role, status)
        )
        return str(cursor.fetchone()[0])


def update_member(
    admin_user_id: str,
    tenant_id: str,
    membership_id: str,
    role: str | None = None,
    status: str | None = None,
    url: str | None = None,
) -> None:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute(
            "select app.platform_update_member(%s, %s, %s, %s)",
            (tenant_id, membership_id, role, status),
        )


def remove_member(
    admin_user_id: str, tenant_id: str, membership_id: str, url: str | None = None
) -> None:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute("select app.platform_remove_member(%s, %s)", (tenant_id, membership_id))


def list_unattached_accounts(
    admin_user_id: str, search: str | None = None, url: str | None = None
) -> list[dict[str, Any]]:
    """Directory accounts with no membership (for example a failed onboarding)."""
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute("select * from app.platform_list_unattached_accounts(%s)", (search,))
        return _rows(cursor)


# ---------------------------------------------------------------------------
# Operational alerts (migration 0052, S6-11)
# ---------------------------------------------------------------------------
#: The database function's own maximum (migration 0052).
ALERT_FUNCTION_CAP = 1000


def list_operational_alerts(
    admin_user_id: str, state: str | None = None, limit: int = 200, url: str | None = None
) -> list[dict[str, Any]]:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute("select * from app.platform_list_operational_alerts(%s, %s)", (state, limit))
        return _rows(cursor)


def list_operational_alerts_page(
    admin_user_id: str, state: str | None, token: str | None, size: int, url: str | None = None
) -> Any:
    """One keyset page of alerts in the order ``list_operational_alerts`` returns them.

    The only authorised read path is the database function (the platform role has no table
    privilege on ``operational_alerts``), and the function caps its own result at
    ``ALERT_FUNCTION_CAP`` rows; the page is cut from that. ``page.capped`` is true when the
    function hit its cap, so the page can say that older alerts exist beyond it. Lifting the cap
    needs a migration (not part of this task).
    """
    from . import paging

    keys = [
        paging.Key("(state = 'resolved')", "boolean", "asc"),
        paging.Key("coalesce(array_position(array['critical', 'warning', 'info'], severity), 99)",
                   "int", "asc"),
        paging.Key("last_seen_at", "timestamptz", "desc"),
        paging.Key("id", "uuid", "asc"),
    ]
    pq = paging.PageQuery(keys, token, size)
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute(
            f"select * {pq.select} from (select f.*, count(*) over () as _fn_total "
            f"from app.platform_list_operational_alerts(%s, %s) f) a "
            f"where true {pq.where} {pq.order} limit %s",
            (state, ALERT_FUNCTION_CAP, *pq.params, pq.fetch),
        )
        rows = _rows(cursor)
    capped = any(int(row.get("_fn_total") or 0) >= ALERT_FUNCTION_CAP for row in rows)
    for row in rows:
        row.pop("_fn_total", None)
    page = pq.finish(rows)
    page.capped = capped
    return page


def acknowledge_operational_alert(admin_user_id: str, alert_id: str, url: str | None = None) -> None:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute("select app.platform_acknowledge_operational_alert(%s)", (alert_id,))


def resolve_operational_alert(admin_user_id: str, alert_id: str, url: str | None = None) -> None:
    with platform_transaction(admin_user_id, url) as cursor:
        cursor.execute("select app.platform_resolve_operational_alert(%s)", (alert_id,))
