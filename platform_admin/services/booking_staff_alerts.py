"""Staff booking alerts and the daily schedule (Bookings Phase 3b, migration 0061): the sender.

Work rows are written by ``saas/booking_reminders.py`` (``on_created`` / ``on_moved``):

* ``booking_reminders`` rows with ``recipient_type = 'staff'`` and kind ``staff_new_booking``,
  one per recipient (the assigned specialist, plus anyone who asked for all bookings);
* ``booking_staff_digests``: one row per specialist per tenant-local day, due 07:30.

Staff numbers are not customers: there is no customer conversation and no 24-hour window, so
every staff message is the owner's assigned, Meta-approved UTILITY template
(``configuration.bookings.staff_alerts``), sent straight to the row's number. The binding send
rule (decision D-12, DATABASE_DESIGN 2.2): the destination is ALWAYS the row's
``wa_number_snapshot``, and it is sent only while the specialist is active, has alerts on and
that exact number is still the verified current number; otherwise the row is skipped
(``number_changed`` / ``number_not_verified``) and never re-addressed.

Claim model (as the customer sender): the row is claimed (``attempted_at`` is the fence) and
committed BEFORE the send; the send happens in a second transaction that holds the specialist's
row (``for share``, so a number change waits) and re-checks everything under the fence. A claim
that never settles becomes ``unknown`` after 10 minutes and is never resent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Callable

from saas import booking_reminders as core
from saas import bookings as booking_core
from saas import plans
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import automations
from . import message_templates as templates
from .booking_reminders import format_date, format_time
from .quotation_followups import db_now, template_guard
from .validation import ServiceError

logger = logging.getLogger(__name__)

BATCH = 10
STUCK_CLAIM_MINUTES = 10
ALERT_KIND = "booking_staff_new_booking"
DIGEST_KIND = core.DIGEST_KIND
#: An alert later than this after the booking was made is no longer news.
ALERT_MAX_LATE = timedelta(hours=2)
#: The morning schedule is sent until this long after 07:30, then dropped.
DIGEST_MAX_LATE = timedelta(hours=3)
SCHEDULE_CHARS = 600
#: Reasons recorded as ``stopped`` (the work no longer applies). Everything else is ``skipped``
#: (it applied but could not be sent: opted_out, too_late, number_not_verified, empty_day,
#: template_unavailable), the same split as the customer sender.
STOP_REASONS = frozenset({"bookings_off", "staff_alerts_off", "alerts_off", "staff_inactive",
                          "number_changed", "booking_cancelled", "booking_closed", "rescheduled",
                          "appointment_passed", "not_assigned"})
STATUS_LABELS = {"scheduled": "Scheduled", "sending": "Sending", "sent": "Sent",
                 "skipped": "Not sent", "stopped": "Stopped", "failed": "Failed",
                 "unknown": "Outcome unknown"}
KIND_LABELS = {ALERT_KIND: "New-booking alert", DIGEST_KIND: "Daily schedule"}
_TEMPLATE_KEYS = {ALERT_KIND: "new_booking_template_id", DIGEST_KIND: "daily_template_id"}
_ACTIVE_BOOKING = ("pending", "confirmed")


@dataclass(frozen=True)
class Result:
    row_id: str | None
    outcome: str
    reason: str | None = None


@dataclass(frozen=True)
class _Table:
    name: str
    kind: str
    columns: tuple[str, ...]
    where: str


_ALERTS = _Table("booking_reminders", ALERT_KIND,
                 ("id", "booking_id", "staff_id", "wa_number_snapshot", "anchor_start_at",
                  "due_at", "status", "attempted_at", "created_at"),
                 "recipient_type = 'staff'")
_DIGESTS = _Table("booking_staff_digests", DIGEST_KIND,
                  ("id", "staff_id", "schedule_date", "wa_number_snapshot", "due_at", "status",
                   "attempted_at", "created_at"),
                  "true")


def _select(table: _Table) -> str:
    return (f"select {', '.join(table.columns)} from public.{table.name} "
            f"where tenant_id = app.current_tenant_id() and {table.where} ")


# --------------------------------------------------------------------------- reads
def _configuration(cursor: Any) -> tuple[Any, str | None]:
    cursor.execute("select configuration, timezone from public.tenant_settings "
                   "where tenant_id = app.current_tenant_id()")
    found = cursor.fetchone()
    return (found[0], found[1]) if found else ({}, None)


def template_id_for(configuration: Any, kind: str) -> str | None:
    section = configuration.get("bookings") if isinstance(configuration, dict) else None
    alerts = section.get("staff_alerts") if isinstance(section, dict) else None
    value = alerts.get(_TEMPLATE_KEYS[kind]) if isinstance(alerts, dict) else None
    return str(value) if value else None


def _staff(cursor: Any, staff_id: str, *, lock: bool = False) -> dict[str, Any] | None:
    cursor.execute(
        "select id, display_name, wa_number, wa_verified_number, wa_verified_at, is_active, "
        "receives_alerts, alert_scope from public.booking_staff where id = %s "
        "and tenant_id = app.current_tenant_id()" + (" for share" if lock else ""), (staff_id,))
    found = cursor.fetchone()
    keys = ("id", "display_name", "wa_number", "wa_verified_number", "wa_verified_at",
            "is_active", "receives_alerts", "alert_scope")
    return dict(zip(keys, found, strict=True)) if found else None


def _staff_opted_out(cursor: Any, number: str) -> bool:
    """A STOP sent from the specialist's number (recorded on a customer row for that number)."""
    cursor.execute("select id from public.customers where tenant_id = app.current_tenant_id() "
                   "and wa_id = %s", (number.lstrip("+"),))
    return any(automations.opted_out(cursor, str(r[0])) for r in cursor.fetchall())


