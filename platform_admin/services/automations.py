"""Messaging automations (0057): settings, one-click template assignment, shared checks.

Two automations exist, each switched on by the business owner:

* ``quotation_followup`` -- after a WhatsApp quotation was delivered, one free-form follow-up
  inside the 24-hour customer-service window, and optionally a second one later with an
  approved template (``quotation_followups.py``).
* ``restock`` -- a customer who asks for an out-of-stock product may ask to be told when it
  is available again; when it is, they get one notification (``restock.py``).

Assigning a template never switches an automation on; switching on never assigns a template.
Only a template that is approved by Meta, belongs to this tenant's WhatsApp number and uses
only placeholders the automation can fill can be assigned, and every send re-checks that
(the template's status can change at Meta at any time).

Sending runs in ``automation_pump`` through the existing dispatch boundary
(``outbound_dispatch.dispatch_reply``) and the existing WhatsApp send functions.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from psycopg.types.json import Jsonb

from saas import plans
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import message_templates as templates
from .validation import ServiceError

logger = logging.getLogger(__name__)

BASE_KINDS = ("quotation_followup", "restock")
#: Bookings Phase 3a (0060): customer booking messages. Shown only to tenants whose Bookings
#: area is on; the work rows live in booking_reminders (saas/booking_reminders.py).
BOOKING_KINDS = ("booking_confirmation", "booking_reminder_24h", "booking_reminder_2h",
                 "booking_cancellation", "booking_reschedule",
                 "booking_followup", "booking_rebook")
KINDS = BASE_KINDS + BOOKING_KINDS
KIND_LABELS = {"quotation_followup": "Quotation follow-ups", "restock": "Restock notifications",
               "booking_confirmation": "Booking confirmations",
               "booking_reminder_24h": "24-hour booking reminders",
               "booking_reminder_2h": "2-hour booking reminders",
               "booking_cancellation": "Booking cancellation notices",
               "booking_reschedule": "Booking reschedule notices",
               "booking_followup": "Post-appointment follow-ups",
               "booking_rebook": "Rebooking reminders"}
USE_LABELS = {"quotation_followup": "quotation reminders", "restock": "restock notifications",
              "booking_confirmation": "booking confirmations",
              "booking_reminder_24h": "24-hour booking reminders",
              "booking_reminder_2h": "2-hour booking reminders",
              "booking_cancellation": "booking cancellations",
              "booking_reschedule": "booking reschedules",
              "booking_followup": "post-appointment follow-ups",
              "booking_rebook": "rebooking reminders"}
_BOOKING_VARIABLES = {
    "customer_name": "the customer's first name",
    "business_name": "your business name",
    "service_name": "the service booked",
    "staff_name": "the specialist's name",
    "appointment_date": "the appointment date, e.g. Sat 14 Dec",
    "appointment_time": "the appointment time, e.g. 2:30 PM",
    "booking_reference": "the booking reference",
    "cancellation_cutoff": "how late a booking can be changed, e.g. 2 hours",
}

#: Placeholders each automation can fill from its own records.
VARIABLES: dict[str, dict[str, str]] = {
    "quotation_followup": {
        "customer_name": "the customer's first name",
        "quotation_number": "the quotation number",
        "business_name": "your business name",
        "quotation_total": "the quotation total",
        "expiry_date": "the date the quotation expires",
    },
    "restock": {
        "customer_name": "the customer's first name",
        "product_name": "the product's name",
        "business_name": "your business name",
    },
    **{kind: dict(_BOOKING_VARIABLES) for kind in BOOKING_KINDS},
}

#: Bookings Phase 3b (0061): staff messages. Settings (``configuration.bookings.staff_alerts``),
#: not owner automations: never rows in messaging_automations. Placeholders their templates can use.
STAFF_KINDS = ("booking_staff_new_booking", "booking_staff_daily")
STAFF_VARIABLES: dict[str, dict[str, str]] = {
    "booking_staff_new_booking": {
        "staff_name": "the specialist's name",
        "business_name": "your business name",
        "customer_name": "the customer's first name",
        "service_name": "the service booked",
        "appointment_date": "the appointment date, e.g. Sat 14 Dec",
        "appointment_time": "the appointment time, e.g. 2:30 PM",
        "booking_reference": "the booking reference",
    },
    "booking_staff_daily": {
        "staff_name": "the specialist's name",
        "business_name": "your business name",
        "appointment_date": "the day, e.g. Sat 14 Dec",
        "booking_count": "how many bookings that day",
        "schedule": "the day's bookings on one line, e.g. 9:00 AM Haircut (Amina); ...",
    },
}

DEFAULTS = {"enabled": False, "template_id": None, "first_delay_minutes": 180,
            "second_enabled": True, "second_delay_minutes": 2880, "attention": None}
FIRST_DELAY_HOURS = (1, 20)
SECOND_DELAY_HOURS = (25, 336)

#: Every reason an automated message was not sent, in the owner's words.
REASON_LABELS = {
    "automation_off": "The automation was switched off",
    "quotation_cancelled": "The quotation was cancelled",
    "quotation_expired": "The quotation expired",
    "converted": "The customer placed an order",
    "superseded": "The customer asked for a newer quotation",
    "customer_replied": "The customer replied",
    "opted_out": "The customer opted out",
    "staff_handling": "Staff is handling the chat",
    "window_closed": "The 24-hour window had closed",
    "template_unavailable": "No approved template is assigned",
    "no_consent": "The customer has not opted in",
    "sequence_stopped": "The follow-up sequence had stopped",
    "no_number": "The customer has no WhatsApp number",
    "not_delivered": "The message could not be delivered",
    "offer_not_delivered": "The question could not be delivered",
    "product_unavailable": "The product is not available",
    "product_removed": "The product was removed",
    "customer": "Cancelled by the customer",
    "staff": "Cancelled from the dashboard",
    "expired": "Nothing was sent within 90 days",
    "quiet_hours": "Waiting until 08:00",
    "prepare_failed": "The message could not be prepared",
    # Bookings (0060)
    "bookings_off": "Bookings are switched off",
    "booking_cancelled": "The booking was cancelled",
    "booking_closed": "The booking was completed or marked no-show",
    "not_confirmed": "The booking is not confirmed",
    "not_cancelled": "The booking is no longer cancelled",
    "rescheduled": "The booking was moved to another time",
    "appointment_passed": "The appointment time had passed",
    "too_late": "It was too late to send it",
    "outside_send_window": "It would have been outside your sending hours",
    "phone_only_contact": "This customer has not messaged you on WhatsApp",
    "no_conversation": "There is no WhatsApp conversation with this customer",
    # Bookings staff messages (0061)
    "staff_alerts_off": "Staff alerts are switched off",
    "alerts_off": "Alerts are off for this specialist",
    "staff_inactive": "The specialist is inactive",
    "number_changed": "The specialist's number changed",
    "number_not_verified": "The specialist's number is not verified",
    "not_assigned": "The booking moved to another specialist",
    "empty_day": "No bookings that day",
    # Bookings follow-up and rebook (0063)
    "booking_changed": "The booking was corrected after it was completed",
    "no_marketing_consent": "The customer has not agreed to marketing messages",
    "already_rebooked": "The customer already has a later booking for this service",
    "service_inactive": "The service is no longer offered",
    "no_rebook_interval": "No rebooking interval is set for this service",
    "interval_cap": "A rebooking reminder for this service was already sent recently",
}


def _schema_missing(error: Exception) -> bool:
    return getattr(error, "sqlstate", None) in ("42P01", "42883", "42703")


def schema_ready(settings: Settings, tenant_id: str) -> bool:
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute("select 1 from public.messaging_automations limit 1")
    except Exception as error:  # noqa: BLE001
        if _schema_missing(error):
            return False
        raise
    return True


def record_event(cursor: Any, kind: str, event: str, *, subject_id: str | None = None,
                 reason: str | None = None, actor: str | None = None,
                 detail: dict[str, Any] | None = None) -> None:
    """Append one audit row (same transaction as the change it describes)."""
    cursor.execute(
        "insert into public.automation_events (tenant_id, kind, subject_id, event, reason, "
        "actor_user_id, detail) values (app.current_tenant_id(), %s, %s, %s, %s, %s, %s)",
        (kind, subject_id, event[:60], (reason or None) and str(reason)[:120], actor,
         Jsonb(detail or {})))


def load(cursor: Any, kind: str) -> dict[str, Any]:
    """The tenant's settings for one automation (defaults when never saved)."""
    cursor.execute(
        "select enabled, template_id, first_delay_minutes, second_enabled, second_delay_minutes, "
        "attention, updated_at from public.messaging_automations "
        "where tenant_id = app.current_tenant_id() and kind = %s", (kind,))
    row = cursor.fetchone()
    if row is None:
        return {"kind": kind, **DEFAULTS, "updated_at": None}
    keys = ("enabled", "template_id", "first_delay_minutes", "second_enabled",
            "second_delay_minutes", "attention", "updated_at")
    return {"kind": kind, **dict(zip(keys, row, strict=True))}


