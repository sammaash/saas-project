"""Quotations for the business owner (T1061): one follow-up choice instead of the Automations and
Message templates screens.

* ``card`` / ``save_card`` read and write the SAME ``messaging_automations`` row the Automations
  page used (kind ``quotation_followup``), so existing rows keep working and every bound is the
  automation's own (``automations.save_settings`` enforces them).
* "Samma follows up for me" = the automation switched on: step 1 is the free-text nudge inside
  the 24-hour window, step 2 (optional) the template after it; the standard template is created,
  submitted and assigned behind the scenes (``starter_templates.ensure_kind``).
* "I'll follow up myself" = the automation switched off: Samma sends nothing automatically and
  each open quotation offers "Follow up now" (``follow_up_now``) and "Open chat".
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any, Callable

from saas import plans
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import automations, customers, outbound_dispatch, quotation_followups, starter_templates
from . import message_templates as templates
from . import whatsapp as whatsapp_service
from .validation import ServiceError

logger = logging.getLogger(__name__)

KIND = quotation_followups.KIND

#: "First after": the automation's first follow-up must be 1-20 hours after the quotation
#: (``automations.FIRST_DELAY_HOURS``), so "2 days" is the SECOND follow-up's slot (25-336 hours,
#: default 48): choosing two follow-ups gives the owner "tomorrow, then after 2 days".
FIRST_CHOICES = (("3h", "3 hours", 3), ("tomorrow", "Tomorrow", 20))
SECOND_DEFAULT_HOURS = 48
COUNTS = (1, 2)

SELF_NOTE = "Samma sends nothing automatically. Use Follow up now on any open quotation."


def _hours(minutes: int) -> float:
    return round(minutes / 60, 2)


def plan_lock(settings: Settings, tenant_id: str) -> str | None:
    """The plan that unlocks "Samma follows up for me" when this plan lacks it (else None)."""
    if not plans.enforcement_enabled():
        return None
    if plans.plan_allows(tenant_id, plans.AUTOMATIONS, settings.app_database_url):
        return None
    return plans.definition_for(plans.cheapest_plan_for(plans.AUTOMATIONS)).name


def card(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """The follow-up card: ``mode`` (samma | self), ``count`` (1 | 2), ``first`` (choice key or
    None for a delay set elsewhere), ``first_hours`` and whether the second step has its template."""
    automation = automations.get(settings, tenant_id, KIND)
    hours = _hours(automation["first_delay_minutes"])
    first = next((key for key, _, h in FIRST_CHOICES if h == hours), None)
    return {
        "mode": "samma" if automation["enabled"] else "self",
        "count": 2 if automation["second_enabled"] else 1,
        "first": first, "first_hours": hours,
        "second_hours": _hours(automation["second_delay_minutes"]),
        "template_ready": bool(automation["template_id"]),
        "attention": automation.get("attention"),
        "choices": [(key, label) for key, label, _ in FIRST_CHOICES],
    }


def save_card(settings: Settings, tenant_id: str, user_id: str, form: Any) -> str:
    """Save the card. Returns the sentence to show the owner."""
    mode = str(form.get("mode") or "")
    if mode not in ("samma", "self"):
        raise ServiceError("Choose who follows up.", 400)
    current = automations.get(settings, tenant_id, KIND)
    values: dict[str, Any] = {
        "first_delay_hours": _hours(current["first_delay_minutes"]),
        "second_delay_hours": _hours(current["second_delay_minutes"]),
        "second_enabled": "1" if current["second_enabled"] else "",
    }
    if mode == "self":
        automations.save_settings(settings, tenant_id, user_id, KIND, {**values, "enabled": ""})
        return "Saved. " + SELF_NOTE
    lock = plan_lock(settings, tenant_id)
    if lock:
        raise ServiceError(f"Samma following up for you is available on {lock}.", 403)
    try:
        count = int(form.get("count") or 1)
    except ValueError:
        raise ServiceError("Choose 1 or 2 follow-ups.", 400) from None
    if count not in COUNTS:
        raise ServiceError("Choose 1 or 2 follow-ups.", 400)
    choice = dict((key, hours) for key, _, hours in FIRST_CHOICES).get(str(form.get("first") or ""))
    if choice is None:
        raise ServiceError("Choose when the first follow-up goes out.", 400)
    values.update(first_delay_hours=choice, second_enabled="1" if count == 2 else "")
    if count == 2 and not (automations.SECOND_DELAY_HOURS[0] <= values["second_delay_hours"]
                           <= automations.SECOND_DELAY_HOURS[1]):
        values["second_delay_hours"] = SECOND_DEFAULT_HOURS
    # The template first: if WhatsApp cannot be reached the card is NOT switched on half-way.
    message = "Saved. Samma will follow up for you."
    if count == 2:
        outcome = starter_templates.ensure_kind(settings, tenant_id, user_id, KIND)
        if outcome["outcome"] == "failed":
            raise ServiceError(outcome["message"] or "The second follow-up could not be set up.", 409)
        if not outcome["assigned"] and not current["template_id"]:
            message += (" The second follow-up is waiting for WhatsApp approval "
                        "(usually minutes to a few hours); the first goes out meanwhile.")
    automations.save_settings(settings, tenant_id, user_id, KIND, {**values, "enabled": "1"})
    return message


# --------------------------------------------------------------------------- the list
def items_summary(settings: Settings, tenant_id: str, quotation_ids: list[str]) -> dict[str, str]:
    """``{quotation id: "2 x Cake, Candles"}`` for the list's Items column."""
    if not quotation_ids:
        return {}
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select quotation_id, description, quantity from public.quotation_lines "
            "where tenant_id = app.current_tenant_id() and quotation_id = any(%s::uuid[]) "
            "order by quotation_id, id", (list(quotation_ids),))
        rows = cursor.fetchall()
    grouped: dict[str, list[str]] = {}
    for quotation_id, description, quantity in rows:
        qty = str(quantity)
        grouped.setdefault(str(quotation_id), []).append(f"{qty} x {description}")
    out = {}
    for quotation_id, parts in grouped.items():
        shown = ", ".join(parts[:3])
        out[quotation_id] = shown + (f" and {len(parts) - 3} more" if len(parts) > 3 else "")
    return out