def _booking(cursor: Any, booking_id: str) -> dict[str, Any] | None:
    cursor.execute(
        "select b.status, b.start_at, b.staff_id, b.reference, b.service_name, cu.name "
        "from public.bookings b join public.customers cu on cu.id = b.customer_id "
        "and cu.tenant_id = b.tenant_id where b.id = %s and b.tenant_id = app.current_tenant_id()",
        (booking_id,))
    found = cursor.fetchone()
    keys = ("status", "start_at", "staff_id", "reference", "service_name", "customer_name")
    return dict(zip(keys, found, strict=True)) if found else None


def _day_bookings(cursor: Any, staff_id: str, day: date, tz: Any) -> list[dict[str, Any]]:
    start = core._at(day, 0, tz)  # noqa: SLF001 - shared helper
    end = core._at(day + timedelta(days=1), 0, tz)  # noqa: SLF001
    cursor.execute(
        "select b.start_at, b.service_name, cu.name from public.bookings b "
        "join public.customers cu on cu.id = b.customer_id and cu.tenant_id = b.tenant_id "
        "where b.tenant_id = app.current_tenant_id() and b.staff_id = %s "
        "and b.status in ('pending', 'confirmed') and b.start_at >= %s and b.start_at < %s "
        "order by b.start_at, b.id", (staff_id, start, end))
    return [{"start_at": r[0], "service_name": r[1], "customer_name": r[2]}
            for r in cursor.fetchall()]


def _one_line(value: Any, limit: int) -> str:
    """Template parameters may not contain line breaks, tabs or long runs of spaces (Meta)."""
    return " ".join(str(value or "").split())[:limit]


def schedule_text(entries: list[dict[str, Any]], tz: Any, limit: int = SCHEDULE_CHARS) -> str:
    """One line (template parameters may not contain line breaks): ``9:00 AM Haircut (Amina);
    ...``, cut with ``+N more`` so it never exceeds ``limit`` characters."""
    parts = [f"{format_time(e['start_at'], tz)} {_one_line(e['service_name'], 40) or 'Appointment'} "
             f"({automations.first_name(e['customer_name'], 'customer')})" for e in entries]
    text = ""
    for index, part in enumerate(parts):
        rest = len(parts) - index - 1
        candidate = f"{text}; {part}" if text else part
        suffix = f"; +{rest} more" if rest else ""
        if len(candidate) + len(suffix) > limit:
            more = len(parts) - index
            return f"{text}; +{more} more" if text else f"+{more} more"
        text = candidate
    return text


