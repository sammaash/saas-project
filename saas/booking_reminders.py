"""Booking messages (Phase 3a, migration 0060): which customer messages a booking change
schedules, and when they are due.

This module only WRITES WORK ROWS (``public.booking_reminders``) inside the booking's own
transaction; nothing here sends anything. The sender is
``platform_admin/services/booking_reminders.py`` (the messaging-automations pump), which
re-checks every condition when a row comes due, so a row that should no longer be sent is
skipped or stopped there, never sent.

Kinds (``BOOKING_KIND_MAP``, the single source of truth; a test asserts it matches the
migration CHECK lists):

==============  =========================  ====================  ===========================
work kind       automation / event kind    template key          when it is due
==============  =========================  ====================  ===========================
confirmation    booking_confirmation       booking_confirmation  immediately (on confirm)
reminder_24h    booking_reminder_24h       booking_reminder      start - 24 h, send window
reminder_2h     booking_reminder_2h        booking_reminder      start - 2 h, send window
cancellation    booking_cancellation       booking_cancelled     immediately (on cancel)
reschedule      booking_reschedule         booking_rescheduled   immediately (on reschedule)
followup        booking_followup           booking_followup      completed + N hours, send window
rebook          booking_rebook             booking_rebook        completed + interval, send window
==============  =========================  ====================  ===========================

A kind is scheduled only while the tenant's owner has switched that automation on
(``messaging_automations.enabled``; default off). Confirmation and the reminders are for
CONFIRMED bookings only (a pending booking gets them when it is confirmed). Immediate kinds
ignore the send window (owner decision D-7); reminders obey it (design section 5):

* 24 h reminder outside the window moves EARLIER to the previous window end, never later;
* 2 h reminder before the window start moves to the window start only while that is still at
  least 30 minutes before the appointment, otherwise it is not sent
  (``outside_send_window``); after the window end it moves earlier to the window end;
* a reminder whose due time has already passed when it would be scheduled is not created
  (``too_late`` in the event log).

Follow-up and rebook (Phase 5b, migration 0063) are MARKETING messages scheduled when a booking
becomes ``completed`` (``on_completed``): the follow-up N hours later
(``configuration.bookings.followup_after_hours``, default 3, 1-72), the rebook reminder after the
service's own interval (``booking_services.attributes.rebook_after_days``, 7-365; none = no rebook
for that service). Both move LATER into the send window, never earlier. They need the customer's
MARKETING consent and the owner's automation (both off by default); the sender re-checks everything
at send time. A completed booking later corrected to another status stops them
(``booking_changed``).

Every function takes the caller's cursor (tenant context already set) and is wrapped by
``run_safely`` so that a scheduling problem can never fail the booking change itself: the
booking commits, and the event log says the messages were not scheduled.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

logger = logging.getLogger(__name__)

UTC = timezone.utc

#: work kind -> (automation_events / messaging_automations kind, template key, label)
BOOKING_KIND_MAP: dict[str, tuple[str, str, str]] = {
    "confirmation": ("booking_confirmation", "booking_confirmation", "Booking confirmation"),
    "reminder_24h": ("booking_reminder_24h", "booking_reminder", "24-hour reminder"),
    "reminder_2h": ("booking_reminder_2h", "booking_reminder", "2-hour reminder"),
    "cancellation": ("booking_cancellation", "booking_cancelled", "Cancellation notice"),
    "reschedule": ("booking_reschedule", "booking_rescheduled", "Reschedule notice"),
    "followup": ("booking_followup", "booking_followup", "Post-appointment follow-up"),
    "rebook": ("booking_rebook", "booking_rebook", "Rebooking reminder"),
}
WORK_KINDS = tuple(BOOKING_KIND_MAP)
AUTOMATION_KINDS = tuple(v[0] for v in BOOKING_KIND_MAP.values())
#: Phase 3b (0061): staff-facing kinds. Settings (``configuration.bookings.staff_alerts``), not
#: owner automations, so they are not in messaging_automations; they audit to automation_events.
#: The daily schedule is not a booking_reminders kind (it has booking_staff_digests, D-11).
STAFF_KIND_MAP: dict[str, tuple[str, str, str]] = {
    "staff_new_booking": ("booking_staff_new_booking", "booking_staff_new_booking",
                          "New-booking alert"),
}
DIGEST_KIND = "booking_staff_daily"
ALL_WORK_KINDS = WORK_KINDS + tuple(STAFF_KIND_MAP)
#: The daily schedule is due at this tenant-local time (minutes after midnight).
DIGEST_MINUTES = 7 * 60 + 30
REMINDER_KINDS = ("reminder_24h", "reminder_2h")
#: Phase 5b (0063): marketing messages after a completed appointment. Template-only (never
#: free-form), MARKETING consent, send window; scheduled by ``on_completed``.
POST_VISIT_KINDS = ("followup", "rebook")
#: Kinds the sender holds back until the tenant's send window is open.
WINDOWED_KINDS = REMINDER_KINDS + POST_VISIT_KINDS
FOLLOWUP_HOURS_BOUNDS = (1, 72)
DEFAULT_FOLLOWUP_HOURS = 3
REBOOK_DAYS_BOUNDS = (7, 365)
IMMEDIATE_KINDS = ("confirmation", "cancellation", "reschedule")
LEADS = {"reminder_24h": timedelta(hours=24), "reminder_2h": timedelta(hours=2)}
#: A 2-hour reminder is never sent closer than this to the appointment.
MIN_BEFORE_START = timedelta(minutes=30)

DEFAULT_WINDOW = (7 * 60, 21 * 60)   # 07:00-21:00 tenant time, inclusive
WINDOW_BOUNDS = (0, 24 * 60 - 1)


def automation_kind(work_kind: str) -> str:
    return (BOOKING_KIND_MAP.get(work_kind) or STAFF_KIND_MAP[work_kind])[0]


def staff_alerts_enabled(configuration: Any) -> bool:
    """``configuration.bookings.staff_alerts.enabled`` (explicit true only; default off)."""
    section = configuration.get("bookings") if isinstance(configuration, dict) else None
    alerts = section.get("staff_alerts") if isinstance(section, dict) else None
    return isinstance(alerts, dict) and alerts.get("enabled") is True


# --------------------------------------------------------------------------- send window
def _minutes(text: Any) -> int | None:
    if not isinstance(text, str) or len(text) != 5 or text[2] != ":":
        return None
    try:
        hours, minutes = int(text[:2]), int(text[3:])
    except ValueError:
        return None
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        return None
    return hours * 60 + minutes


def parse_window(configuration: Any) -> tuple[int, int]:
    """``configuration.bookings.send_window`` as (start, end) minutes; default 07:00-21:00.

    Anything unreadable, or a window shorter than one hour, falls back to the default."""
    section = configuration.get("bookings") if isinstance(configuration, dict) else None
    window = section.get("send_window") if isinstance(section, dict) else None
    if not isinstance(window, dict):
        return DEFAULT_WINDOW
    start, end = _minutes(window.get("start")), _minutes(window.get("end"))
    if start is None or end is None or end - start < 60:
        return DEFAULT_WINDOW
    return start, end


def format_minutes(value: int) -> str:
    return f"{value // 60:02d}:{value % 60:02d}"


def _at(day: date, minutes: int, tz: ZoneInfo) -> datetime:
    local = datetime.combine(day, time(minutes // 60, minutes % 60), tzinfo=tz)
    return local.astimezone(UTC)


def in_window(instant: datetime, tz: ZoneInfo, window: tuple[int, int]) -> bool:
    local = instant.astimezone(tz)
    minutes = local.hour * 60 + local.minute
    return window[0] <= minutes <= window[1]


def reminder_due(kind: str, start_at: datetime, tz: ZoneInfo, window: tuple[int, int],
                 now: datetime) -> tuple[datetime | None, str | None]:
    """When a reminder for an appointment at ``start_at`` is due, or (None, reason)."""
    due = start_at - LEADS[kind]
    local = due.astimezone(tz)
    minutes = local.hour * 60 + local.minute
    start_minutes, end_minutes = window
    if minutes > end_minutes:
        due = _at(local.date(), end_minutes, tz)                     # earlier, same evening
    elif minutes < start_minutes:
        if kind == "reminder_24h":
            due = _at(local.date() - timedelta(days=1), end_minutes, tz)   # previous evening
        else:
            due = _at(local.date(), start_minutes, tz)               # window opening, same day
            if due > start_at - MIN_BEFORE_START:
                return None, "outside_send_window"
    if due < now:
        return None, "too_late"
    return due, None


def followup_after_hours(configuration: Any) -> int:
    """``configuration.bookings.followup_after_hours``: a whole number 1-72, else the default 3."""
    section = configuration.get("bookings") if isinstance(configuration, dict) else None
    value = section.get("followup_after_hours") if isinstance(section, dict) else None
    low, high = FOLLOWUP_HOURS_BOUNDS
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        return DEFAULT_FOLLOWUP_HOURS
    return value


def rebook_after_days(attributes: Any) -> int | None:
    """``booking_services.attributes.rebook_after_days``: a whole number 7-365, else None
    (no rebook reminder for that service)."""
    value = attributes.get("rebook_after_days") if isinstance(attributes, dict) else None
    low, high = REBOOK_DAYS_BOUNDS
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        return None
    return value


def into_window_later(instant: datetime, tz: ZoneInfo, window: tuple[int, int]) -> datetime:
    """``instant`` if it is inside the send window, else the next window opening (never earlier:
    unlike a reminder, a follow-up has no appointment to stay before)."""
    local = instant.astimezone(tz)
    minutes = local.hour * 60 + local.minute
    if window[0] <= minutes <= window[1]:
        return instant
    day = local.date() if minutes < window[0] else local.date() + timedelta(days=1)
    return _at(day, window[0], tz)


# --------------------------------------------------------------------------- scheduling
def _enabled_kinds(cursor: Any) -> set[str]:
    cursor.execute("select kind from public.messaging_automations "
                   "where tenant_id = app.current_tenant_id() and enabled and kind = any(%s)",
                   (list(AUTOMATION_KINDS),))
    enabled = {str(r[0]) for r in cursor.fetchall()}
    return {work for work, (auto, _t, _l) in BOOKING_KIND_MAP.items() if auto in enabled}


def _event(cursor: Any, kind: str, event: str, *, subject_id: str | None, reason: str | None = None,
           detail: dict[str, Any] | None = None) -> None:
    cursor.execute(
        "insert into public.automation_events (tenant_id, kind, subject_id, event, reason, detail) "
        "values (app.current_tenant_id(), %s, %s, %s, %s, %s)",
        (automation_kind(kind), subject_id, event, reason, Jsonb(detail or {})))


def booking_event(cursor: Any, booking_id: str, event: str, detail: dict[str, Any]) -> None:
    cursor.execute(
        "insert into public.booking_events (tenant_id, booking_id, event, actor_type, detail) "
        "values (app.current_tenant_id(), %s, %s, 'system', %s)",
        (booking_id, event, Jsonb(detail)))


def _insert(cursor: Any, booking: dict[str, Any], kind: str, due: datetime | None) -> bool:
    """One customer row (idempotent). ``due=None`` means now (database clock).

    A row already scheduled or sending for the same (booking, kind, start) is left alone, so a
    replayed hook adds nothing. A row for this start that is no longer live becomes current again
    when the booking returns to that start (moved A -> B -> A): one that was stopped or skipped is
    re-scheduled (it was never sent), and a reschedule notice is re-scheduled even if it was sent,
    because every move is news to the customer. A reminder that was SENT for this start is never
    sent again (never two reminders for one start)."""
    cursor.execute(
        "insert into public.booking_reminders (tenant_id, booking_id, kind, customer_id, "
        "anchor_start_at, due_at) values (app.current_tenant_id(), %s, %s, %s, %s, "
        "coalesce(%s, now())) on conflict (tenant_id, booking_id, kind, anchor_start_at, "
        "(coalesce(staff_id, '00000000-0000-0000-0000-000000000000'::uuid))) do update set "
        "status = 'scheduled', reason = null, due_at = excluded.due_at, attempted_at = null, "
        "settled_at = null, message_id = null, template_id = null, error_code = null, "
        "wa_number_snapshot = null, customer_id = excluded.customer_id, updated_at = now() "
        "where public.booking_reminders.status in ('stopped', 'skipped') "
        "or (public.booking_reminders.kind = 'reschedule' "
        "    and public.booking_reminders.status not in ('scheduled', 'sending')) "
        "returning id, due_at",
        (booking["id"], kind, booking["customer_id"], booking["start_at"], due))
    row = cursor.fetchone()
    if row is None:
        return False
    _event(cursor, kind, "scheduled", subject_id=str(row[0]),
           detail={"booking_id": str(booking["id"]), "due_at": row[1].isoformat()})
    booking_event(cursor, str(booking["id"]), "reminder_scheduled",
                  {"kind": kind, "due_at": row[1].isoformat()})
    return True


def _not_scheduled(cursor: Any, booking: dict[str, Any], kind: str, reason: str) -> None:
    _event(cursor, kind, "not_scheduled", subject_id=str(booking["id"]), reason=reason)
    booking_event(cursor, str(booking["id"]), "reminder_skipped", {"kind": kind, "reason": reason})


def _schedule_reminders(cursor: Any, booking: dict[str, Any], enabled: set[str], tz: ZoneInfo,
                        window: tuple[int, int], now: datetime) -> None:
    for kind in REMINDER_KINDS:
        if kind not in enabled:
            continue
        due, reason = reminder_due(kind, booking["start_at"], tz, window, now)
        if due is None:
            _not_scheduled(cursor, booking, kind, reason or "too_late")
        else:
            _insert(cursor, booking, kind, due)


def stop_pending(cursor: Any, booking_id: str, reason: str, *,
                 kinds: tuple[str, ...] = ALL_WORK_KINDS,
                 keep_anchor: datetime | None = None) -> int:
    """Stop this booking's scheduled rows (``booking_cancelled`` / ``rescheduled`` / ``booking_closed``)."""
    cursor.execute(
        "update public.booking_reminders set status = 'stopped', reason = %s, settled_at = now(), "
        "updated_at = now() where tenant_id = app.current_tenant_id() and booking_id = %s "
        "and status = 'scheduled' and kind = any(%s) "
        "and (%s::timestamptz is null or anchor_start_at <> %s::timestamptz) returning id, kind",
        (reason, booking_id, list(kinds), keep_anchor, keep_anchor))
    stopped = cursor.fetchall()
    for row_id, kind in stopped:
        _event(cursor, str(kind), "stopped", subject_id=str(row_id), reason=reason)
        booking_event(cursor, booking_id, "reminder_stopped", {"kind": str(kind), "reason": reason})
    return len(stopped)


