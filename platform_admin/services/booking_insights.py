"""Bookings Insights (Phase 5a): read-only numbers for the owner, computed on demand.

Every figure comes from a query on the tenant's own rows. Each statement carries BOTH
``tenant_id = app.current_tenant_id()`` (row-level security context) and an explicit
``tenant_id = %s`` predicate, inside one tenant transaction. The page shows numbers only: no
customer name, phone number or booking reference is selected here at all.

Definitions (also printed on the page):

* the date range is in the business timezone; a booking belongs to the range by its START time;
* "created" counts bookings whose creation time falls in the range (whatever their status or start
  day); "completed" / "cancelled" are those statuses among bookings that start in the range; the no-show rate is no-show / (completed + no-show), the bookings that reached
  an outcome (None while there are none);
* utilisation = booked minutes / available minutes per staff member. Booked minutes are the service
  durations of non-cancelled bookings; available minutes are the weekly working hours inside the
  range minus time off and business closures (a day with no hours adds nothing; no hours at all =
  no utilisation figure rather than a division by zero);
* top services, busiest hours and lead time use non-cancelled bookings; the source split and the
  reminder delivery use every booking in the range.
Nothing here sends a message or writes a row.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from saas import bookings as core

from ..config import Settings
from . import bookings as bookings_admin
from .validation import ServiceError

MAX_RANGE_DAYS = 366
PRESETS = (("today", "Today"), ("7d", "Last 7 days"), ("30d", "Last 30 days"), ("custom", "Custom"))
DEFAULT_PRESET = "30d"
MANUAL_SOURCES = ("dashboard", "phone", "walk_in")
TOP_SERVICES = 5
_NOT_CANCELLED = "status <> 'cancelled'"
_SCOPE = "tenant_id = app.current_tenant_id() and tenant_id = %s"


def resolve_range(args: Any, today: date) -> dict[str, Any]:
    """The range asked for by ``?range=`` (and ``from``/``to`` for custom). A bad custom range
    comes back with ``error`` set and no dates; the page then shows the message, not numbers."""
    key = args.get("range") if args.get("range") in dict(PRESETS) else DEFAULT_PRESET
    first = last = today
    error = None
    if key == "7d":
        first = today - timedelta(days=6)
    elif key == "30d":
        first = today - timedelta(days=29)
    elif key == "custom":
        raw_from, raw_to = bookings_admin._parse_day(args.get("from")), bookings_admin._parse_day(args.get("to"))  # noqa: SLF001
        if raw_from is None or raw_to is None:
            error = "Choose both a first and a last day for a custom range."
        elif raw_to < raw_from:
            error = "The last day must not be before the first day."
        elif (raw_to - raw_from).days + 1 > MAX_RANGE_DAYS:
            error = f"A custom range can cover at most {MAX_RANGE_DAYS} days."
        else:
            first, last = raw_from, raw_to
    return {"key": key, "first": None if error else first, "last": None if error else last,
            "error": error, "from_value": args.get("from") or "", "to_value": args.get("to") or "",
            "days": 0 if error else (last - first).days + 1}


def _width(share: float) -> int:
    """A ``bar-w-N`` step (the stylesheet has no inline widths): 0..100 in steps of 5."""
    return max(0, min(100, int(round(share * 100 / 5.0)) * 5))


def _bars(rows: list[dict[str, Any]], key: str) -> None:
    top = max((r[key] for r in rows), default=0)
    for row in rows:
        row["width"] = _width(row[key] / top) if top else 0


def lead_label(seconds: float | None) -> str:
    if seconds is None:
        return ""
    minutes = int(round(seconds / 60))
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    if days:
        return f"{days} d {hours} h" if hours else f"{days} d"
    if hours:
        return f"{hours} h {mins} min" if mins else f"{hours} h"
    return f"{mins} min"


def _available_minutes(cursor: Any, tenant_id: str, tz: Any, first: date, last: date,
                       start: datetime, end: datetime) -> dict[str, int]:
    """Working minutes per staff id inside ``[start, end)``, time off and closures removed."""
    cursor.execute(
        f"select staff_id, weekday, start_time, end_time, effective_from, effective_to "
        f"from public.booking_working_hours where {_SCOPE} "
        "and (effective_to is null or effective_to >= %s) "
        "and (effective_from is null or effective_from <= %s)", (tenant_id, first, last))
    hours: dict[str, list[dict[str, Any]]] = {}
    for sid, weekday, start_time, end_time, eff_from, eff_to in cursor.fetchall():
        hours.setdefault(str(sid), []).append(
            {"weekday": weekday, "start_time": start_time, "end_time": end_time,
             "effective_from": eff_from, "effective_to": eff_to})
    cursor.execute(
        f"select staff_id, start_at, end_at from public.booking_time_off where {_SCOPE} "
        "and start_at < %s and end_at > %s", (tenant_id, end, start))
    closures: list[tuple[datetime, datetime]] = []
    off: dict[str, list[tuple[datetime, datetime]]] = {}
    for sid, off_start, off_end in cursor.fetchall():
        (off.setdefault(str(sid), []) if sid is not None else closures).append((off_start, off_end))
    out: dict[str, int] = {}
    for sid, rows in hours.items():
        blocks = core.merge_intervals(closures + off.get(sid, []))
        total = timedelta()
        day = first
        while day <= last:
            free = core.subtract_intervals(core.working_intervals_utc(tz, day, rows), blocks)
            total += sum((b - a for a, b in free), timedelta())
            day += timedelta(days=1)
        out[sid] = int(total.total_seconds() // 60)
    return out


def insights(settings: Settings, tenant_id: str, first: date, last: date) -> dict[str, Any]:
    """Every card for the days ``first``..``last`` inclusive, in the business timezone."""
    def work(cursor: Any) -> dict[str, Any]:
        cfg = core.load_settings(cursor)
        if not cfg.enabled:
            raise ServiceError("Bookings are not enabled for this business.", 409)
        tz = cfg.tzinfo
        start = core.local_to_utc(datetime.combine(first, datetime.min.time()), tz)
        end = core.local_to_utc(datetime.combine(last + timedelta(days=1), datetime.min.time()), tz)
        window = (tenant_id, start, end)
        in_range = f"{_SCOPE} and start_at >= %s and start_at < %s"

        cursor.execute(
            "select count(*), count(*) filter (where status = 'completed'), "
            "count(*) filter (where status = 'cancelled'), "
            "count(*) filter (where status = 'no_show') "
            f"from public.bookings where {in_range}", window)
        total, completed, cancelled, no_show = (int(n) for n in cursor.fetchone())
        outcomes = completed + no_show

        cursor.execute(f"select count(*) from public.bookings where {_SCOPE} "
                       "and created_at >= %s and created_at < %s", window)
        created = int(cursor.fetchone()[0])

        cursor.execute(
            f"select service_id, max(service_name), count(*) from public.bookings "
            f"where {in_range} and {_NOT_CANCELLED} group by service_id "
            "order by count(*) desc, max(service_name), service_id limit %s",
            window + (TOP_SERVICES,))
        services = [{"name": n, "count": int(c)} for _, n, c in cursor.fetchall()]
        _bars(services, "count")

        cursor.execute(
            "select extract(hour from start_at at time zone %s)::int as h, count(*) "
            f"from public.bookings where {in_range} and {_NOT_CANCELLED} group by h order by h",
            (cfg.timezone,) + window)
        by_hour = {int(h): int(c) for h, c in cursor.fetchall()}
        hours = []
        if by_hour:
            hours = [{"hour": h, "label": f"{h:02d}:00", "count": by_hour.get(h, 0)}
                     for h in range(min(by_hour), max(by_hour) + 1)]
            _bars(hours, "count")

        cursor.execute(
            "select count(*), avg(extract(epoch from greatest(start_at - created_at, "
            f"interval '0'))) from public.bookings where {in_range} and {_NOT_CANCELLED}", window)
        lead_count, lead_seconds = cursor.fetchone()
        lead_seconds = float(lead_seconds) if lead_seconds is not None else None

        cursor.execute(f"select source, count(*) from public.bookings where {in_range} "
                       "group by source", window)
        by_source = {s: int(c) for s, c in cursor.fetchall()}
        source_rows = [
            {"label": "WhatsApp assistant", "count": by_source.get("whatsapp_ai", 0)},
            {"label": "Entered by the team (dashboard, phone, walk-in)",
             "count": sum(by_source.get(s, 0) for s in MANUAL_SOURCES)},
            {"label": "Other (API)", "count": sum(c for s, c in by_source.items()
                                                   if s != "whatsapp_ai" and s not in MANUAL_SOURCES)}]
        source_rows = [r for r in source_rows if r["label"] != "Other (API)" or r["count"]]
        for row in source_rows:
            row["percent"] = round(row["count"] * 100 / total) if total else 0
        _bars(source_rows, "count")

        cursor.execute(
            "select r.status, count(*) from public.booking_reminders r "
            "join public.bookings b on b.id = r.booking_id and b.tenant_id = r.tenant_id "
            "where r.tenant_id = app.current_tenant_id() and r.tenant_id = %s "
            "and b.tenant_id = app.current_tenant_id() and b.start_at >= %s and b.start_at < %s "
            "and r.recipient_type = 'customer' and r.status in ('sent', 'failed', 'unknown') "
            "group by r.status", window)
        delivery = {s: int(c) for s, c in cursor.fetchall()}
        reminders = {"sent": delivery.get("sent", 0), "failed": delivery.get("failed", 0),
                     "unknown": delivery.get("unknown", 0)}
        reminders["total"] = sum(reminders.values())

        cursor.execute(
            f"select staff_id, coalesce(sum(duration_minutes), 0) from public.bookings "
            f"where {in_range} and {_NOT_CANCELLED} group by staff_id", window)
        booked = {str(s): int(m) for s, m in cursor.fetchall()}
        available = _available_minutes(cursor, tenant_id, tz, first, last, start, end)
        cursor.execute(f"select id, display_name, is_active from public.booking_staff where {_SCOPE} "
                       "order by sort_order, display_name, id", (tenant_id,))
        staff = []
        for sid, name, active in cursor.fetchall():
            sid = str(sid)
            if not (active or booked.get(sid) or available.get(sid)):
                continue
            row = {"name": name, "booked": booked.get(sid, 0), "available": available.get(sid, 0)}
            row["percent"] = round(row["booked"] * 100 / row["available"]) if row["available"] else None
            row["width"] = _width(min(1.0, row["booked"] / row["available"])) if row["available"] else 0
            staff.append(row)

        return {
            "tz_name": cfg.timezone, "first": first, "last": last, "total": total, "created": created,
            "completed": completed, "cancelled": cancelled, "no_show": no_show,
            "no_show_rate": round(no_show * 100 / outcomes, 1) if outcomes else None,
            "outcomes": outcomes, "staff": staff, "services": services, "hours": hours,
            "lead_label": lead_label(lead_seconds), "lead_count": int(lead_count),
            "sources": source_rows, "reminders": reminders}

    return bookings_admin._run(settings, tenant_id, work)  # noqa: SLF001