def _stop_reason(cursor: Any, table: _Table, row: dict[str, Any], configuration: Any,
                 now: datetime) -> str | None:
    """Every condition that ends or skips this staff message, re-read (read-only)."""
    if not booking_core.bookings_enabled(configuration):
        return "bookings_off"
    if not plans.worker_allows_in(cursor, plans.BOOKING_ADVANCED, what="staff alert"):
        return plans.SKIP_REASON
    if not core.staff_alerts_enabled(configuration):
        return "staff_alerts_off"
    staff = _staff(cursor, str(row["staff_id"]))
    if staff is None or not staff["is_active"]:
        return "staff_inactive"
    if staff["wa_number"] != row["wa_number_snapshot"]:
        return "number_changed"         # (a changed number also switched alerts off)
    if not staff["receives_alerts"]:
        return "alerts_off"
    if not staff["wa_verified_at"] or staff["wa_verified_number"] != staff["wa_number"]:
        return "number_not_verified"
    if table is _ALERTS:
        booking = _booking(cursor, str(row["booking_id"]))
        if booking is None or booking["status"] == "cancelled":
            return "booking_cancelled"
        if booking["status"] not in _ACTIVE_BOOKING:
            return "booking_closed"
        if booking["start_at"] != row["anchor_start_at"]:
            return "rescheduled"
        if (str(booking["staff_id"]) != str(row["staff_id"])
                and staff["alert_scope"] != "all_bookings"):
            return "not_assigned"
        if now >= booking["start_at"]:
            return "appointment_passed"
        if now > row["due_at"] + ALERT_MAX_LATE:
            return "too_late"
    elif now > row["due_at"] + DIGEST_MAX_LATE:
        return "too_late"
    if _staff_opted_out(cursor, str(row["wa_number_snapshot"])):
        return "opted_out"
    return None


def _template(cursor: Any, configuration: Any, kind: str) -> tuple[dict[str, Any] | None, str | None]:
    """The assigned template if usable now (approved UTILITY, on an active number)."""
    template_id = template_id_for(configuration, kind)
    if not template_id:
        return None, "template_unavailable"
    cursor.execute(templates._select(cursor) + " where id = %s and tenant_id = app.current_tenant_id()",  # noqa: SLF001
                   (template_id,))
    template = templates._row(cursor.fetchone())  # noqa: SLF001
    if template is None or (template.get("meta_category") or template.get("category")) != "UTILITY":
        return None, "template_unavailable"
    if automations.template_problems(template, kind, automations._channel_ids(cursor)):  # noqa: SLF001
        return None, "template_unavailable"
    return template, None


# --------------------------------------------------------------------------- settle
def _settle(cursor: Any, table: _Table, row: dict[str, Any], status: str,
            reason: str | None = None, *, claim: datetime | None = None,
            error_code: str | None = None, wamid: str | None = None,
            booking_count: int | None = None) -> bool:
    if status == "skipped" and reason in STOP_REASONS:
        status = "stopped"
    fence = " and status = 'sending' and attempted_at = %s" if claim is not None else ""
    extra = ", booking_count = %s" if table is _DIGESTS else ""
    cursor.execute(
        f"update public.{table.name} set status = %s, reason = %s, error_code = %s, "
        f"provider_message_id = %s{extra}, settled_at = now(), updated_at = now() "
        "where id = %s and tenant_id = app.current_tenant_id()" + fence,
        (status, reason, (error_code or None) and str(error_code)[:60], wamid,
         *((booking_count,) if table is _DIGESTS else ()), row["id"],
         *((claim,) if claim is not None else ())))
    if cursor.rowcount == 0:
        return False
    detail: dict[str, Any] = {"staff_id": str(row["staff_id"])}
    if table is _ALERTS:
        detail["booking_id"] = str(row["booking_id"])
    else:
        detail["schedule_date"] = row["schedule_date"].isoformat()
    if error_code:
        detail["error_code"] = str(error_code)[:60]
    automations.record_event(cursor, table.kind, status, subject_id=str(row["id"]), reason=reason,
                             detail=detail)
    return True


def expire_stuck(cursor: Any) -> None:
    """A claim older than STUCK_CLAIM_MINUTES is ``unknown``: it may have been sent; never resend."""
    for table in (_ALERTS, _DIGESTS):
        cursor.execute(_select(table) + "and status = 'sending' and attempted_at < now() "
                       "- make_interval(mins => %s) for update skip locked", (STUCK_CLAIM_MINUTES,))
        for values in cursor.fetchall():
            _settle(cursor, table, dict(zip(table.columns, values, strict=True)), "unknown")


