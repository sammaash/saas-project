"""Booking messages to customers (Bookings Phase 3a, migration 0060): the sender.

Rows are scheduled by ``saas/booking_reminders.py`` in the booking's own transaction. This module
is called by the messaging-automations pump (``automation_pump``) and sends at most ``BATCH`` due
rows per tenant per pass, copying the proven ``quotation_followups`` pattern:

1. ``expire_stuck``: a claim older than 10 minutes is settled from its message row (never resent)
   or released when it never reached dispatch.
2. the next due row is locked (``for update skip locked``) and EVERY condition is re-read from the
   database (``_stop_reason``); nothing is trusted from scheduling time.
3. inside the customer's 24-hour window (with a 30-minute margin) the message is free-form text;
   otherwise the owner's assigned, Meta-approved template, only with the customer's recorded opt-in
   (``message_templates.send_blocker``). Reminders always need the customer's UTILITY opt-in
   (owner decision D-3), given by the "Remind me" button on the confirmation or recorded by staff.
4. the row is claimed (``attempted_at`` is the fencing token), the outbound message row is saved
   first and linked, and the send goes through ``outbound_dispatch.dispatch_reply`` with a
   ``guard`` that re-reads the stop conditions under the conversation lock. ``notice=True``: booking
   messages are sent while staff handle the chat (owner decision D-6), because the customer expects
   them; they are platform-worded, never model-written.
5. the outcome is settled under the claim fence: sent / skipped / stopped / failed / unknown.
   Unknown outcomes are never resent.

Phone-only contacts (``customers.identity_kind <> 'whatsapp'``) never receive anything.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

from saas import booking_reminders as core
from saas import bookings as booking_core
from saas import plans
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import automations
from . import message_templates as templates
from .quotation_followups import abandon_message, abandon_orphans, db_now, template_guard
from .validation import ServiceError

logger = logging.getLogger(__name__)

BATCH = 10
STUCK_CLAIM_MINUTES = 10
PREFIX = "booking.v1.remind."
_BUTTON_RE = re.compile(r"^booking\.v1\.remind\.([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")
#: How late (after ``due_at``) a message may still go out; later is ``too_late``.
MAX_LATE = {"confirmation": timedelta(hours=1), "cancellation": timedelta(hours=1),
            "reschedule": timedelta(hours=1), "reminder_24h": timedelta(hours=6),
            "reminder_2h": timedelta(minutes=45),
            # Phase 5b: a follow-up goes the same or next day; a rebook reminder tolerates a long
            # pump outage but not a stale one.
            "followup": timedelta(hours=48), "rebook": timedelta(days=14)}
#: Reasons that mean the booking itself moved on (stopped, not skipped).
STOP_REASONS = frozenset({"bookings_off", "booking_cancelled", "booking_closed", "rescheduled",
                          "appointment_passed", "not_cancelled", "booking_changed",
                          "already_rebooked", "service_inactive", "no_rebook_interval",
                          "interval_cap"})
STATUS_LABELS = {"scheduled": "Scheduled", "sending": "Sending", "sent": "Sent",
                 "skipped": "Not sent", "stopped": "Stopped", "failed": "Failed",
                 "unknown": "Outcome unknown"}
KIND_LABELS = {kind: label for kind, (_a, _t, label) in core.BOOKING_KIND_MAP.items()}
CLAIM_LOST = "claim_lost"
WINDOW_CLOSED = "window_closed"
_ACTIVE_BOOKING = ("pending", "confirmed")


@dataclass(frozen=True)
class Result:
    reminder_id: str | None
    outcome: str  # idle | sent | skipped | stopped | failed | unknown | waiting | error
    reason: str | None = None


# --------------------------------------------------------------------------- buttons / texts
def remind_button(booking_id: str) -> list[dict[str, str]]:
    return [{"id": f"{PREFIX}{booking_id}", "title": "Remind me"}]


def parse_button(action_id: Any) -> str | None:
    match = _BUTTON_RE.match(str(action_id or ""))
    return match.group(1) if match else None


def format_date(instant: datetime, tz: ZoneInfo) -> str:
    local = instant.astimezone(tz)
    return f"{local:%a} {local.day} {local:%b}"


def format_time(instant: datetime, tz: ZoneInfo) -> str:
    local = instant.astimezone(tz)
    hour = local.hour % 12 or 12
    return f"{hour}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


def message_text(kind: str, v: dict[str, str], *, ask_reminder: bool = False) -> str:
    """The free-form wording (inside the 24-hour window). Platform text, never model-written."""
    with_staff = f" with {v['staff_name']}" if v.get("staff_name") else ""
    when = f"{v['appointment_date']} at {v['appointment_time']}"
    if kind == "confirmation":
        text = (f"Hi {v['customer_name']}, your booking is confirmed: {v['service_name']}{with_staff} "
                f"on {when}. Reference {v['booking_reference']}.")
        if ask_reminder:
            text += " Tap \"Remind me\" if you'd like a reminder before your appointment."
        return text
    if kind in core.REMINDER_KINDS:
        return (f"Hi {v['customer_name']}, a reminder of your {v['service_name']} appointment"
                f"{with_staff} on {when}. Reply here if you need to change it.")
    if kind == "cancellation":
        return (f"Hi {v['customer_name']}, your {v['service_name']} booking on {when} "
                f"(reference {v['booking_reference']}) has been cancelled. Reply here if you'd like "
                "to book another time.")
    return (f"Hi {v['customer_name']}, your {v['service_name']} booking has moved to {when}"
            f"{with_staff}. Reference {v['booking_reference']}.")


# --------------------------------------------------------------------------- reads
_COLUMNS = ("id", "booking_id", "kind", "customer_id", "anchor_start_at", "due_at", "status",
            "message_id", "template_id")
_SELECT = "select " + ", ".join(f"r.{c}" for c in _COLUMNS) + " from public.booking_reminders r"


def _context(cursor: Any, booking_id: str) -> dict[str, Any] | None:
    cursor.execute(
        "select b.status, b.start_at, b.reference, b.service_name, b.conversation_id, b.customer_id, "
        "       s.display_name, cu.name, cu.wa_id, cu.identity_kind, ts.timezone, ts.configuration, "
        "       b.service_id, b.completed_at "
        "from public.bookings b "
        "join public.customers cu on cu.id = b.customer_id and cu.tenant_id = b.tenant_id "
        "left join public.booking_staff s on s.id = b.staff_id and s.tenant_id = b.tenant_id "
        "left join public.tenant_settings ts on ts.tenant_id = b.tenant_id "
        "where b.id = %s and b.tenant_id = app.current_tenant_id()", (booking_id,))
    row = cursor.fetchone()
    if row is None:
        return None
    keys = ("status", "start_at", "reference", "service_name", "conversation_id", "customer_id",
            "staff_name", "customer_name", "wa_id", "identity_kind", "timezone", "configuration",
            "service_id", "completed_at")
    return dict(zip(keys, row, strict=True))


def _utility_opted_in(cursor: Any, customer_id: str) -> bool:
    cursor.execute(
        "select status from public.customer_messaging_consents where customer_id = %s "
        "and tenant_id = app.current_tenant_id() and category = 'UTILITY' "
        "order by recorded_at desc, (status = 'opted_out') desc, id limit 1", (customer_id,))
    found = cursor.fetchone()
    return bool(found and found[0] == "opted_in")


def _marketing_opted_in(cursor: Any, customer_id: str) -> bool:
    """The latest MARKETING consent is an opt-in (a UTILITY opt-in is never enough)."""
    cursor.execute(
        "select status from public.customer_messaging_consents where customer_id = %s "
        "and tenant_id = app.current_tenant_id() and category = 'MARKETING' "
        "order by recorded_at desc, (status = 'opted_out') desc, id limit 1", (customer_id,))
    found = cursor.fetchone()
    return bool(found and found[0] == "opted_in")


def _rebook_stop_reason(cursor: Any, row: dict[str, Any], ctx: dict[str, Any],
                        now: datetime) -> str | None:
    """Rebook-only conditions, re-read from the database."""
    cursor.execute("select is_active, attributes from public.booking_services "
                   "where id = %s and tenant_id = app.current_tenant_id()", (ctx["service_id"],))
    service = cursor.fetchone()
    if service is None or not service[0]:
        return "service_inactive"
    days = core.rebook_after_days(service[1])
    if days is None:
        return "no_rebook_interval"
    customer_id, service_id = str(ctx["customer_id"]), str(ctx["service_id"])
    if core.rebooked_later(cursor, str(row["booking_id"]), customer_id, service_id,
                           ctx["start_at"]):
        return "already_rebooked"
    if core.rebook_cap_hit(cursor, str(row["booking_id"]), customer_id, service_id, days, now):
        return "interval_cap"
    return None


def _stop_reason(cursor: Any, row: dict[str, Any], ctx: dict[str, Any] | None,
                 now: datetime) -> str | None:
    """Every condition that ends or skips this message, re-read (read-only; any cursor).

    Used before the claim AND by the dispatch guard under the conversation lock."""
    kind = row["kind"]
    if ctx is None:
        return "booking_cancelled"
    if not booking_core.bookings_enabled(ctx["configuration"]):
        return "bookings_off"
    if kind in core.POST_VISIT_KINDS and not plans.worker_allows_in(
            cursor, plans.BOOKING_ADVANCED, what="booking follow-up/rebook"):
        return plans.SKIP_REASON
    if not automations.load(cursor, core.automation_kind(kind))["enabled"]:
        return "automation_off"
    status = ctx["status"]
    if kind in core.POST_VISIT_KINDS:
        if status == "cancelled":
            return "booking_cancelled"
        if status != "completed":
            return "booking_changed"
    elif kind == "cancellation":
        if status != "cancelled":
            return "not_cancelled"
    else:
        if status == "cancelled":
            return "booking_cancelled"
        if status not in _ACTIVE_BOOKING:
            return "booking_closed"
        if kind != "reschedule" and status != "confirmed":
            return "not_confirmed"
        if ctx["start_at"] != row["anchor_start_at"]:
            return "rescheduled"
    if kind not in core.POST_VISIT_KINDS and now >= row["anchor_start_at"]:
        return "appointment_passed"
    if now > row["due_at"] + MAX_LATE[kind]:
        return "too_late"
    if ctx["identity_kind"] != "whatsapp":
        return "phone_only_contact"
    if automations.opted_out(cursor, str(ctx["customer_id"])):
        return "opted_out"
    if kind in core.REMINDER_KINDS and not _utility_opted_in(cursor, str(ctx["customer_id"])):
        return "no_consent"
    if kind in core.POST_VISIT_KINDS:
        if not _marketing_opted_in(cursor, str(ctx["customer_id"])):
            return "no_marketing_consent"
        if kind == "rebook":
            return _rebook_stop_reason(cursor, row, ctx, now)
    return None


def _conversation(cursor: Any, ctx: dict[str, Any]) -> tuple[str, str] | None:
    """(conversation id, channel id): the booking's own chat, else the customer's latest one,
    on a WhatsApp number that is still active."""
    base = ("select c.id, c.channel_id from public.conversations c "
            "join public.tenant_channels ch on ch.id = c.channel_id and ch.tenant_id = c.tenant_id "
            "  and ch.status = 'active' "
            "where c.tenant_id = app.current_tenant_id() and c.customer_id = %s ")
    if ctx["conversation_id"]:
        cursor.execute(base + "and c.id = %s", (ctx["customer_id"], ctx["conversation_id"]))
        found = cursor.fetchone()
        if found:
            return str(found[0]), str(found[1])
    cursor.execute(base + "order by c.updated_at desc, c.id limit 1", (ctx["customer_id"],))
    found = cursor.fetchone()
    return (str(found[0]), str(found[1])) if found else None


def _next_window_start(now: datetime, tz: ZoneInfo, window: tuple[int, int]) -> datetime:
    local = now.astimezone(tz)
    minutes = local.hour * 60 + local.minute
    day = local.date() if minutes < window[0] else local.date() + timedelta(days=1)
    return core._at(day, window[0], tz)  # noqa: SLF001 - shared helper


def _values(ctx: dict[str, Any], row: dict[str, Any], business: str) -> dict[str, str]:
    settings = booking_core.parse_settings(ctx["configuration"], ctx["timezone"])
    tz = settings.tzinfo
    instant = row["anchor_start_at"]
    hours = settings.cancellation_cutoff_hours
    return {
        "customer_name": automations.first_name(ctx["customer_name"]),
        "business_name": business,
        "service_name": str(ctx["service_name"] or "appointment")[:80],
        "staff_name": str(ctx["staff_name"] or "")[:60],
        "appointment_date": format_date(instant, tz),
        "appointment_time": format_time(instant, tz),
        "booking_reference": str(ctx["reference"]),
        "cancellation_cutoff": f"{hours} hour{'s' if hours != 1 else ''}",
    }


# --------------------------------------------------------------------------- settle
def _settle(cursor: Any, row: dict[str, Any], status: str, reason: str | None = None, *,
            claim: datetime | None = None, error_code: str | None = None) -> bool:
    """Settle one row (with ``claim`` only while that claim still owns it)."""
    if status == "skipped" and reason in STOP_REASONS:
        status = "stopped"
    fence = " and status = 'sending' and attempted_at = %s" if claim is not None else ""
    cursor.execute(
        "update public.booking_reminders set status = %s, reason = %s, error_code = %s, "
        "settled_at = now(), updated_at = now() where id = %s and tenant_id = "
        "app.current_tenant_id()" + fence,
        (status, reason, (error_code or None) and str(error_code)[:60], row["id"],
         *((claim,) if claim is not None else ())))
    if cursor.rowcount == 0:
        return False
    automations.record_event(cursor, core.automation_kind(row["kind"]), status,
                             subject_id=str(row["id"]), reason=reason,
                             detail={"booking_id": str(row["booking_id"]),
                                     **({"error_code": str(error_code)[:60]} if error_code else {})})
    event = {"sent": "reminder_sent", "skipped": "reminder_skipped", "stopped": "reminder_stopped"
             }.get(status, "reminder_failed")
    core.booking_event(cursor, str(row["booking_id"]), event,
                       {"kind": row["kind"], "outcome": status,
                        **({"reason": reason} if reason else {})})
    return True


def _release(cursor: Any, row_id: str, claim: datetime, *, due: datetime | None = None) -> None:
    cursor.execute(
        "update public.booking_reminders set status = 'scheduled', attempted_at = null, "
        "message_id = null, due_at = coalesce(%s, due_at), updated_at = now() where id = %s "
        "and tenant_id = app.current_tenant_id() and status = 'sending' and attempted_at = %s",
        (due, row_id, claim))


def _owns_claim(cursor: Any, row_id: str, message_id: str, claim: datetime) -> bool:
    cursor.execute("select status, message_id, attempted_at from public.booking_reminders "
                   "where id = %s and tenant_id = app.current_tenant_id() for update", (row_id,))
    found = cursor.fetchone()
    return bool(found and found[0] == "sending" and str(found[1]) == message_id
                and found[2] == claim)


def expire_stuck(cursor: Any) -> None:
    """A claim older than STUCK_CLAIM_MINUTES: decide from the message row, never resend."""
    cursor.execute(
        _SELECT + " where r.tenant_id = app.current_tenant_id() and r.recipient_type = 'customer' "
        "and r.status = 'sending' "
        "and r.attempted_at < now() - make_interval(mins => %s) for update skip locked",
        (STUCK_CLAIM_MINUTES,))
    for values in cursor.fetchall():
        row = dict(zip(_COLUMNS, values, strict=True))
        if row["message_id"] is None:
            abandon_orphans(cursor, "booking_reminder", "reminder_id", str(row["id"]))
            cursor.execute("update public.booking_reminders set status = 'scheduled', "
                           "attempted_at = null, updated_at = now() where id = %s "
                           "and tenant_id = app.current_tenant_id()", (row["id"],))
            automations.record_event(cursor, core.automation_kind(row["kind"]), "claim_released",
                                     subject_id=str(row["id"]))
            continue
        cursor.execute("select provider_message_id, delivery_status from public.messages "
                       "where id = %s and tenant_id = app.current_tenant_id()", (row["message_id"],))
        message = cursor.fetchone()
        if message and message[0]:
            _settle(cursor, row, "sent")
        elif message and message[1] == "failed":
            _settle(cursor, row, "failed", "not_delivered")
        else:
            _settle(cursor, row, "unknown")


# --------------------------------------------------------------------------- sending
def send_batch(settings: Settings, tenant_id: str, *, send_text: Callable[..., str],
               send_template: Callable[..., str], send_buttons: Callable[..., str],
               dispatch: Callable[..., Any], limit: int | None = None) -> list[Result]:
    """Up to ``limit`` (default ``BATCH``) due booking messages for this tenant (stops at the
    first idle)."""
    results: list[Result] = []
    for _ in range(BATCH if limit is None else max(0, limit)):
        try:
            result = send_next(settings, tenant_id, send_text=send_text,
                               send_template=send_template, send_buttons=send_buttons,
                               dispatch=dispatch)
        except Exception as error:  # noqa: BLE001
            if core._schema_missing(error):  # noqa: SLF001 - before 0060: nothing to send
                break
            raise
        results.append(result)
        if result.outcome in ("idle", "error"):
            break
    return results


def send_next(settings: Settings, tenant_id: str, *, send_text: Callable[..., str],
              send_template: Callable[..., str], send_buttons: Callable[..., str],
              dispatch: Callable[..., Any]) -> Result:
    """Handle at most ONE due booking message for this tenant."""
    from . import customers  # noqa: PLC0415

    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        now = db_now(cursor)
        expire_stuck(cursor)
        cursor.execute(_SELECT + " where r.tenant_id = app.current_tenant_id() "
                       "and r.recipient_type = 'customer' "
                       "and r.status = 'scheduled' and r.due_at <= now() "
                       "order by r.due_at, r.id limit 1 for update of r skip locked")
        values = cursor.fetchone()
        if values is None:
            return Result(None, "idle")
        row = dict(zip(_COLUMNS, values, strict=True))
        reminder_id, kind = str(row["id"]), row["kind"]
        akind = core.automation_kind(kind)
        ctx = _context(cursor, str(row["booking_id"]))
        reason = _stop_reason(cursor, row, ctx, now)
        target = None
        if reason is None:
            target = _conversation(cursor, ctx)  # type: ignore[arg-type]
            if target is None:
                reason = "no_conversation"
        if reason is None and kind in core.WINDOWED_KINDS:
            booking_settings = booking_core.parse_settings(ctx["configuration"], ctx["timezone"])
            tz, window = booking_settings.tzinfo, booking_settings.send_window
            if not core.in_window(now, tz, window):
                wake = _next_window_start(now, tz, window)
                if (kind in core.REMINDER_KINDS
                        and wake > row["anchor_start_at"] - core.MIN_BEFORE_START):
                    reason = "outside_send_window"
                else:
                    if kind in core.POST_VISIT_KINDS:
                        automations.record_event(cursor, akind, "deferred", subject_id=reminder_id,
                                                 reason="outside_send_window",
                                                 detail={"booking_id": str(row["booking_id"]),
                                                         "due_at": wake.isoformat()})
                    cursor.execute("update public.booking_reminders set due_at = %s, "
                                   "updated_at = now() where id = %s and tenant_id = "
                                   "app.current_tenant_id()", (wake, reminder_id))
                    return Result(reminder_id, "waiting", "outside_send_window")
        template = None
        mode = "text"
        ask_reminder = False
        if reason is None:
            conversation_id, channel_id = target  # type: ignore[misc]
            # Marketing messages (follow-up, rebook) are never free-form: always the template.
            if (kind not in core.POST_VISIT_KINDS
                    and automations.window_open(cursor, str(ctx["customer_id"]), channel_id)):
                if kind == "confirmation" and not _utility_opted_in(cursor, str(ctx["customer_id"])):
                    enabled = {k for k in core.REMINDER_KINDS
                               if automations.load(cursor, core.automation_kind(k))["enabled"]}
                    ask_reminder = bool(enabled)
                mode = "buttons" if ask_reminder else "text"
            else:
                mode = "template"
                automation = automations.load(cursor, akind)
                template, reason = automations.assigned_template(settings, tenant_id, automation,
                                                                 channel_id)
                if template is not None:
                    consent = templates.consent_state(settings, tenant_id, str(ctx["customer_id"]))
                    if templates.send_blocker(template, conversation_channel_id=channel_id,
                                              consent=consent):
                        reason = "no_consent"
        if reason is not None:
            _settle(cursor, row, "skipped", reason)
            if reason != "template_unavailable":
                return Result(reminder_id, "stopped" if reason in STOP_REASONS else "skipped",
                              reason)
        else:
            cursor.execute(
                "update public.booking_reminders set status = 'sending', attempted_at = now(), "
                "wa_number_snapshot = %s, template_id = %s, updated_at = now() where id = %s "
                "and tenant_id = app.current_tenant_id() returning attempted_at",
                (str(ctx["wa_id"])[:64], str(template["id"]) if template else None, reminder_id))
            claim = cursor.fetchone()[0]
            cursor.execute("select phone_number_id, credentials_ref from public.tenant_channels "
                           "where id = %s and tenant_id = app.current_tenant_id()", (channel_id,))
            channel = cursor.fetchone()
    if reason == "template_unavailable":
        automations.flag_attention(
            settings, tenant_id, akind,
            f"A {KIND_LABELS[kind].lower()} was not sent: no approved template is assigned "
            "(or Meta no longer approves it)." if kind in core.POST_VISIT_KINDS else
            f"A {KIND_LABELS[kind].lower()} was not sent: the customer's 24-hour window had closed "
            "and no approved template is assigned (or Meta no longer approves it).")
        return Result(reminder_id, "skipped", reason)

    wa_id = str(ctx["wa_id"])
    try:
        if not wa_id or channel is None:
            raise ServiceError("no_number", 409)
        values_all = _values(ctx, row, automations.business_name(settings, tenant_id))
        buttons = remind_button(str(row["booking_id"])) if mode == "buttons" else None
        if mode == "template":
            needed = set(templates.placeholders(template.get("header_text"))
                         + templates.placeholders(template["body_text"]))
            values = {k: v for k, v in values_all.items() if k in needed}
            preview = templates.render_preview(template, values)
            body = "\n".join(p for p in (preview["header"], preview["body"], preview["footer"]) if p)
            message_type = "template"
            extra = {"template": {"id": str(template["id"]), "name": template["name"],
                                  "language": template["language"], "values": values}}
        else:
            values = values_all
            body = message_text(kind, values_all, ask_reminder=ask_reminder)
            message_type = "interactive" if buttons else "text"
            extra = {"buttons": [b["id"] for b in buttons]} if buttons else {}
        message = customers.save_message(
            settings, tenant_id, channel_id, conversation_id, direction="outbound",
            sender_type="system", message_type=message_type, body_text=body,
            payload={"kind": "booking_reminder", "reminder_id": reminder_id,
                     "booking_id": str(row["booking_id"]), "reminder_kind": kind, **extra})
        message_id = str(message["id"])
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute("update public.booking_reminders set message_id = %s where id = %s "
                           "and tenant_id = app.current_tenant_id() and status = 'sending' "
                           "and message_id is null and attempted_at = %s",
                           (message_id, reminder_id, claim))
            linked = cursor.rowcount == 1
            if not linked:
                abandon_message(cursor, message_id)
        if not linked:
            return Result(reminder_id, "stopped", CLAIM_LOST)
    except Exception as error:  # noqa: BLE001 - nothing was sent: a definite outcome
        logger.error("Booking message preparation failed tenant=%s id=%s error=%s", tenant_id,
                     reminder_id, type(error).__name__)
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            _settle(cursor, row, "failed", "prepare_failed", claim=claim)
        return Result(reminder_id, "failed", "prepare_failed")

    def guard(cursor: Any) -> str | None:
        if not _owns_claim(cursor, reminder_id, message_id, claim):
            return CLAIM_LOST
        reason = _stop_reason(cursor, row, _context(cursor, str(row["booking_id"])), db_now(cursor))
        if reason is None and template is not None:
            reason = template_guard(cursor, str(template["id"]))
        if reason is None and mode != "template" and not automations.window_open(
                cursor, str(ctx["customer_id"]), channel_id):
            reason = WINDOW_CLOSED      # the window closed since the claim: retry with a template
        return reason

    phone_number_id, credentials_ref = channel
    common = {"phone_number_id": str(phone_number_id), "tenant_id": tenant_id,
              "credentials_ref": credentials_ref, "recipient": wa_id}

    def send() -> str:
        if mode == "template":
            return send_template(settings, template=template, values=values, **common)
        if buttons:
            return send_buttons(settings, body=body, buttons=buttons, **common)
        return send_text(settings, text=body, **common)

    try:
        outcome = dispatch(settings, tenant_id=tenant_id, conversation_id=conversation_id,
                           message_row_id=message_id, sender_type="system", notice=True,
                           send=send, guard=guard)
    except Exception as error:  # noqa: BLE001
        wamid = getattr(error, "sent_wamid", None)
        busy = isinstance(error, ServiceError) and error.status == 409 and not wamid
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            if busy:
                cursor.execute("update public.messages set error_code = 'automation_retry' "
                               "where id = %s and tenant_id = app.current_tenant_id() "
                               "and provider_message_id is null", (message_id,))
                _release(cursor, reminder_id, claim)
                return Result(reminder_id, "waiting", "busy")
            _settle(cursor, row, "sent" if wamid else "unknown", claim=claim)
        return Result(reminder_id, "sent" if wamid else "unknown")
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        if outcome.kind == "sent":
            _settle(cursor, row, "sent", claim=claim)
            return Result(reminder_id, "sent")
        if outcome.kind == "blocked":
            reason = outcome.error_message or "blocked"
            if reason == CLAIM_LOST:
                return Result(reminder_id, "stopped", CLAIM_LOST)
            if reason == WINDOW_CLOSED:
                _release(cursor, reminder_id, claim)
                return Result(reminder_id, "waiting", WINDOW_CLOSED)
            _settle(cursor, row, "skipped", reason, claim=claim)
            return Result(reminder_id, "stopped" if reason in STOP_REASONS else "skipped", reason)
        if outcome.kind == "failed":
            _settle(cursor, row, "failed", "not_delivered", claim=claim,
                    error_code=outcome.error_code)
            return Result(reminder_id, "failed", outcome.error_code)
        _settle(cursor, row, "unknown", claim=claim)
        return Result(reminder_id, "unknown")


# --------------------------------------------------------------------------- "Remind me" tap
def handle_remind_tap(settings: Settings, tenant_id: str, *, customer_id: str, booking_id: str,
                      evidence_message_id: str) -> str:
    """The customer tapped "Remind me" on a booking confirmation: record their UTILITY opt-in
    with the tap's WhatsApp message id as evidence (D-3). Returns the reply text. A foreign or
    unknown booking, an opted-out customer and a repeated tap change nothing."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute("select b.reference, cu.identity_kind from public.bookings b "
                       "join public.customers cu on cu.id = b.customer_id and cu.tenant_id = b.tenant_id "
                       "where b.id = %s and b.customer_id = %s and b.tenant_id = app.current_tenant_id()",
                       (booking_id, customer_id))
        found = cursor.fetchone()
        if found is None or found[1] != "whatsapp":
            return "Sorry, we couldn't find that booking, so nothing was changed."
        if automations.opted_out(cursor, customer_id):
            return ("You're unsubscribed from our messages, so we can't send reminders. "
                    "Reply START if you'd like messages from us again.")
        if _utility_opted_in(cursor, customer_id):
            return "You're all set: we'll remind you before your appointment."
        source = f"Tapped \"Remind me\" on booking {found[0]} (WhatsApp message {evidence_message_id})"
        cursor.execute(
            "insert into public.customer_messaging_consents (tenant_id, customer_id, category, "
            "status, source, recorded_by) values (app.current_tenant_id(), %s, 'UTILITY', "
            "'opted_in', %s, null)", (customer_id, source[:300]))
        automations.record_event(cursor, "booking_confirmation", "reminder_opt_in",
                                 subject_id=booking_id,
                                 detail={"evidence_message_id": evidence_message_id[:200]})
    return ("Done. We'll remind you before your appointment. Reply STOP at any time to stop "
            "messages from us.")