def on_confirmed(cursor: Any, booking: dict[str, Any], tz: ZoneInfo, window: tuple[int, int],
                 now: datetime) -> None:
    """A booking became (or was created) confirmed: confirmation now, reminders later."""
    enabled = _enabled_kinds(cursor)
    if "confirmation" in enabled:
        _insert(cursor, booking, "confirmation", None)
    _schedule_reminders(cursor, booking, enabled, tz, window, now)


def on_rescheduled(cursor: Any, booking: dict[str, Any], tz: ZoneInfo, window: tuple[int, int],
                   now: datetime) -> None:
    """Old rows stop (``rescheduled``); a notice and fresh reminders for the new start."""
    stop_pending(cursor, str(booking["id"]), "rescheduled", keep_anchor=booking["start_at"])
    enabled = _enabled_kinds(cursor)
    if "reschedule" in enabled:
        _insert(cursor, booking, "reschedule", None)
    if booking["status"] == "confirmed":
        _schedule_reminders(cursor, booking, enabled, tz, window, now)


def on_cancelled(cursor: Any, booking: dict[str, Any], *, by_customer: bool) -> None:
    """Pending rows stop; the customer is told unless they cancelled it themselves."""
    stop_pending(cursor, str(booking["id"]), "booking_cancelled",
                 kinds=tuple(k for k in ALL_WORK_KINDS if k != "cancellation"))
    if not by_customer and "cancellation" in _enabled_kinds(cursor):
        _insert(cursor, booking, "cancellation", None)