def get(settings: Settings, tenant_id: str, kind: str) -> dict[str, Any]:
    _check_kind(kind)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        return load(cursor, kind)


def _check_kind(kind: str) -> None:
    if kind not in KINDS:
        raise ServiceError("Unknown automation.", 404)


def _upsert(cursor: Any, kind: str, values: dict[str, Any], actor: str) -> None:
    columns = list(values)
    cursor.execute(
        f"insert into public.messaging_automations (tenant_id, kind, {', '.join(columns)}, "
        f"updated_by) values (app.current_tenant_id(), %s, {', '.join(['%s'] * len(columns))}, %s) "
        f"on conflict (tenant_id, kind) do update set "
        + ", ".join(f"{c} = excluded.{c}" for c in columns)
        + ", updated_by = excluded.updated_by, updated_at = now()",
        (kind, *values.values(), actor))


def _hours(raw: Any, label: str, bounds: tuple[int, int]) -> int:
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        raise ServiceError(f"{label} must be a number of hours.", 400) from None
    if not bounds[0] <= value <= bounds[1]:
        raise ServiceError(f"{label} must be between {bounds[0]} and {bounds[1]} hours.", 400)
    return int(round(value * 60))


def save_settings(settings: Settings, tenant_id: str, user_id: str, kind: str,
                  form: dict[str, Any]) -> None:
    """Owner: switch an automation on/off and (follow-ups) set the delays."""
    _check_kind(kind)
    values: dict[str, Any] = {"enabled": form.get("enabled") == "1"}
    if kind == "quotation_followup":
        values["first_delay_minutes"] = _hours(form.get("first_delay_hours"),
                                               "First follow-up delay", FIRST_DELAY_HOURS)
        values["second_enabled"] = form.get("second_enabled") == "1"
        values["second_delay_minutes"] = _hours(form.get("second_delay_hours"),
                                                "Second follow-up delay", SECOND_DELAY_HOURS)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        before = load(cursor, kind)
        _upsert(cursor, kind, values, user_id)
        changes = {k: v for k, v in values.items() if before.get(k) != v}
        if changes:
            record_event(cursor, kind, "settings_changed", actor=user_id,
                         detail={k: v for k, v in changes.items()})