def is_open(quotation: dict[str, Any], today: date | None = None) -> bool:
    """An open quotation: issued and not past its valid-until date."""
    today = today or date.today()
    return quotation.get("status") == "issued" and quotation["expiry_date"] >= today


# --------------------------------------------------------------------------- follow up now
def _target(cursor: Any, quotation_id: str) -> dict[str, Any]:
    cursor.execute(
        "select q.status, q.expiry_date, q.created_at, q.quotation_number, q.customer_name, "
        "q.total, q.currency, q.customer_wa_id from public.quotations q "
        "where q.id = %s and q.tenant_id = app.current_tenant_id()", (quotation_id,))
    found = cursor.fetchone()
    if found is None:
        raise ServiceError("Quotation not found.", 404)
    keys = ("status", "expiry_date", "created_at", "number", "customer_name", "total", "currency", "wa_id")
    quotation = dict(zip(keys, found, strict=True))
    cursor.execute("select now()::date")
    today = cursor.fetchone()[0]
    if quotation["status"] != "issued":
        raise ServiceError("This quotation is no longer open.", 409)
    if quotation["expiry_date"] < today:
        raise ServiceError("This quotation has expired.", 409)
    if not quotation["wa_id"]:
        raise ServiceError("This quotation has no WhatsApp number to follow up on.", 409)
    cursor.execute(
        "select exists (select 1 from public.orders o where o.tenant_id = app.current_tenant_id() "
        "and o.whatsapp_wa_id = %s and o.created_at > %s and o.status not in ('draft', 'cancelled'))",
        (quotation["wa_id"], quotation["created_at"]))
    if cursor.fetchone()[0]:
        raise ServiceError("The customer has already placed an order, so no follow-up is needed.", 409)
    cursor.execute(
        "select d.conversation_id, d.channel_id from public.quotation_deliveries d "
        "where d.tenant_id = app.current_tenant_id() and d.quotation_id = %s "
        "and d.conversation_id is not null and d.channel_id is not null "
        "order by d.created_at desc limit 1", (quotation_id,))
    delivery = cursor.fetchone()
    if delivery is None:
        raise ServiceError("This quotation is not linked to a WhatsApp chat. Use Open chat.", 409)
    quotation["conversation_id"], quotation["channel_id"] = str(delivery[0]), str(delivery[1])
    cursor.execute("select customer_id from public.conversations where id = %s "
                   "and tenant_id = app.current_tenant_id()", (quotation["conversation_id"],))
    row = cursor.fetchone()
    if row is None:
        raise ServiceError("This quotation is not linked to a WhatsApp chat. Use Open chat.", 409)
    quotation["customer_id"] = str(row[0])
    if automations.opted_out(cursor, quotation["customer_id"]):
        raise ServiceError("This customer asked not to receive messages.", 409)
    return quotation


