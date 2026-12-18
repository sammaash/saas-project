"""Quotation follow-ups (0057): one free-form reminder inside the 24-hour window, and an
optional second one later with an approved template.

Lifecycle of each step row: scheduled -> sending -> sent | failed | unknown, or
scheduled -> skipped (this step only) | stopped (the whole sequence ends).

* ``schedule`` runs once a WhatsApp quotation and its PDF were delivered. One row per
  (quotation, step): a replayed webhook schedules nothing new.
* ``send_next`` (the pump) handles at most one due step per tenant per pass. Everything is
  re-checked when the step comes due (nothing is trusted from scheduling time), the step is
  claimed, and the send goes through the existing dispatch boundary with a ``guard`` that
  re-reads the stop conditions under the conversation lock just before the provider call.
* Stopping needs no hook anywhere else: a reply, an order, a cancellation, expiry, a newer
  quotation, an opt-out or a staff takeover is seen when the step comes due (and again by
  the guard).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone  # noqa: F401
from typing import Any, Callable

from saas import plans
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import automations
from . import broadcasts
from . import message_templates as templates
from .validation import ServiceError

logger = logging.getLogger(__name__)

KIND = "quotation_followup"
STUCK_CLAIM_MINUTES = 10
#: Reasons that end the whole sequence (the other step is stopped too).
STOP_REASONS = frozenset({"quotation_cancelled", "quotation_expired", "converted", "superseded",
                          "customer_replied", "opted_out", "staff_handling"})
STATUS_LABELS = {"scheduled": "Scheduled", "sending": "Sending", "sent": "Sent",
                 "skipped": "Skipped", "stopped": "Stopped", "failed": "Failed",
                 "unknown": "Outcome unknown"}

#: Inbound taps that answer our own questions do not count as the customer replying.
_REPLY_SQL = """
    select exists (
      select 1 from public.messages m
      join public.conversations c on c.id = m.conversation_id and c.tenant_id = m.tenant_id
      where m.tenant_id = app.current_tenant_id() and m.direction = 'inbound'
        and c.customer_id = %s and c.channel_id = %s and m.created_at > %s
        and (m.payload ->> 'imported_from') is distinct from 'history'
        and not (m.message_type = 'interactive'
                 and coalesce(m.payload ->> 'action_id', '') ~ '^(consent|restock|booking)\\.'))
"""


@dataclass(frozen=True)
class Result:
    followup_id: str | None
    outcome: str  # idle | sent | skipped | stopped | failed | unknown | waiting | error
    reason: str | None = None


def step_text(first_name: str, quotation_number: str) -> str:
    return (f"Hi {first_name}, just checking whether you had a chance to review quotation "
            f"{quotation_number}. Would you like us to clarify anything or help you proceed?")


# --------------------------------------------------------------------------- scheduling
def schedule(settings: Settings, tenant_id: str, *, quotation_id: str, conversation_id: str,
             customer_id: str, channel_id: str) -> int:
    """Schedule the follow-ups for a delivered WhatsApp quotation. Returns rows created.

    Never raises: the quotation has already been delivered. A database without 0057 or a
    tenant that has not switched the automation on schedules nothing, and neither does a
    server whose automation sender is off (no backlog that would all fire when it is enabled).
    """
    if not (settings.messaging_automations_enabled and settings.whatsapp_send_enabled):
        return 0
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            automation = automations.load(cursor, KIND)
            if not automation["enabled"]:
                return 0
            steps = [(1, automation["first_delay_minutes"])]
            if automation["second_enabled"]:
                steps.append((2, automation["second_delay_minutes"]))
            created = 0
            for step, minutes in steps:
                cursor.execute(
                    "insert into public.quotation_followups (tenant_id, quotation_id, "
                    "conversation_id, customer_id, channel_id, step, anchor_at, due_at) "
                    "values (app.current_tenant_id(), %s, %s, %s, %s, %s, now(), "
                    "now() + make_interval(mins => %s)) "
                    "on conflict (tenant_id, quotation_id, step) do nothing returning id",
                    (quotation_id, conversation_id, customer_id, channel_id, step, minutes))
                row = cursor.fetchone()
                if row:
                    created += 1
                    automations.record_event(cursor, KIND, "scheduled", subject_id=str(row[0]),
                                             detail={"step": step, "quotation_id": quotation_id,
                                                     "delay_minutes": minutes})
            return created
    except Exception as error:  # noqa: BLE001 - never break the quotation turn
        if not automations._schema_missing(error):  # noqa: SLF001
            logger.error("Quotation follow-up scheduling failed tenant=%s error=%s", tenant_id,
                         type(error).__name__)
        return 0


# --------------------------------------------------------------------------- checks
def db_now(cursor: Any) -> datetime:
    """The database clock: every eligibility decision uses it, never the app server's."""
    cursor.execute("select now()")
    return cursor.fetchone()[0]