# --------------------------------------------------------------------------- templates
def template_problems(template: dict[str, Any], kind: str,
                      channel_ids: set[str]) -> list[str]:
    """Why this template cannot be used for this automation now ([] = usable)."""
    problems = []
    if template.get("status") != "approved" or template.get("meta_status") not in templates.SENDABLE_META:
        status = templates.STATUS_LABELS.get(template.get("status"), template.get("status"))
        problems.append(f"Meta has not approved it (status: {status}).")
    if str(template.get("channel_id")) not in channel_ids:
        problems.append("It belongs to a WhatsApp number this business no longer uses.")
    names = set(templates.placeholders(template.get("header_text"))
                + templates.placeholders(template.get("body_text")))
    unknown = sorted(names - set(VARIABLES.get(kind) or STAFF_VARIABLES.get(kind) or {}))
    if unknown:
        problems.append("It uses placeholders this automation cannot fill: "
                        + ", ".join("{{" + n + "}}" for n in unknown) + ".")
    return problems


def _channel_ids(cursor: Any) -> set[str]:
    cursor.execute("select id from public.tenant_channels where tenant_id = app.current_tenant_id() "
                   "and status = 'active'")
    return {str(r[0]) for r in cursor.fetchall()}


def channel_ids(settings: Settings, tenant_id: str) -> set[str]:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        return _channel_ids(cursor)


