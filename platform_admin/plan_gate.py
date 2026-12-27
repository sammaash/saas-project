"""The web side of plan gating (T1032): one table that says which feature each tenant route needs,
one check run for EVERY tenant route (GET and POST) from the authorization guard, the
"Available on Growth" upgrade screen, and the navigation locks.

The decision itself lives in ``saas.plans.plan_allows``; nothing here decides by plan name. While
PLAN_ENFORCEMENT is off, ``gate`` returns None for every request and the locks are empty, so the
dashboard behaves exactly as before.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

from flask import Blueprint, abort, current_app, g, render_template

from saas import plans

logger = logging.getLogger("platform_admin.plan_gate")

#: tenant_dashboard endpoint -> the plan feature it needs. An endpoint that is not listed is
#: available on every plan (inbox, handover, enquiries/customers, catalogue, bookings core, WhatsApp
#: connect, settings, ...). tests/test_plan_gating.py walks every registered endpoint so a new
#: route must be classified (here, or in OPEN_ENDPOINTS below) before the suite passes.
ENDPOINT_FEATURES: dict[str, str] = {
    **{f"tenant_dashboard.{name}": plans.QUOTATIONS for name in (
        "quotations", "quotation_detail", "quotation_pdf", "quotation_resend",
        "quotation_followup_settings")},
    **{f"tenant_dashboard.{name}": plans.MESSAGE_TEMPLATES for name in (
        "templates", "templates_new", "templates_detail", "templates_edit", "templates_validate",
        "templates_approve", "templates_submit", "templates_refresh", "templates_revise",
        "templates_archive")},
    **{f"tenant_dashboard.{name}": plans.BROADCASTS for name in (
        "broadcasts", "broadcasts_new", "broadcasts_edit", "broadcasts_detail",
        "broadcasts_test", "broadcasts_confirm", "broadcasts_control")},
    "tenant_dashboard.promotions_create": plans.BROADCASTS,
    "tenant_dashboard.promotions_cancel": plans.BROADCASTS,
    "tenant_dashboard.quotation_follow_up_now": plans.QUOTATIONS,
    "tenant_dashboard.automations_cancel_subscription": plans.AUTOMATIONS,
    **{f"tenant_dashboard.{name}": plans.AUTOMATIONS for name in (
        "back_in_stock", "back_in_stock_mark", "back_in_stock_send")},
    "tenant_dashboard.bookings_insights": plans.BOOKING_ADVANCED,
    "tenant_dashboard.bookings_staff_verify": plans.BOOKING_ADVANCED,
    "tenant_dashboard.bookings_staff_alerts": plans.BOOKING_ADVANCED,
    "tenant_dashboard.bot_quality": plans.BOT_QUALITY,
    "tenant_dashboard.bot_quality_request": plans.BOT_QUALITY,
    "tenant_dashboard.bot_quality_report": plans.BOT_QUALITY,
    "tenant_dashboard.bot_quality_compare": plans.BOT_QUALITY_COMPARE,
    "tenant_dashboard.inbox_lead_stage": plans.LEAD_QUALIFICATION,
    "tenant_dashboard.inbox_lead_alerts": plans.LEAD_QUALIFICATION,
    # T1104: dismissing the hot lead notice only exists where lead qualification does.
    "tenant_dashboard.inbox_hot_dismiss": plans.LEAD_QUALIFICATION,
}

#: Endpoints whose feature depends on the ``<kind>`` in the URL (messaging automations). The
#: booking confirmation / 24h / 2h / cancellation / reschedule messages are open to every plan.
AUTOMATION_ENDPOINTS = ("automations_settings", "automations_assign_confirm",
                        "automations_assign", "automations_clear")
AUTOMATION_KIND_FEATURES = {"quotation_followup": plans.AUTOMATIONS, "restock": plans.AUTOMATIONS,
                            "booking_followup": plans.BOOKING_ADVANCED,
                            "booking_rebook": plans.BOOKING_ADVANCED}

#: Form fields of the booking settings / service forms that belong to "booking advanced". On a
#: plan without it they are ignored (the rest of the form saves normally).
BOOKING_ADVANCED_FIELDS = ("followup_after_hours", "staff_see_own_only", "staff_alerts_form",
                           "staff_alerts_enabled", "rebook_after_days")

#: Where the feature picker for the matrix lives (documented classification of every endpoint
#: that is deliberately open). Kept as a set so the coverage test can assert completeness.
FEATURE_OPEN = "open"


def feature_for(endpoint: str | None, view_args: Mapping[str, Any] | None = None) -> str | None:
    """The gated feature a tenant endpoint needs, or None when every plan may use it."""
    if not endpoint:
        return None
    feature = ENDPOINT_FEATURES.get(endpoint)
    if feature is not None:
        return feature
    name = endpoint.rsplit(".", 1)[-1]
    if endpoint.startswith("tenant_dashboard.") and name in AUTOMATION_ENDPOINTS:
        return AUTOMATION_KIND_FEATURES.get(str((view_args or {}).get("kind") or ""))
    return None


def _url() -> str | None:
    return current_app.extensions["platform"].settings.app_database_url


def gate(endpoint: str | None, view_args: Mapping[str, Any] | None = None):
    """Run from the tenant authorization guard AFTER membership is verified and ``g.tenant_id`` is
    set. Returns None to let the request through, or the upgrade screen. A plan lookup failure
    answers 503 (fail closed) rather than showing gated data."""
    feature = feature_for(endpoint, view_args)
    if feature is None or not plans.enforcement_enabled():
        return None
    try:
        allowed = plans.plan_allows(g.tenant_id, feature, _url())
    except Exception as error:  # noqa: BLE001
        logger.warning("plan check failed endpoint=%s error=%s", endpoint, type(error).__name__)
        abort(503)
    if allowed:
        return None
    return upgrade_screen(feature)


def upgrade_screen(feature: str):
    required = plans.definition_for(plans.cheapest_plan_for(feature))
    try:
        current = plans.tenant_plan(g.tenant_id, _url())
    except Exception:  # noqa: BLE001 - the screen still explains the feature
        current = None
    return render_template("tenant/upgrade.html", feature=feature,
                           feature_label=plans.FEATURE_LABELS.get(feature, "This feature"),
                           required_plan=required.name, current_plan=current)


def strip_booking_advanced(form):
    """The booking form without the advanced fields when the plan lacks them (else unchanged)."""
    if not plans.enforcement_enabled():
        return form
    try:
        allowed = plans.plan_allows(g.tenant_id, plans.BOOKING_ADVANCED, _url())
    except Exception:  # noqa: BLE001
        abort(503)
    if allowed:
        return form
    kept = form.copy()
    for key in BOOKING_ADVANCED_FIELDS:
        kept.poplist(key) if hasattr(kept, "poplist") else kept.pop(key, None)
    return kept


# --- navigation locks -------------------------------------------------------------------------
plan_bp = Blueprint("plan_gate", __name__)

_NAV_FEATURES = {"quotations": plans.QUOTATIONS, "templates": plans.MESSAGE_TEMPLATES,
                 "automations": plans.AUTOMATIONS, "broadcasts": plans.BROADCASTS,
                 "bot_quality": plans.BOT_QUALITY}


def nav_locks() -> dict[str, str]:
    """``{nav key: plan name that unlocks it}`` for the current tenant ({} while enforcement is
    off, outside a tenant page, or when the plan cannot be read: a cosmetic lock never errors)."""
    tenant_id = g.get("tenant_id")
    if not tenant_id or not plans.enforcement_enabled():
        return {}
    cached = g.get("_plan_nav_locks")
    if cached is not None:
        return cached
    locks: dict[str, str] = {}
    try:
        info = plans.tenant_plan(tenant_id, _url())
        for key, feature in _NAV_FEATURES.items():
            if not info.allows(feature):
                locks[key] = plans.definition_for(plans.cheapest_plan_for(feature)).name
    except Exception:  # noqa: BLE001
        logger.warning("nav lock lookup failed")
    g._plan_nav_locks = locks
    return locks


@plan_bp.app_context_processor
def _inject() -> dict:
    return {"nav_locks": nav_locks}
