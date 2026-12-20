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


def add_extra_ai_replies(
    settings: Settings, admin_id: str, tenant_id: str, form: dict[str, Any]
) -> None:
    """T1048: record extra AI replies for the tenant's current month (additive, audited).

    Billing stays manual: nothing is charged and nobody is messaged."""
    def audited(entry: dict[str, Any]) -> None:
        # Inside the grant's own transaction: an audit failure rolls the grant back.
        audit.record(settings, admin_id, tenant_id, "usage.extra_ai_replies_added", "usage", None,
                     {"metric": usage.AI_REPLIES, "period": entry["period"],
                      "amount": entry["amount"], "reason": entry["reason"]})

    try:
        usage.add_extra_replies(tenant_id, settings.app_database_url,
                                form.get("amount"), form.get("reason"), admin_id,
                                on_recorded=audited)
    except ValueError as error:
        raise v.ServiceError(str(error)) from None
    except LookupError:
        raise v.ServiceError("Extra replies are not available yet.", 409) from None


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