def assignment_preview(settings: Settings, tenant_id: str, kind: str,
                       template_id: str) -> dict[str, Any]:
    """What the confirmation page shows before a one-click assignment."""
    _check_kind(kind)
    template = templates.get_template(settings, tenant_id, template_id)  # RLS: own tenant only
    problems = template_problems(template, kind, channel_ids(settings, tenant_id))
    if custom_template_blocked(settings, tenant_id, str(template["id"])):
        problems.append(CUSTOM_TEMPLATE_MESSAGE)
    current = get(settings, tenant_id, kind)
    names = list(dict.fromkeys(templates.placeholders(template.get("header_text"))
                               + templates.placeholders(template.get("body_text"))))
    return {"kind": kind, "label": KIND_LABELS[kind], "use_label": USE_LABELS[kind],
            "template": template, "problems": problems,
            "fills": [(n, VARIABLES[kind].get(n, "cannot be filled")) for n in names],
            "replaces": str(current["template_id"]) if current["template_id"] and
            str(current["template_id"]) != str(template["id"]) else None,
            "enabled": current["enabled"],
            "preview": templates.render_preview(template)}


CUSTOM_TEMPLATE_REASON = "plan_not_included"
CUSTOM_TEMPLATE_MESSAGE = ("Your plan uses Samma-made templates only. Upgrade to Growth to use "
                           "templates you create yourself.")


def custom_template_blocked(settings: Settings, tenant_id: str, template_id: str) -> bool:
    """True when the plan lacks message_templates (Starter) and this template was NOT made by
    Samma. Samma-made = provisioned by the platform, i.e. ``created_by`` is null (every template
    a tenant user creates records that user). Always False while enforcement is off; fails
    closed (True) when the plan or the template cannot be read."""
    if not plans.enforcement_enabled():
        return False
    try:
        if plans.plan_allows(tenant_id, plans.MESSAGE_TEMPLATES, settings.app_database_url):
            return False
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute("select created_by from public.whatsapp_templates where id = %s "
                           "and tenant_id = app.current_tenant_id()", (template_id,))
            row = cursor.fetchone()
        return row is None or row[0] is not None
    except Exception as error:  # noqa: BLE001
        logger.warning("custom template check failed; blocking tenant=%s error=%s", tenant_id,
                       type(error).__name__)
        return True


def assign_template(settings: Settings, tenant_id: str, user_id: str | None, kind: str,
                    template_id: str, *, system_source: str | None = None,
                    only_if_unassigned: bool = False) -> None:
    """Owner, after the confirmation page: use this template for this automation.

    Re-checked here (server side): the confirmation page is not trusted. Never enables the
    automation. ``system_source`` marks an assignment made by Samma itself (no user): it is
    recorded in the audit event as done by the system. ``only_if_unassigned`` refuses (409)
    when the automation already has a template, decided inside the same transaction.
    """
    _check_kind(kind)
    template = templates.get_template(settings, tenant_id, template_id)
    if custom_template_blocked(settings, tenant_id, str(template["id"])):
        raise ServiceError(CUSTOM_TEMPLATE_MESSAGE, 403)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        problems = template_problems(template, kind, _channel_ids(cursor))
        if problems:
            raise ServiceError("This template cannot be used: " + " ".join(problems), 409)
        before = load(cursor, kind)
        if only_if_unassigned and before["template_id"]:
            raise ServiceError("This automation already has a template.", 409)
        _upsert(cursor, kind, {"template_id": str(template["id"]), "attention": None}, user_id)
        detail = {"name": template["name"], "language": template["language"],
                  "replaced": str(before["template_id"]) if before["template_id"] else None}
        if system_source:
            detail.update(by="system", source=system_source)
        record_event(cursor, kind, "template_assigned", subject_id=str(template["id"]),
                     actor=user_id, detail=detail)


def clear_template(settings: Settings, tenant_id: str, user_id: str, kind: str) -> None:
    _check_kind(kind)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        before = load(cursor, kind)
        if not before["template_id"]:
            return
        _upsert(cursor, kind, {"template_id": None, "attention": None}, user_id)
        record_event(cursor, kind, "template_removed", subject_id=str(before["template_id"]),
                     actor=user_id)


def assigned_template(settings: Settings, tenant_id: str, automation: dict[str, Any],
                      channel_id: str) -> tuple[dict[str, Any] | None, str | None]:
    """The assigned template if usable now for this conversation's number, else a reason."""
    if not automation.get("template_id"):
        return None, "template_unavailable"
    try:
        template = templates.get_template(settings, tenant_id, str(automation["template_id"]))
    except ServiceError:
        return None, "template_unavailable"
    problems = template_problems(template, automation["kind"], {str(channel_id)})
    if problems:
        return None, "template_unavailable"
    # Send time: a custom template assigned before a downgrade to Starter is not used (kept).
    if custom_template_blocked(settings, tenant_id, str(template["id"])):
        return None, CUSTOM_TEMPLATE_REASON
    return template, None