def follow_up_now(settings: Settings, tenant_id: str, user_id: str, quotation_id: str, *,
                  send_text: Callable[..., str] | None = None,
                  send_template: Callable[..., str] | None = None,
                  dispatch: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Send the standard follow-up for one open quotation, now.

    Inside the customer's 24-hour window it is the follow-up text (the automation's own step 1
    wording); outside it, the follow-up template (the automation's step 2 template). Both go out
    through ``outbound_dispatch`` exactly like a staff reply. Returns ``{"outcome", "via"}``.
    """
    if not settings.whatsapp_send_enabled:
        raise ServiceError("Sending is disabled in this environment.", 503)
    send_text = send_text or whatsapp_service.send_text
    send_template = send_template or whatsapp_service.send_template
    dispatch = dispatch or outbound_dispatch.dispatch_reply
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        quotation = _target(cursor, quotation_id)
    channel = whatsapp_service.get_channel(settings, tenant_id, quotation["channel_id"])
    if channel is None or not channel.get("phone_number_id"):
        raise ServiceError("This quotation is not linked to a WhatsApp number. Use Open chat.", 409)
    customer = customers.get_customer(settings, tenant_id, quotation["customer_id"])
    first_name = automations.first_name((customer or {}).get("name") or quotation["customer_name"])
    window = templates.window_state(settings, tenant_id, quotation["conversation_id"])
    number = str(quotation["number"])
    if window["open"]:
        body = quotation_followups.step_text(first_name, number)
        row = customers.add_staff_reply(
            settings, tenant_id=tenant_id, channel_id=quotation["channel_id"],
            conversation_id=quotation["conversation_id"], actor_user_id=user_id, body_text=body,
            payload={"kind": "quotation_followup_manual", "quotation_id": quotation_id})
        def send() -> str:
            return send_text(settings, phone_number_id=str(channel["phone_number_id"]),
                             tenant_id=tenant_id, credentials_ref=channel.get("credentials_ref"),
                             recipient=quotation["wa_id"], text=body)
        via = "text"
    else:
        automation = automations.get(settings, tenant_id, KIND)
        template, reason = automations.assigned_template(
            settings, tenant_id, automation, quotation["channel_id"])
        if template is None:
            try:   # set it up behind the scenes; WhatsApp must approve it before it can be used
                starter_templates.ensure_kind(settings, tenant_id, user_id, KIND)
            except ServiceError as error:
                logger.info("follow-up template setup refused tenant=%s reason=%s", tenant_id, error.message[:80])
            raise ServiceError(
                "This customer last wrote more than 24 hours ago, so WhatsApp needs an approved "
                "message for this. Samma is getting it approved (usually minutes to a few hours). "
                "Try again later, or use Open chat.", 409)
        consent = templates.consent_state(settings, tenant_id, quotation["customer_id"])
        blocker = templates.send_blocker(template, conversation_channel_id=quotation["channel_id"],
                                         consent=consent)
        if blocker:
            raise ServiceError(blocker, 409)
        total = f"{quotation['currency']} {quotation['total']:,.2f}"
        expiry = quotation["expiry_date"]
        values = {"customer_name": first_name, "quotation_number": number,
                  "business_name": automations.business_name(settings, tenant_id),
                  "quotation_total": total, "expiry_date": f"{expiry.day} {expiry:%B %Y}"}
        needed = set(templates.placeholders(template.get("header_text"))
                     + templates.placeholders(template["body_text"]))
        values = {k: v for k, v in values.items() if k in needed}
        row = templates.record_template_send(
            settings, tenant_id=tenant_id, channel_id=quotation["channel_id"],
            conversation_id=quotation["conversation_id"], actor_user_id=user_id,
            template=template, values=values)
        def send() -> str:
            return send_template(settings, phone_number_id=str(channel["phone_number_id"]),
                                 tenant_id=tenant_id, credentials_ref=channel.get("credentials_ref"),
                                 recipient=quotation["wa_id"], template=template, values=values)
        via = "template"
    outcome = dispatch(settings, tenant_id=tenant_id, conversation_id=quotation["conversation_id"],
                       message_row_id=str(row["id"]), sender_type="staff", send=send)
    return {"outcome": outcome.kind, "via": via, "conversation_id": quotation["conversation_id"]}