def _stop_reason(cursor: Any, row: dict[str, Any], today: date, *,
                 conversation_id: str) -> str | None:
    """Re-read every condition that ends or skips this step (read-only; any cursor).

    Used before the claim AND by the dispatch guard under the conversation lock.
    """
    if not plans.worker_allows_in(cursor, plans.AUTOMATIONS, what="quotation follow-up"):
        return plans.SKIP_REASON
    if not automations.load(cursor, KIND)["enabled"]:
        return "automation_off"
    cursor.execute(
        "select q.status, q.expiry_date, q.created_at, coalesce(q.customer_wa_id, cu.wa_id) "
        "from public.quotations q join public.customers cu "
        "  on cu.id = %s and cu.tenant_id = q.tenant_id "
        "where q.id = %s and q.tenant_id = app.current_tenant_id()",
        (row["customer_id"], row["quotation_id"]))
    quotation = cursor.fetchone()
    if quotation is None or quotation[0] != "issued":
        return "quotation_cancelled"
    if quotation[1] < today:
        return "quotation_expired"
    created_at, wa_id = quotation[2], quotation[3]
    cursor.execute(
        "select exists (select 1 from public.orders o where o.tenant_id = app.current_tenant_id() "
        "  and o.whatsapp_wa_id = %s and o.created_at > %s "
        "  and o.status not in ('draft', 'cancelled'))", (wa_id, created_at))
    if cursor.fetchone()[0]:
        return "converted"
    cursor.execute(
        "select exists (select 1 from public.quotations q2 where q2.tenant_id = "
        "  app.current_tenant_id() and q2.customer_wa_id = %s and q2.id <> %s "
        "  and q2.created_at > %s and q2.status = 'issued')",
        (wa_id, row["quotation_id"], created_at))
    if cursor.fetchone()[0]:
        return "superseded"
    cursor.execute(_REPLY_SQL, (row["customer_id"], row["channel_id"], row["anchor_at"]))
    if cursor.fetchone()[0]:
        return "customer_replied"
    if automations.opted_out(cursor, str(row["customer_id"])):
        return "opted_out"
    cursor.execute("select ai_mode from public.conversations where id = %s "
                   "and tenant_id = app.current_tenant_id()", (conversation_id,))
    mode = cursor.fetchone()
    if mode is None or mode[0] != "ai_active":
        return "staff_handling"
    if row["step"] == 1 and not automations.window_open(
            cursor, str(row["customer_id"]), str(row["channel_id"])):
        return "window_closed"
    return None


def template_guard(cursor: Any, template_id: str) -> str | None:
    """Under the dispatch lock: is the template still approved by Meta?"""
    cursor.execute("select status, meta_status from public.whatsapp_templates where id = %s "
                   "and tenant_id = app.current_tenant_id()", (template_id,))
    found = cursor.fetchone()
    if found is None or found[0] != "approved" or found[1] not in templates.SENDABLE_META:
        return "template_unavailable"
    return None


def _target_conversation(cursor: Any, row: dict[str, Any]) -> str:
    """Step 1 stays in its conversation; step 2 goes to the customer's open one if any."""
    if row["step"] == 1:
        return str(row["conversation_id"])
    cursor.execute(
        "select id from public.conversations where tenant_id = app.current_tenant_id() "
        "and customer_id = %s and channel_id = %s and status = 'open' "
        "order by updated_at desc limit 1", (row["customer_id"], row["channel_id"]))
    found = cursor.fetchone()
    return str(found[0]) if found else str(row["conversation_id"])


_ROW_COLUMNS = ("id", "quotation_id", "conversation_id", "customer_id", "channel_id", "step",
                "status", "anchor_at", "due_at", "message_id")
_ROW_SELECT = "select " + ", ".join(_ROW_COLUMNS) + " from public.quotation_followups"