# --------------------------------------------------------------------------- sending
def send_batch(settings: Settings, tenant_id: str, *, send_template: Callable[..., str],
               limit: int | None = None, **_: Any) -> list[Result]:
    """Up to ``limit`` (default ``BATCH``) due staff messages for this tenant."""
    results: list[Result] = []
    for _i in range(BATCH if limit is None else max(0, limit)):
        try:
            result = send_next(settings, tenant_id, send_template=send_template)
        except Exception as error:  # noqa: BLE001
            if core._schema_missing(error):  # noqa: SLF001 - before 0061: nothing to send
                break
            raise
        results.append(result)
        if result.outcome in ("idle", "error"):
            break
    return results


def _values(cursor: Any, table: _Table, row: dict[str, Any], staff: dict[str, Any], tz: Any,
            business: str) -> tuple[dict[str, str], int | None]:
    values = {"staff_name": _one_line(staff["display_name"], 60),
              "business_name": _one_line(business, 120)}
    if table is _ALERTS:
        booking = _booking(cursor, str(row["booking_id"]))
        assert booking is not None
        values.update({
            "customer_name": automations.first_name(booking["customer_name"], "a customer"),
            "service_name": _one_line(booking["service_name"], 80) or "appointment",
            "appointment_date": format_date(booking["start_at"], tz),
            "appointment_time": format_time(booking["start_at"], tz),
            "booking_reference": str(booking["reference"]),
        })
        return values, None
    entries = _day_bookings(cursor, str(row["staff_id"]), row["schedule_date"], tz)
    values.update({
        "appointment_date": format_date(core._at(row["schedule_date"], 12 * 60, tz), tz),  # noqa: SLF001
        "booking_count": str(len(entries)),
        "schedule": schedule_text(entries, tz),
    })
    return values, len(entries)