def flag_attention(settings: Settings, tenant_id: str, kind: str, text: str) -> None:
    """Show the owner a problem on the Automations page (e.g. template paused by Meta)."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "update public.messaging_automations set attention = %s, updated_at = now() "
            "where tenant_id = app.current_tenant_id() and kind = %s "
            "and attention is distinct from %s", (text[:300], kind, text[:300]))
        if cursor.rowcount:
            record_event(cursor, kind, "attention", reason=text[:120])


# --------------------------------------------------------------------------- values
def first_name(name: Any, fallback: str = "there") -> str:
    words = str(name or "").strip().split()
    value = words[0] if words else ""
    return value[:60] if value and value.lower() not in ("customer", "unknown") else fallback


def business_name(settings: Settings, tenant_id: str) -> str:
    from . import menu as menu_service  # noqa: PLC0415 - avoid an import cycle

    try:
        name = (menu_service.load_document(settings, tenant_id) or {}).get("business_name")
    except Exception as error:  # noqa: BLE001 - fall back to the tenant name
        logger.error("Business name read failed tenant=%s error=%s", tenant_id,
                     type(error).__name__)
        name = None
    if not name:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute("select name from public.tenants where id = app.current_tenant_id()")
            row = cursor.fetchone()
            name = row[0] if row else None
    return str(name or "us")[:80]


def opted_out(cursor: Any, customer_id: str) -> bool:
    """Any recorded opt-out (latest choice per category) blocks every automated message."""
    cursor.execute(
        "select exists (select 1 from (select distinct on (category) status "
        "  from public.customer_messaging_consents where customer_id = %s "
        "  and tenant_id = app.current_tenant_id() "
        "  order by category, recorded_at desc, (status = 'opted_out') desc, id) latest "
        "  where status = 'opted_out')", (customer_id,))
    return bool(cursor.fetchone()[0])


def last_inbound_at(cursor: Any, customer_id: str, channel_id: str) -> datetime | None:
    """The customer's latest message to this number (any conversation), DB clock."""
    cursor.execute(
        "select max(m.created_at) from public.messages m "
        "join public.conversations c on c.id = m.conversation_id and c.tenant_id = m.tenant_id "
        "where m.tenant_id = app.current_tenant_id() and m.direction = 'inbound' "
        "and (m.payload ->> 'imported_from') is distinct from 'history' "
        "and c.customer_id = %s and c.channel_id = %s", (customer_id, channel_id))
    return cursor.fetchone()[0]


#: Free-form messages are sent only while at least this much of the window is left.
WINDOW_MARGIN_MINUTES = 30


def window_open(cursor: Any, customer_id: str, channel_id: str) -> bool:
    """True while the customer-service window has at least the margin left (DB clock)."""
    last = last_inbound_at(cursor, customer_id, channel_id)
    if last is None:
        return False
    cursor.execute("select now() < %s + interval '24 hours' - make_interval(mins => %s)",
                   (last, WINDOW_MARGIN_MINUTES))
    return bool(cursor.fetchone()[0])


