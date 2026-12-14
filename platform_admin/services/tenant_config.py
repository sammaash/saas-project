"""Members and subscription for one tenant."""

from __future__ import annotations

from typing import Any

from saas import plans, usage
from saas.tenant_admin import tenant_admin

from ..config import Settings
from . import audit, validation as v

SUBSCRIPTION_STATUSES = ("trial", "active", "past_due", "suspended", "cancelled", "expired")


def get_subscription(settings: Settings, tenant_id: str) -> dict[str, Any]:
    with tenant_admin(tenant_id, settings.app_database_url) as ta:
        data = {"subscription": ta.get_live_subscription(), "plans": ta.list_plans()}
    # Usage and overage for the platform admin (billing stays manual: nothing is charged).
    try:
        data["usage"] = usage.summary(tenant_id, settings.app_database_url)
    except Exception:  # noqa: BLE001 - the subscription page must open without it
        data["usage"] = None
    return data


def set_subscription(
    settings: Settings, admin_id: str, tenant_id: str, form: dict[str, Any]
) -> None:
    plan_id = v.uuid_value(form.get("plan_id"), "Plan")
    status = form.get("status")
    if status not in SUBSCRIPTION_STATUSES:
        raise v.ServiceError("Unsupported subscription status.")
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        ta.set_subscription(plan_id, status)
        audit.record(settings, admin_id, tenant_id, "subscription.updated", "subscription", None,
                     {"plan_id": plan_id, "status": status})
    plans.clear_cache(tenant_id)  # this process sees the new plan at once; others within 15 s