# --------------------------------------------------------------------------- follow-up, rebook (5b)
def rebooked_later(cursor: Any, booking_id: str, customer_id: str, service_id: str,
                   start_at: datetime) -> bool:
    """The customer has a later non-cancelled booking for this service ("already_rebooked")."""
    cursor.execute(
        "select exists (select 1 from public.bookings where tenant_id = app.current_tenant_id() "
        "and customer_id = %s and service_id = %s and id <> %s and status <> 'cancelled' "
        "and start_at > %s)", (customer_id, service_id, booking_id, start_at))
    return bool(cursor.fetchone()[0])


def rebook_cap_hit(cursor: Any, booking_id: str, customer_id: str, service_id: str,
                   days: int, reference: datetime) -> bool:
    """A rebook message for this customer and service (another booking's) was already sent, or
    is being sent, within ``days`` days before ``reference``: at most one per customer per
    service per interval. Messages that are only scheduled do not count (they stop themselves
    as ``already_rebooked`` once a later booking exists)."""
    cursor.execute(
        "select exists (select 1 from public.booking_reminders r "
        "join public.bookings b on b.id = r.booking_id and b.tenant_id = r.tenant_id "
        "where r.tenant_id = app.current_tenant_id() and r.kind = 'rebook' and r.booking_id <> %s "
        "and b.customer_id = %s and b.service_id = %s and r.status in ('sending', 'sent', 'unknown') "
        "and coalesce(r.settled_at, r.attempted_at, r.due_at) > %s - make_interval(days => %s))",
        (booking_id, customer_id, service_id, reference, days))
    return bool(cursor.fetchone()[0])