def send_next(settings: Settings, tenant_id: str, *, send_template: Callable[..., str]) -> Result:
    """Handle at most ONE due staff message for this tenant."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        now = db_now(cursor)
        expire_stuck(cursor)
        table = row = None
        for candidate in (_ALERTS, _DIGESTS):
            cursor.execute(_select(candidate) + "and status = 'scheduled' and due_at <= now() "
                           "order by due_at, id limit 1 for update skip locked")
            values = cursor.fetchone()
            if values is not None:
                table, row = candidate, dict(zip(candidate.columns, values, strict=True))
                break
        if table is None or row is None:
            return Result(None, "idle")
        row_id = str(row["id"])
        configuration, timezone_name = _configuration(cursor)
        reason = _stop_reason(cursor, table, row, configuration, now)
        template = None
        if reason is None and table is _DIGESTS:
            tz = booking_core.parse_settings(configuration, timezone_name).tzinfo
            if not _day_bookings(cursor, str(row["staff_id"]), row["schedule_date"], tz):
                reason = "empty_day"
        if reason is None:
            template, reason = _template(cursor, configuration, table.kind)
        if reason is not None:
            _settle(cursor, table, row, "skipped", reason)
            return Result(row_id, "stopped" if reason in STOP_REASONS else "skipped", reason)
        cursor.execute(
            f"update public.{table.name} set status = 'sending', attempted_at = now(), "
            "template_id = %s, updated_at = now() where id = %s "
            "and tenant_id = app.current_tenant_id() returning attempted_at",
            (str(template["id"]), row_id))  # type: ignore[index]
        claim = cursor.fetchone()[0]
    business = automations.business_name(settings, tenant_id)

    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        # Hold the specialist's row: a number change waits until this send is settled.
        staff = _staff(cursor, str(row["staff_id"]), lock=True)
        cursor.execute(f"select status, attempted_at from public.{table.name} where id = %s "
                       "and tenant_id = app.current_tenant_id() for update", (row_id,))
        owned = cursor.fetchone()
        if not owned or owned[0] != "sending" or owned[1] != claim:
            return Result(row_id, "stopped", "claim_lost")
        configuration, timezone_name = _configuration(cursor)
        reason = _stop_reason(cursor, table, row, configuration, db_now(cursor))
        if reason is None:
            # Still the owner's assigned template (it may have been changed since the claim).
            current, reason = _template(cursor, configuration, table.kind)
            if reason is None and str(current["id"]) != str(template["id"]):  # type: ignore[index]
                reason = "template_unavailable"
            elif reason is None:
                template = current                     # send exactly what is stored now
        if reason is None:
            reason = template_guard(cursor, str(template["id"]))  # type: ignore[index]
        if reason is not None:
            _settle(cursor, table, row, "skipped", reason, claim=claim)
            return Result(row_id, "stopped" if reason in STOP_REASONS else "skipped", reason)
        tz = booking_core.parse_settings(configuration, timezone_name).tzinfo
        values_all, count = _values(cursor, table, row, staff, tz, business)  # type: ignore[arg-type]
        if table is _DIGESTS and not count:
            _settle(cursor, table, row, "skipped", "empty_day", claim=claim, booking_count=0)
            return Result(row_id, "skipped", "empty_day")
        needed = set(templates.placeholders(template.get("header_text"))  # type: ignore[union-attr]
                     + templates.placeholders(template["body_text"]))  # type: ignore[index]
        values = {k: v for k, v in values_all.items() if k in needed}
        cursor.execute("select phone_number_id, credentials_ref from public.tenant_channels "
                       "where id = %s and tenant_id = app.current_tenant_id() and status = 'active'",
                       (template["channel_id"],))  # type: ignore[index]
        channel = cursor.fetchone()
        if channel is None:
            _settle(cursor, table, row, "skipped", "template_unavailable", claim=claim)
            return Result(row_id, "skipped", "template_unavailable")
        try:
            wamid = send_template(settings, phone_number_id=str(channel[0]), tenant_id=tenant_id,
                                  credentials_ref=channel[1],
                                  recipient=str(row["wa_number_snapshot"]).lstrip("+"),
                                  template=template, values=values)
        except Exception as error:  # noqa: BLE001
            definite = (isinstance(error, ServiceError) and not getattr(error, "ambiguous", False)
                        and not getattr(error, "sent_wamid", None))
            logger.error("Staff booking message failed tenant=%s id=%s error=%s", tenant_id,
                         row_id, type(error).__name__)
            if definite:
                _settle(cursor, table, row, "failed", "not_delivered", claim=claim,
                        error_code=getattr(error, "provider_code", None) or str(error.status),
                        booking_count=count)
                return Result(row_id, "failed", "not_delivered")
            _settle(cursor, table, row, "unknown", claim=claim, booking_count=count)
            return Result(row_id, "unknown")
        _settle(cursor, table, row, "sent", claim=claim, wamid=str(wamid)[:200],
                booking_count=count)
        return Result(row_id, "sent")


# --------------------------------------------------------------------------- dashboard reads
def for_staff(cursor: Any, staff_id: str, limit: int = 10) -> list[dict[str, Any]]:
    """The latest alerts and daily schedules of one specialist (Team page). Empty before 0061."""
    cursor.execute("savepoint staff_messages_read")
    try:
        cursor.execute(
            "select * from ("
            "  select %s as kind, status, reason, due_at, settled_at, null::date as day "
            "    from public.booking_reminders where tenant_id = app.current_tenant_id() "
            "    and recipient_type = 'staff' and staff_id = %s "
            "  union all "
            "  select %s, status, reason, due_at, settled_at, schedule_date "
            "    from public.booking_staff_digests where tenant_id = app.current_tenant_id() "
            "    and staff_id = %s"
            ") m order by coalesce(settled_at, due_at) desc limit %s",
            (ALERT_KIND, staff_id, DIGEST_KIND, staff_id, limit))
        rows = cursor.fetchall()
    except Exception as error:  # noqa: BLE001
        cursor.execute("rollback to savepoint staff_messages_read")
        if core._schema_missing(error):  # noqa: SLF001
            return []
        raise
    cursor.execute("release savepoint staff_messages_read")
    keys = ("kind", "status", "reason", "due_at", "settled_at", "day")
    return [dict(zip(keys, r, strict=True)) for r in rows]
