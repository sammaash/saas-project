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
}
WORK_KINDS = tuple(BOOKING_KIND_MAP)
AUTOMATION_KINDS = tuple(v[0] for v in BOOKING_KIND_MAP.values())
REMINDER_KINDS = ("reminder_24h", "reminder_2h")
IMMEDIATE_KINDS = ("confirmation", "cancellation", "reschedule")
LEADS = {"reminder_24h": timedelta(hours=24), "reminder_2h": timedelta(hours=2)}
#: A 2-hour reminder is never sent closer than this to the appointment.
MIN_BEFORE_START = timedelta(minutes=30)

DEFAULT_WINDOW = (7 * 60, 21 * 60)   # 07:00-21:00 tenant time, inclusive
WINDOW_BOUNDS = (0, 24 * 60 - 1)


def automation_kind(work_kind: str) -> str:
    return BOOKING_KIND_MAP[work_kind][0]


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


def stop_pending(cursor: Any, booking_id: str, reason: str, *, kinds: tuple[str, ...] = WORK_KINDS,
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
                 kinds=tuple(k for k in WORK_KINDS if k != "cancellation"))
    if not by_customer and "cancellation" in _enabled_kinds(cursor):
        _insert(cursor, booking, "cancellation", None)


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