def on_completed(cursor: Any, booking: dict[str, Any], tz: ZoneInfo, window: tuple[int, int],
                 now: datetime, followup_hours: int = DEFAULT_FOLLOWUP_HOURS) -> None:
    """A booking became completed: schedule the follow-up and the rebook reminder, but only for
    the automations the owner switched on. Idempotent (re-completing never adds a second row)."""
    enabled = _enabled_kinds(cursor)
    completed_at = booking.get("completed_at") or now
    if "followup" in enabled:
        due = into_window_later(completed_at + timedelta(hours=followup_hours), tz, window)
        _insert(cursor, booking, "followup", due)
    if "rebook" not in enabled:
        return
    cursor.execute("select is_active, attributes from public.booking_services "
                   "where id = %s and tenant_id = app.current_tenant_id()",
                   (booking["service_id"],))
    service = cursor.fetchone()
    days = rebook_after_days(service[1]) if service else None
    customer_id, service_id = str(booking["customer_id"]), str(booking["service_id"])
    if service is None or not service[0]:
        _not_scheduled(cursor, booking, "rebook", "service_inactive")
    elif days is None:
        _not_scheduled(cursor, booking, "rebook", "no_rebook_interval")
    elif rebooked_later(cursor, str(booking["id"]), customer_id, service_id, booking["start_at"]):
        _not_scheduled(cursor, booking, "rebook", "already_rebooked")
    else:
        due = into_window_later(completed_at + timedelta(days=days), tz, window)
        if rebook_cap_hit(cursor, str(booking["id"]), customer_id, service_id, days, due):
            _not_scheduled(cursor, booking, "rebook", "interval_cap")
        else:
            _insert(cursor, booking, "rebook", due)