# --------------------------------------------------------------------------- dashboard reads
def for_booking(cursor: Any, booking_id: str) -> list[dict[str, Any]]:
    """Every message row of one booking (booking detail), newest first. Empty before 0060."""
    cursor.execute("savepoint booking_messages_read")
    try:
        cursor.execute(
            "select kind, status, reason, due_at, settled_at, anchor_start_at, error_code "
            "from public.booking_reminders where tenant_id = app.current_tenant_id() "
            "and recipient_type = 'customer' and booking_id = %s order by due_at desc, kind",
            (booking_id,))
        rows = cursor.fetchall()
    except Exception as error:  # noqa: BLE001
        cursor.execute("rollback to savepoint booking_messages_read")
        if core._schema_missing(error):  # noqa: SLF001
            return []
        raise
    cursor.execute("release savepoint booking_messages_read")
    keys = ("kind", "status", "reason", "due_at", "settled_at", "anchor_start_at", "error_code")
    return [dict(zip(keys, r, strict=True)) for r in rows]


def recent(cursor: Any, limit: int = 30) -> list[dict[str, Any]]:
    """The latest booking messages for the Automations page (first names and masked numbers)."""
    cursor.execute(
        "select r.kind, r.status, r.reason, r.due_at, r.settled_at, b.reference, cu.name "
        "from public.booking_reminders r "
        "join public.bookings b on b.id = r.booking_id and b.tenant_id = r.tenant_id "
        "join public.customers cu on cu.id = r.customer_id and cu.tenant_id = r.tenant_id "
        "where r.tenant_id = app.current_tenant_id() and r.recipient_type = 'customer' "
        "order by coalesce(r.settled_at, r.due_at) desc, r.id limit %s", (limit,))
    keys = ("kind", "status", "reason", "due_at", "settled_at", "reference", "customer_name")
    return [dict(zip(keys, r, strict=True)) for r in cursor.fetchall()]


def counts(cursor: Any) -> dict[str, int]:
    cursor.execute("select status, count(*) from public.booking_reminders "
                   "where tenant_id = app.current_tenant_id() and recipient_type = 'customer' "
                   "group by status")
    return {str(s): int(n) for s, n in cursor.fetchall()}