def _settle(cursor: Any, row: dict[str, Any], status: str, reason: str | None = None,
            detail: dict[str, Any] | None = None, *, claim: datetime | None = None) -> bool:
    """Settle a step. With ``claim`` only while that claim still owns it (see send_next)."""
    if status == "skipped" and reason in STOP_REASONS:
        status = "stopped"
    fence = " and status = 'sending' and attempted_at = %s" if claim is not None else ""
    cursor.execute(
        "update public.quotation_followups set status = %s, reason = %s, settled_at = now(), "
        "updated_at = now() where id = %s and tenant_id = app.current_tenant_id()" + fence,
        (status, reason, row["id"], *((claim,) if claim is not None else ())))
    if cursor.rowcount == 0:
        return False   # a stale worker: the claim was released and is no longer ours
    automations.record_event(cursor, KIND, status, subject_id=str(row["id"]), reason=reason,
                             detail={"step": row["step"], **(detail or {})})
    if status == "stopped":
        cursor.execute(
            "update public.quotation_followups set status = 'stopped', reason = 'sequence_stopped', "
            "settled_at = now(), updated_at = now() where tenant_id = app.current_tenant_id() "
            "and quotation_id = %s and id <> %s and status = 'scheduled' returning id",
            (row["quotation_id"], row["id"]))
        for (other,) in cursor.fetchall():
            automations.record_event(cursor, KIND, "stopped", subject_id=str(other),
                                     reason="sequence_stopped")
    return True


def abandon_orphans(cursor: Any, kind: str, key: str, subject_id: str) -> int:
    """Mark outbound rows saved for an automated message that never reached dispatch."""
    cursor.execute(
        "update public.messages set delivery_status = 'failed', error_code = 'automation_abandoned', "
        "updated_at = now() where tenant_id = app.current_tenant_id() and direction = 'outbound' "
        "and provider_message_id is null and payload ->> 'kind' = %s and payload ->> %s = %s "
        "and coalesce(error_code, '') <> 'automation_abandoned'", (kind, key, subject_id))
    return cursor.rowcount


CLAIM_LOST = "claim_lost"
WINDOW_OPEN = "window_open"


def window_closes(cursor: Any, row: dict[str, Any]) -> datetime | None:
    """When the customer's 24-hour window closes, if it is open now (database clock).

    The window counts from the customer's latest message to this number: a consent or
    restock tap reopens it without stopping the sequence. None when it is closed."""
    last = automations.last_inbound_at(cursor, str(row["customer_id"]), str(row["channel_id"]))
    if last is None:
        return None
    cursor.execute("select case when now() < %s + interval '24 hours' "
                   "then %s + interval '24 hours 1 minute' end", (last, last))
    return cursor.fetchone()[0]


def abandon_message(cursor: Any, message_id: str) -> None:
    """Mark one outbound row that will never be dispatched (its claim was lost)."""
    cursor.execute(
        "update public.messages set delivery_status = 'failed', error_code = 'automation_abandoned', "
        "updated_at = now() where id = %s and tenant_id = app.current_tenant_id() "
        "and provider_message_id is null", (message_id,))


def owns_claim(cursor: Any, table: str, row_id: str, message_id: str, claim: datetime) -> bool:
    """Under the dispatch lock: lock the automation row and check this worker still owns it."""
    assert table in ("quotation_followups", "restock_subscriptions")
    cursor.execute(f"select status, message_id, attempted_at from public.{table} "  # noqa: S608
                   "where id = %s and tenant_id = app.current_tenant_id() for update", (row_id,))
    found = cursor.fetchone()
    return bool(found and found[0] == "sending" and str(found[1]) == message_id
                and found[2] == claim)