def on_status_corrected(cursor: Any, booking_id: str) -> int:
    """A completed booking was corrected to another status: its pending follow-up and rebook
    rows stop (``booking_changed``)."""
    return stop_pending(cursor, booking_id, "booking_changed", kinds=POST_VISIT_KINDS)


# --------------------------------------------------------------------------- staff (Phase 3b)
_VERIFIED = ("s.is_active and s.receives_alerts and s.wa_verified_at is not null "
             "and s.wa_number is not null and s.wa_verified_number = s.wa_number")


def _alert_recipients(cursor: Any, staff_id: str | None) -> list[tuple[str, str]]:
    """(staff id, verified number) of everyone who gets a new-booking alert for this booking:
    the assigned specialist, plus anyone who asked for all bookings (D-12: verified only)."""
    cursor.execute(
        "select s.id, s.wa_number from public.booking_staff s "
        "where s.tenant_id = app.current_tenant_id() and " + _VERIFIED + " "
        "and (s.id = %s::uuid or s.alert_scope = 'all_bookings') order by s.id", (staff_id,))
    return [(str(r[0]), str(r[1])) for r in cursor.fetchall()]


def _staff_event(cursor: Any, kind: str, event: str, *, subject_id: str | None,
                 reason: str | None = None, detail: dict[str, Any] | None = None) -> None:
    cursor.execute(
        "insert into public.automation_events (tenant_id, kind, subject_id, event, reason, detail) "
        "values (app.current_tenant_id(), %s, %s, %s, %s, %s)",
        (kind, subject_id, event, reason, Jsonb(detail or {})))


def schedule_digest(cursor: Any, staff_id: str, start_at: datetime, tz: ZoneInfo,
                    now: datetime) -> bool:
    """The specialist's daily schedule for the local day of ``start_at`` (idempotent).

    Due 07:30 tenant time that day. Nothing is created once that moment has passed (the
    new-booking alert covers a same-day booking) or for a specialist without verified alerts.
    A row stopped earlier (e.g. the number changed) becomes current again."""
    cursor.execute("select s.wa_number from public.booking_staff s where s.id = %s "
                   "and s.tenant_id = app.current_tenant_id() and " + _VERIFIED, (staff_id,))
    found = cursor.fetchone()
    if found is None:
        return False
    day = start_at.astimezone(tz).date()
    due = _at(day, DIGEST_MINUTES, tz)
    if due <= now:
        return False
    cursor.execute(
        "insert into public.booking_staff_digests (tenant_id, staff_id, schedule_date, "
        "wa_number_snapshot, due_at) values (app.current_tenant_id(), %s, %s, %s, %s) "
        "on conflict (tenant_id, staff_id, schedule_date) do update set status = 'scheduled', "
        "reason = null, attempted_at = null, settled_at = null, template_id = null, "
        "provider_message_id = null, error_code = null, booking_count = null, "
        "wa_number_snapshot = excluded.wa_number_snapshot, due_at = excluded.due_at, "
        "updated_at = now() where public.booking_staff_digests.status in ('stopped', 'skipped') "
        "returning id", (staff_id, day, str(found[0]), due))
    row = cursor.fetchone()
    if row is None:
        return False
    _staff_event(cursor, DIGEST_KIND, "scheduled", subject_id=str(row[0]),
                 detail={"schedule_date": day.isoformat(), "due_at": due.isoformat()})
    return True