# --------------------------------------------------------------------------- dashboard
def overview(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """Everything the Automations page shows."""
    if not schema_ready(settings, tenant_id):
        return {"schema": False}
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        result: dict[str, Any] = {"schema": True}
        ids = _channel_ids(cursor)
        for kind in KINDS:
            item = load(cursor, kind)
            item["template"] = None
            if item["template_id"]:
                cursor.execute(templates._select(cursor) + " where id = %s and tenant_id = "  # noqa: SLF001
                               "app.current_tenant_id()", (str(item["template_id"]),))
                item["template"] = templates._row(cursor.fetchone())  # noqa: SLF001
            item["template_problems"] = (template_problems(item["template"], kind, ids)
                                         if item["template"] else [])
            result[kind] = item
        cursor.execute(
            "select step, status, reason, count(*) from public.quotation_followups "
            "where tenant_id = app.current_tenant_id() group by step, status, reason")
        result["followup_counts"] = [dict(zip(("step", "status", "reason", "n"), r, strict=True))
                                     for r in cursor.fetchall()]
        cursor.execute(
            "select f.step, f.status, f.reason, f.due_at, f.settled_at, q.quotation_number, "
            "       cu.name, cu.wa_id "
            "from public.quotation_followups f "
            "join public.quotations q on q.id = f.quotation_id and q.tenant_id = f.tenant_id "
            "join public.customers cu on cu.id = f.customer_id and cu.tenant_id = f.tenant_id "
            "where f.tenant_id = app.current_tenant_id() "
            "order by coalesce(f.settled_at, f.due_at) desc, f.step limit 30")
        result["followups"] = [dict(zip(("step", "status", "reason", "due_at", "settled_at",
                                         "quotation_number", "customer_name", "wa_id"), r,
                                        strict=True)) for r in cursor.fetchall()]
        cursor.execute(
            "select s.status, count(*), "
            "  count(*) filter (where s.status = 'subscribed' and s.blocked_reason is not null) "
            "from public.restock_subscriptions s where s.tenant_id = app.current_tenant_id() "
            "group by s.status")
        result["restock_counts"] = {r[0]: r[1] for r in cursor.fetchall()}
        cursor.execute(
            "select s.id, s.status, s.reason, s.blocked_reason, s.consented_at, s.notified_at, "
            "       s.created_at, p.name, cu.name, cu.wa_id, "
            "       exists (select 1 from public.product_variants v where v.product_id = p.id "
            "               and v.tenant_id = p.tenant_id and v.is_active "
            "               and v.availability in ('IN_STOCK', 'MADE_TO_ORDER')) and p.is_active "
            "from public.restock_subscriptions s "
            "join public.products p on p.id = s.product_id and p.tenant_id = s.tenant_id "
            "join public.customers cu on cu.id = s.customer_id and cu.tenant_id = s.tenant_id "
            "where s.tenant_id = app.current_tenant_id() and s.status <> 'offered' "
            "order by (s.status in ('subscribed', 'sending')) desc, s.updated_at desc limit 50")
        result["subscriptions"] = [dict(zip(("id", "status", "reason", "blocked_reason",
                                             "consented_at", "notified_at", "created_at",
                                             "product_name", "customer_name", "wa_id",
                                             "available"), r, strict=True))
                                   for r in cursor.fetchall()]
    result["restock"]["state"] = restock_state(result["restock"])
    for kind in BOOKING_KINDS:
        result[kind]["state"] = restock_state(result[kind])
    result["booking_messages"], result["booking_counts"] = _booking_activity(settings, tenant_id)
    return result


def _booking_activity(settings: Settings, tenant_id: str) -> tuple[list[dict[str, Any]],
                                                                   dict[str, int]]:
    """Latest booking messages and counts (0060); empty when the table is not there."""
    from . import booking_reminders  # noqa: PLC0415 - avoid an import cycle

    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            return booking_reminders.recent(cursor), booking_reminders.counts(cursor)
    except Exception as error:  # noqa: BLE001
        if not _schema_missing(error):
            raise
        return [], {}


def restock_state(item: dict[str, Any]) -> str:
    """The one-line state the owner sees on the restock card."""
    template = item.get("template")
    if not item.get("enabled"):
        return "Off"
    if template is None:
        return "Waiting for a template"
    if template.get("status") in ("submitting", "submit_unknown", "pending") or \
            template.get("meta_status") in ("PENDING", "IN_APPEAL"):
        return "Waiting for Meta approval"
    if item.get("template_problems") or item.get("attention"):
        return "Paused due to an issue"
    return "Ready"


def assignments(settings: Settings, tenant_id: str) -> dict[str, list[str]] | None:
    """template id -> the automations using it; None when unavailable.

    Never raises: the Message templates page must keep working exactly as before if this
    optional column cannot be read (0057 not applied, database hiccup); it is then hidden.
    """
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute("select template_id, kind from public.messaging_automations "
                           "where tenant_id = app.current_tenant_id() and template_id is not null")
            found: dict[str, list[str]] = {}
            for template_id, kind in cursor.fetchall():
                found.setdefault(str(template_id), []).append(kind)
            return found
    except Exception as error:  # noqa: BLE001
        if not _schema_missing(error):
            logger.error("Template assignments unavailable tenant=%s error=%s", tenant_id,
                         type(error).__name__)
        return None