def expire_stuck(cursor: Any) -> None:
    """A claim older than STUCK_CLAIM_MINUTES: decide from the message row, never resend.

    Linked message (dispatch may have started; the provider call runs inside the locked
    dispatch transaction, so a crash leaves no trace): settled from the message row, and
    ``unknown`` when it has neither a wamid nor a failure. An unknown automated message is
    never resent, the same rule the platform applies to every free-form reply.
    """
    cursor.execute(
        _ROW_SELECT + " where tenant_id = app.current_tenant_id() and status = 'sending' "
        "and attempted_at < now() - make_interval(mins => %s) for update skip locked",
        (STUCK_CLAIM_MINUTES,))
    for values in cursor.fetchall():
        row = dict(zip(_ROW_COLUMNS, values, strict=True))
        if row["message_id"] is None:
            # Not linked, so dispatch never started (it runs only after the link commits).
            # An outbound row saved just before a crash is marked abandoned, not left looking
            # like an unsent reply; then the step is released for a fresh attempt.
            abandon_orphans(cursor, "quotation_followup", "followup_id", str(row["id"]))
            cursor.execute("update public.quotation_followups set status = 'scheduled', "
                           "attempted_at = null, updated_at = now() where id = %s "
                           "and tenant_id = app.current_tenant_id()", (row["id"],))
            automations.record_event(cursor, KIND, "claim_released", subject_id=str(row["id"]))
            continue
        cursor.execute("select provider_message_id, delivery_status from public.messages "
                       "where id = %s and tenant_id = app.current_tenant_id()",
                       (row["message_id"],))
        message = cursor.fetchone()
        if message and message[0]:
            _settle(cursor, row, "sent")
        elif message and message[1] == "failed":
            _settle(cursor, row, "failed", "not_delivered")
        else:
            _settle(cursor, row, "unknown")


def _next_morning(settings: Settings, tenant_id: str, now: datetime) -> datetime:
    zone = broadcasts.tenant_zone(settings, tenant_id)
    local = now.astimezone(zone)
    morning = local.replace(hour=broadcasts.QUIET_END_HOUR, minute=0, second=0, microsecond=0)
    if local.hour >= broadcasts.QUIET_END_HOUR:
        morning += timedelta(days=1)
    return morning.astimezone(timezone.utc)