def on_created(cursor: Any, booking: dict[str, Any], alerts_on: bool, tz: ZoneInfo,
               now: datetime) -> None:
    """A booking was made (pending or confirmed): staff alerts and the day's schedule.

    Only while the owner has switched staff alerts on; only to verified numbers."""
    if not alerts_on:
        return
    staff_id = str(booking["staff_id"]) if booking.get("staff_id") else None
    for recipient, number in _alert_recipients(cursor, staff_id):
        cursor.execute(
            "insert into public.booking_reminders (tenant_id, booking_id, kind, recipient_type, "
            "staff_id, customer_id, wa_number_snapshot, anchor_start_at, due_at) values "
            "(app.current_tenant_id(), %s, 'staff_new_booking', 'staff', %s, %s, %s, %s, now()) "
            "on conflict (tenant_id, booking_id, kind, anchor_start_at, "
            "(coalesce(staff_id, '00000000-0000-0000-0000-000000000000'::uuid))) do nothing "
            "returning id",
            (booking["id"], recipient, booking["customer_id"], number, booking["start_at"]))
        row = cursor.fetchone()
        if row is not None:
            _staff_event(cursor, "booking_staff_new_booking", "scheduled", subject_id=str(row[0]),
                         detail={"booking_id": str(booking["id"])})
    if staff_id:
        schedule_digest(cursor, staff_id, booking["start_at"], tz, now)


def on_moved(cursor: Any, booking: dict[str, Any], alerts_on: bool, tz: ZoneInfo,
             now: datetime) -> None:
    """A booking moved: the new day's schedule (the old day's is rebuilt when it is sent)."""
    if alerts_on and booking.get("staff_id"):
        schedule_digest(cursor, str(booking["staff_id"]), booking["start_at"], tz, now)


def stop_staff_pending(cursor: Any, staff_id: str, reason: str) -> int:
    """Stop everything scheduled for one specialist (their number changed: D-12, rule 3)."""
    count = 0
    for table, kind_sql in (("booking_reminders", "kind"), ("booking_staff_digests", None)):
        cursor.execute(
            f"update public.{table} set status = 'stopped', reason = %s, settled_at = now(), "
            "updated_at = now() where tenant_id = app.current_tenant_id() and staff_id = %s "
            f"and status = 'scheduled' returning id{', ' + kind_sql if kind_sql else ''}",
            (reason, staff_id))
        for found in cursor.fetchall():
            kind = automation_kind(str(found[1])) if kind_sql else DIGEST_KIND
            _staff_event(cursor, kind, "stopped", subject_id=str(found[0]), reason=reason)
            count += 1
    return count


def _schema_missing(error: Exception) -> bool:
    return getattr(error, "sqlstate", None) in ("42P01", "42883", "42703")


def run_safely(cursor: Any, work: Callable[..., None], *args: Any, **kwargs: Any) -> None:
    """Run one scheduling step in a savepoint; a failure never fails the booking change.

    A database without migration 0060 schedules nothing (quietly). Any other error is logged
    (type only) and rolled back to the savepoint, so the booking itself still commits; the
    sender's checks at send time make a missing row a missed message, never a wrong one.
    """
    cursor.execute("savepoint booking_messages")
    try:
        work(cursor, *args, **kwargs)
    except Exception as error:  # noqa: BLE001
        cursor.execute("rollback to savepoint booking_messages")
        cursor.execute("release savepoint booking_messages")
        if not _schema_missing(error):
            logger.error("Booking messages not scheduled work=%s error=%s",
                         getattr(work, "__name__", "?"), type(error).__name__)
        return
    cursor.execute("release savepoint booking_messages")