# --------------------------------------------------------------------------- sending
def send_next(settings: Settings, tenant_id: str, *, send_text: Callable[..., str],
              send_template: Callable[..., str], dispatch: Callable[..., Any],
              now: datetime | None = None) -> Result:
    """Handle at most ONE due follow-up step for this tenant."""
    from . import customers  # noqa: PLC0415

    zone = broadcasts.tenant_zone(settings, tenant_id)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        # ``now`` is injectable for tests only; production always uses the database clock.
        clock = db_now(cursor)
        today = clock.astimezone(zone).date()   # quotation expiry: always the DB date
        now = now or clock
        quiet = broadcasts.in_quiet_hours(now, zone)
        expire_stuck(cursor)
        # One step of a quotation at a time: a step is claimable only when no earlier step of
        # the same quotation is still scheduled or sending. A concurrent worker that skips the
        # locked step 1 therefore cannot claim step 2 (step 1 is still 'scheduled' to it, and
        # 'sending' after the claim commits).
        cursor.execute(_ROW_SELECT + " f where f.tenant_id = app.current_tenant_id() "
                       "and f.status = 'scheduled' and f.due_at <= now() "
                       "and not exists (select 1 from public.quotation_followups e "
                       "  where e.tenant_id = f.tenant_id and e.quotation_id = f.quotation_id "
                       "  and e.step < f.step and e.status in ('scheduled', 'sending')) "
                       "order by f.due_at, f.step limit 1 for update of f skip locked")
        values = cursor.fetchone()
        if values is None:
            return Result(None, "idle")
        row = dict(zip(_ROW_COLUMNS, values, strict=True))
        followup_id = str(row["id"])
        conversation_id = _target_conversation(cursor, row)
        reason = _stop_reason(cursor, row, today, conversation_id=conversation_id)
        template = None
        if reason is None and row["step"] == 2:
            automation = automations.load(cursor, KIND)
            if not automation["second_enabled"]:
                reason = "automation_off"
            else:
                template, reason = automations.assigned_template(
                    settings, tenant_id, automation, str(row["channel_id"]))
                if template is not None:
                    consent = templates.consent_state(settings, tenant_id, str(row["customer_id"]))
                    if templates.send_blocker(template, conversation_channel_id=str(
                            row["channel_id"]), consent=consent):
                        reason = "no_consent"
        if reason is None and row["step"] == 2:
            # Step 2 is the after-the-window reminder: wait until the window has closed
            # (checked again under the dispatch lock, see guard).
            closes = window_closes(cursor, row)
            if closes is not None:
                cursor.execute("update public.quotation_followups set due_at = %s, "
                               "updated_at = now() where id = %s and tenant_id = "
                               "app.current_tenant_id()", (closes, followup_id))
                return Result(followup_id, "waiting", WINDOW_OPEN)
        if reason is None and quiet:
            wake = _next_morning(settings, tenant_id, now)
            if row["step"] == 1:
                last = automations.last_inbound_at(cursor, str(row["customer_id"]),
                                                   str(row["channel_id"]))
                closes = last + timedelta(hours=24, minutes=-automations.WINDOW_MARGIN_MINUTES)
                if wake >= closes:
                    reason = "window_closed"
            if reason is None:
                cursor.execute("update public.quotation_followups set due_at = %s, "
                               "updated_at = now() where id = %s and tenant_id = "
                               "app.current_tenant_id()", (wake, followup_id))
                return Result(followup_id, "waiting", "quiet_hours")
        if reason is not None:
            _settle(cursor, row, "skipped", reason)
            attention_needed = reason == "template_unavailable"
            if not attention_needed:
                return Result(followup_id, "stopped" if reason in STOP_REASONS else "skipped",
                              reason)
        else:
            # The claim's attempted_at is its fencing token: every later write (link, guard,
            # settle) requires it, so a worker whose stuck claim was released and taken over
            # by another worker can no longer link, send or settle.
            cursor.execute("update public.quotation_followups set status = 'sending', "
                           "attempted_at = now(), updated_at = now() where id = %s "
                           "and tenant_id = app.current_tenant_id() returning attempted_at",
                           (followup_id,))
            claim = cursor.fetchone()[0]
            cursor.execute(
                "select q.quotation_number, q.customer_name, q.total, q.currency, q.expiry_date, "
                "cu.name, cu.wa_id from public.quotations q join public.customers cu on "
                "cu.id = %s and cu.tenant_id = q.tenant_id where q.id = %s "
                "and q.tenant_id = app.current_tenant_id()",
                (row["customer_id"], row["quotation_id"]))
            q = cursor.fetchone()
            cursor.execute("select phone_number_id, credentials_ref from public.tenant_channels "
                           "where id = %s and tenant_id = app.current_tenant_id()",
                           (row["channel_id"],))
            channel = cursor.fetchone()
    if reason == "template_unavailable":
        automations.flag_attention(settings, tenant_id, KIND,
                                   "A second quotation follow-up was skipped: the assigned template "
                                   "is missing or no longer approved by Meta.")
        return Result(followup_id, "skipped", reason)

    number, quoted_name, total, currency, expiry, customer_name, wa_id = q
    name = automations.first_name(customer_name or quoted_name)
    try:
        if not wa_id or channel is None:
            raise ServiceError("no_number", 409)
        if row["step"] == 1:
            body = step_text(name, number)
            message_type, payload_extra = "text", {}
        else:
            values = {"customer_name": name, "quotation_number": str(number),
                      "business_name": automations.business_name(settings, tenant_id),
                      "quotation_total": f"{currency} {total:,.2f}",
                      "expiry_date": f"{expiry.day} {expiry:%B %Y}"}
            needed = set(templates.placeholders(template.get("header_text"))
                         + templates.placeholders(template["body_text"]))
            values = {k: v for k, v in values.items() if k in needed}
            preview = templates.render_preview(template, values)
            body = "\n".join(p for p in (preview["header"], preview["body"], preview["footer"]) if p)
            message_type = "template"
            payload_extra = {"template": {"id": str(template["id"]), "name": template["name"],
                                          "language": template["language"], "values": values}}
        message = customers.save_message(
            settings, tenant_id, str(row["channel_id"]), conversation_id, direction="outbound",
            sender_type="assistant", message_type=message_type, body_text=body,
            payload={"kind": "quotation_followup", "followup_id": followup_id,
                     "quotation_id": str(row["quotation_id"]), "step": row["step"],
                     **payload_extra})
        message_id = str(message["id"])
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute("update public.quotation_followups set message_id = %s where id = %s "
                           "and tenant_id = app.current_tenant_id() and status = 'sending' "
                           "and message_id is null and attempted_at = %s",
                           (message_id, followup_id, claim))
            linked = cursor.rowcount == 1
            if not linked:
                abandon_message(cursor, message_id)
        if not linked:
            return Result(followup_id, "stopped", CLAIM_LOST)
    except Exception as error:  # noqa: BLE001 - nothing was sent: a definite outcome
        reason = "no_number" if str(error) == "no_number" else "prepare_failed"
        logger.error("Quotation follow-up preparation failed tenant=%s id=%s error=%s",
                     tenant_id, followup_id, type(error).__name__)
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            _settle(cursor, row, "skipped" if reason == "no_number" else "failed", reason,
                    claim=claim)
        return Result(followup_id, "failed", reason)

    def guard(cursor: Any) -> str | None:
        # Still ours? Locked for the rest of the dispatch, so expire_stuck (skip locked)
        # cannot release or settle it while the provider call is in flight.
        if not owns_claim(cursor, "quotation_followups", followup_id, message_id, claim):
            return CLAIM_LOST
        # Fresh database date under the dispatch lock (the date may have rolled over).
        fresh_today = db_now(cursor).astimezone(zone).date()
        reason = _stop_reason(cursor, row, fresh_today, conversation_id=conversation_id)
        if reason is None and template is not None:
            reason = template_guard(cursor, str(template["id"]))
        if reason is None and row["step"] == 2 and window_closes(cursor, row) is not None:
            reason = WINDOW_OPEN      # a tap reopened the window since the claim: wait
        return reason

    phone_number_id, credentials_ref = channel
    if row["step"] == 1:
        def send() -> str:
            return send_text(settings, phone_number_id=str(phone_number_id), tenant_id=tenant_id,
                             credentials_ref=credentials_ref, recipient=wa_id, text=body)
    else:
        def send() -> str:
            return send_template(settings, phone_number_id=str(phone_number_id),
                                 tenant_id=tenant_id, credentials_ref=credentials_ref,
                                 recipient=wa_id, template=template, values=values)
    try:
        outcome = dispatch(settings, tenant_id=tenant_id, conversation_id=conversation_id,
                           message_row_id=message_id, sender_type="assistant", send=send,
                           guard=guard)
    except Exception as error:  # noqa: BLE001
        wamid = getattr(error, "sent_wamid", None)
        busy = isinstance(error, ServiceError) and error.status == 409 and not wamid
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            if busy:
                # Lock timeout before the send: nothing went out. Try again next pass.
                cursor.execute("update public.messages set error_code = 'automation_retry' "
                               "where id = %s and tenant_id = app.current_tenant_id() "
                               "and provider_message_id is null", (message_id,))
                cursor.execute("update public.quotation_followups set status = 'scheduled', "
                               "attempted_at = null, message_id = null, updated_at = now() "
                               "where id = %s and tenant_id = app.current_tenant_id() "
                               "and status = 'sending' and attempted_at = %s",
                               (followup_id, claim))
                return Result(followup_id, "waiting", "busy")
            _settle(cursor, row, "sent" if wamid else "unknown", claim=claim)
        return Result(followup_id, "sent" if wamid else "unknown")
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        if outcome.kind == "sent":
            _settle(cursor, row, "sent", claim=claim)
            return Result(followup_id, "sent")
        if outcome.kind == "blocked":
            reason = outcome.error_message or "blocked"
            if reason == CLAIM_LOST:
                return Result(followup_id, "stopped", CLAIM_LOST)   # another worker owns it
            if reason == WINDOW_OPEN:
                # Not sent; back to scheduled until the window has closed (still our claim).
                cursor.execute("update public.quotation_followups set status = 'scheduled', "
                               "attempted_at = null, message_id = null, due_at = %s, "
                               "updated_at = now() where id = %s and tenant_id = "
                               "app.current_tenant_id() and status = 'sending' "
                               "and attempted_at = %s",
                               (window_closes(cursor, row) or db_now(cursor), followup_id, claim))
                return Result(followup_id, "waiting", WINDOW_OPEN)
            _settle(cursor, row, "skipped", reason, claim=claim)
            return Result(followup_id, "stopped" if reason in STOP_REASONS else "skipped", reason)
        if outcome.kind == "suppressed":
            _settle(cursor, row, "stopped", "staff_handling", claim=claim)
            return Result(followup_id, "stopped", "staff_handling")
        if outcome.kind == "failed":
            _settle(cursor, row, "failed", "not_delivered",
                    {"error_code": outcome.error_code}, claim=claim)
            return Result(followup_id, "failed", outcome.error_code)
        _settle(cursor, row, "unknown", claim=claim)
        return Result(followup_id, "unknown")
