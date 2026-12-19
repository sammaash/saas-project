"""Reply-time metrics for live WhatsApp conversations (T1034). Read-only: no writes, no migration.

Everything comes from rows the platform already stores (``public.messages`` and
``public.handover_requests``). One tenant transaction per call; every statement carries BOTH
``tenant_id = app.current_tenant_id()`` (row-level security context) and an explicit
``tenant_id = %s`` predicate. Only timestamps and conversation ids are returned: no customer name,
phone number or message text is selected.

Definitions (also printed on the page):

* **Turn.** A turn starts at the first customer message that has no reply yet. Further customer
  messages before a reply belong to the same turn, so the wait counts from the first of them.
* **AI reply time.** The turn ends at the next outbound ``assistant`` message in the same
  conversation that reached Meta (``provider_message_id`` is set). A failed, suppressed or unsent
  reply is not an answer.
* **Staff reply time.** From ``handover_requests.created_at`` to the first outbound ``staff``
  message (that reached Meta) in the same conversation after it. A customer turn that starts
  while a handover is open, or while the AI was paused (the AI tried to answer and was
  suppressed, the conversation is paused/human with no reply, or staff answered it first), is a
  staff turn, never an AI turn. A paused turn with no handover request is measured from the
  customer's first message.
* **Unanswered.** No reply after 15 minutes (AI) or 4 hours (staff). A turn that has no reply yet
  but is still inside that time is "waiting" and is left out of every figure.
* **Not a reply.** System messages, broadcasts, templates, and automation sends (quotation
  follow-ups, restock offers, booking reminders) are ignored, and an outbound message only counts
  when a customer turn is waiting for it.
* **Days** are the day the turn started, in the business timezone.
* Shares are of answered turns. Percentiles use the nearest-rank method.

Replies that arrive more than ``REPLY_HORIZON`` after the end of the range are not looked for.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from saas.tenant_context import tenant_transaction

from ..config import Settings
from .validation import ServiceError

MAX_RANGE_DAYS = 90
PERIOD_CHOICES = (7, 30, 90)
DEFAULT_PERIOD = 7
AI_UNANSWERED_AFTER = timedelta(minutes=15)
STAFF_UNANSWERED_AFTER = timedelta(hours=4)
AI_SLOW_SECONDS = 30
STAFF_SLOW_SECONDS = 15 * 60
SLOWEST_LIMIT = 10
#: How far past the end of the range a reply is looked for.
REPLY_HORIZON = timedelta(days=2)
DEFAULT_ZONE = "Africa/Nairobi"

_SCOPE = "tenant_id = app.current_tenant_id() and tenant_id = %s"

#: Outbound rows that are not replies: templates (broadcasts and the inbox template send) and the
#: automation sends that are recorded as ``assistant`` messages.
_NOT_AUTOMATION_TEMPLATE = """
  and (@m.direction = 'inbound' or @m.message_type <> 'template')
  and not exists (select 1 from public.quotation_followups q
                  where q.message_id = @m.id and q.tenant_id = @m.tenant_id)
  and not exists (select 1 from public.restock_subscriptions r
                  where (r.message_id = @m.id or r.offer_message_id = @m.id) and r.tenant_id = @m.tenant_id)
  and not exists (select 1 from public.booking_reminders b
                  where b.message_id = @m.id and b.tenant_id = @m.tenant_id)
  and not exists (select 1 from public.broadcast_recipients br
                  where br.message_id = @m.id and br.tenant_id = @m.tenant_id)
"""


def _not_automation(alias: str) -> str:
    return _NOT_AUTOMATION_TEMPLATE.replace("@m.", alias + ".")


# --------------------------------------------------------------------------- range / zone helpers
def resolve_period(raw: Any, today: date) -> dict[str, Any]:
    """``?days=7|30|90`` (anything else means 7) as an inclusive local date range ending today."""
    try:
        days = int(raw)
    except (TypeError, ValueError):
        days = DEFAULT_PERIOD
    if days not in PERIOD_CHOICES:
        days = DEFAULT_PERIOD
    return {"days": days, "first": today - timedelta(days=days - 1), "last": today}


def _zone(name: Any) -> ZoneInfo:
    try:
        return ZoneInfo(str(name or DEFAULT_ZONE))
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_ZONE)


def _local_midnight_utc(day: date, zone: ZoneInfo) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(timezone.utc)


def _check_range(first: date, last: date) -> None:
    if last < first:
        raise ServiceError("The last day must not be before the first day.", 400)
    if (last - first).days + 1 > MAX_RANGE_DAYS:
        raise ServiceError(f"A range can cover at most {MAX_RANGE_DAYS} days.", 400)


# --------------------------------------------------------------------------- pure computation
def _percentile(sorted_values: list[float], fraction: float) -> float:
    """Nearest-rank percentile of an ascending list (the list must not be empty)."""
    rank = max(1, math.ceil(fraction * len(sorted_values)))
    return sorted_values[rank - 1]


def _median(sorted_values: list[float]) -> float:
    middle = len(sorted_values) // 2
    if len(sorted_values) % 2:
        return sorted_values[middle]
    return (sorted_values[middle - 1] + sorted_values[middle]) / 2


def _figures(waits: list[float], unanswered: int, slow_after: int) -> dict[str, Any]:
    """The figures for one group of turns. ``waits`` are answered turns, in seconds."""
    ordered = sorted(waits)
    answered = len(ordered)
    over = sum(1 for w in ordered if w > slow_after)
    return {
        "turns": answered + unanswered, "answered": answered, "unanswered": unanswered,
        "median": _median(ordered) if ordered else None,
        "p90": _percentile(ordered, 0.9) if ordered else None,
        "slowest": ordered[-1] if ordered else None,
        "over_count": over,
        "over_share": over / answered if answered else None,
        "under_share": (answered - over) / answered if answered else None,
    }


def _owner_by_handover(started: datetime, windows: list[tuple[datetime, datetime | None]]) -> bool:
    return any(created <= started and (resolved is None or started < resolved)
               for created, resolved in windows)


def compute(rows: list[dict[str, Any]], handovers: list[dict[str, Any]], *, zone: ZoneInfo,
            first: date, last: date, now: datetime) -> dict[str, Any]:
    """Turn the stored rows into the figures. Pure: no database, no clock.

    ``rows``: ``conversation_id, direction, sender_type, at, delivered (bool), suppressed (bool),
    ai_mode`` for customer/assistant/staff messages, any order.
    ``handovers``: ``id, conversation_id, created_at, resolved_at`` (any date; only those created
    inside the range produce a staff wait).
    """
    start = _local_midnight_utc(first, zone)
    end = _local_midnight_utc(last + timedelta(days=1), zone)

    by_conversation: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_conversation[str(row["conversation_id"])].append(row)
    windows: dict[str, list[tuple[datetime, datetime | None]]] = defaultdict(list)
    for h in handovers:
        if h.get("conversation_id") is not None:
            windows[str(h["conversation_id"])].append((h["created_at"], h.get("resolved_at")))

    ai_turns: list[dict[str, Any]] = []     # {conversation_id, started, ended|None}
    staff_turns: list[dict[str, Any]] = []
    for conversation_id, messages in by_conversation.items():
        messages.sort(key=lambda r: r["at"])
        open_turn: dict[str, Any] | None = None
        for msg in messages:
            if msg["sender_type"] == "customer" and msg["direction"] == "inbound":
                if open_turn is None:
                    open_turn = {"conversation_id": conversation_id, "started": msg["at"],
                                 "paused": False, "ai_mode": msg.get("ai_mode")}
            elif open_turn is not None and msg["direction"] == "outbound":
                if msg["sender_type"] == "assistant" and msg.get("suppressed"):
                    open_turn["paused"] = True          # the AI tried to answer and was held back
                elif msg["delivered"] and msg["sender_type"] in ("assistant", "staff"):
                    open_turn["ended"] = msg["at"]
                    open_turn["replier"] = msg["sender_type"]
                    _file_turn(open_turn, windows[conversation_id], ai_turns, staff_turns)
                    open_turn = None
        if open_turn is not None:                        # still no reply
            open_turn["ended"] = None
            open_turn["replier"] = None
            _file_turn(open_turn, windows[conversation_id], ai_turns, staff_turns)

    # Handover waits: created_at -> first staff message after it in the same conversation.
    handover_waits: list[dict[str, Any]] = []
    for h in handovers:
        if h.get("conversation_id") is None or not (start <= h["created_at"] < end):
            continue
        replies = [m["at"] for m in by_conversation.get(str(h["conversation_id"]), ())
                   if m["direction"] == "outbound" and m["sender_type"] == "staff"
                   and m["delivered"] and m["at"] > h["created_at"]]
        handover_waits.append({"conversation_id": str(h["conversation_id"]),
                               "started": h["created_at"], "ended": min(replies, default=None)})

    ai_items = _classify(ai_turns, start, end, now, AI_UNANSWERED_AFTER)
    staff_items = _classify(staff_turns + handover_waits, start, end, now, STAFF_UNANSWERED_AFTER)
    return {
        "first": first, "last": last, "ai": _group(ai_items, zone, first, last, AI_SLOW_SECONDS),
        "staff": _group(staff_items, zone, first, last, STAFF_SLOW_SECONDS),
        "slowest_ai": _slowest(ai_items, now), "slowest_staff": _slowest(staff_items, now),
    }


def _file_turn(turn: dict[str, Any], windows: list[tuple[datetime, datetime | None]],
               ai_turns: list, staff_turns: list) -> None:
    if _owner_by_handover(turn["started"], windows):
        return          # measured by the handover request itself, not as a second staff turn
    staff_owned = (turn["paused"] or turn["replier"] == "staff"
                   or (turn["replier"] is None and turn.get("ai_mode") in ("paused", "human")))
    if staff_owned and any(turn["started"] <= created and (turn["ended"] is None or created <= turn["ended"])
                           for created, _ in windows):
        return          # the request that raised the handover: the handover wait already covers it
    (staff_turns if staff_owned else ai_turns).append(turn)


def _classify(turns: list[dict[str, Any]], start: datetime, end: datetime, now: datetime,
              limit: timedelta) -> list[dict[str, Any]]:
    """Keep turns that started in the range; mark each answered / unanswered / waiting."""
    items = []
    for turn in turns:
        if not (start <= turn["started"] < end):
            continue
        ended = turn.get("ended")
        if ended is not None:
            state, seconds = "answered", max(0.0, (ended - turn["started"]).total_seconds())
        else:
            waited = max(0.0, (now - turn["started"]).total_seconds())
            state, seconds = ("unanswered" if waited > limit.total_seconds() else "waiting"), waited
        items.append({"conversation_id": turn["conversation_id"], "started": turn["started"],
                      "state": state, "seconds": seconds})
    return items


def _group(items: list[dict[str, Any]], zone: ZoneInfo, first: date, last: date,
           slow_after: int) -> dict[str, Any]:
    days: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        days[item["started"].astimezone(zone).date()].append(item)
    daily = []
    day = first
    while day <= last:
        daily.append({"day": day, **_period_figures(days.get(day, []), slow_after)})
        day += timedelta(days=1)
    return {"total": _period_figures(items, slow_after), "daily": daily}


def _period_figures(items: list[dict[str, Any]], slow_after: int) -> dict[str, Any]:
    waits = [i["seconds"] for i in items if i["state"] == "answered"]
    figures = _figures(waits, sum(1 for i in items if i["state"] == "unanswered"), slow_after)
    figures["waiting"] = sum(1 for i in items if i["state"] == "waiting")
    return figures


def _slowest(items: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """The slowest waits, an unanswered turn counting its wait so far. Waiting turns are skipped."""
    ranked = [i for i in items if i["state"] != "waiting"]
    ranked.sort(key=lambda i: (-i["seconds"], i["started"]))
    return [{"conversation_id": i["conversation_id"], "started": i["started"],
             "seconds": i["seconds"], "answered": i["state"] == "answered"}
            for i in ranked[:SLOWEST_LIMIT]]


# --------------------------------------------------------------------------- formatting
def duration_label(seconds: float | None) -> str:
    """``6 s``, ``12 min``, ``3 h 5 min``, ``2 d 4 h``; empty for no value."""
    if seconds is None:
        return ""
    total = int(round(seconds))
    if total < 60:
        return f"{total} s"
    minutes = int(round(total / 60))
    if minutes < 60:
        return f"{minutes} min"
    hours, mins = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {mins} min" if mins else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if hours else f"{days} d"


def percent_label(share: float | None) -> str:
    return "" if share is None else f"{int(round(share * 100))}%"


def card_text(data: dict[str, Any]) -> str:
    """``Replies: AI median 6 s · 92% under 30 s · staff median 12 min`` (parts without data drop)."""
    ai, staff = data["ai"]["total"], data["staff"]["total"]
    parts = []
    if ai["median"] is not None:
        parts.append(f"AI median {duration_label(ai['median'])}")
        parts.append(f"{percent_label(ai['under_share'])} under {AI_SLOW_SECONDS} s")
    if staff["median"] is not None:
        parts.append(f"staff median {duration_label(staff['median'])}")
    return "Replies: " + " · ".join(parts) if parts else ""


# --------------------------------------------------------------------------- database
def _load(cursor: Any, tenant_id: str, first: date, last: date) -> tuple[ZoneInfo, list, list]:
    cursor.execute(f"select timezone from public.tenant_settings where {_SCOPE}", (tenant_id,))
    found = cursor.fetchone()
    zone = _zone(found[0] if found else None)
    start = _local_midnight_utc(first, zone)
    end = _local_midnight_utc(last + timedelta(days=1), zone)

    # Conversation-driven so the (tenant_id, conversation_id, received_at) index serves the
    # message lookup: only conversations that had a customer message in the range, or a handover
    # request raised in the range, are read (a handover can be answered by staff although its
    # customer message came before the range).
    # ``anchor`` is the send time of the conversation's last real reply before the range. Messages
    # are read from there on, so a customer turn that was already open when the range began (no
    # matter how long before) keeps its true start instead of being cut off by a fixed lookback.
    # ``at`` is the time the message happened: received_at for customer messages, created_at (the
    # time the reply was recorded for sending) for assistant and staff replies.
    # A reply "reached the customer" only with a provider_message_id and no failed delivery.
    at = "case when m.direction = 'inbound' then m.received_at else m.created_at end"
    cursor.execute(
        f"""
        with active as (
          select distinct m.conversation_id
          from public.messages m
          where m.tenant_id = app.current_tenant_id() and m.tenant_id = %s
            and m.direction = 'inbound' and m.sender_type = 'customer'
            and (m.payload ->> 'imported_from') is distinct from 'history'
            and m.received_at >= %s and m.received_at < %s
          union
          select h.conversation_id
          from public.handover_requests h
          where h.tenant_id = app.current_tenant_id() and h.tenant_id = %s
            and h.conversation_id is not null
            and h.created_at >= %s and h.created_at < %s),
        anchored as (
          select a.conversation_id,
                 (select max(p.created_at) from public.messages p
                  where p.tenant_id = app.current_tenant_id() and p.tenant_id = %s
                    and p.conversation_id = a.conversation_id
                    and p.direction = 'outbound' and p.sender_type in ('assistant', 'staff')
                    and p.provider_message_id is not null
                    and (p.payload ->> 'imported_from') is distinct from 'history'
                    and coalesce(p.delivery_status, '') <> 'failed'
                    and p.created_at < %s
                    {_not_automation("p")}) as anchor
          from active a)
        select m.conversation_id, m.direction, m.sender_type, {at} as at,
               m.provider_message_id is not null and coalesce(m.delivery_status, '') <> 'failed',
               m.suppression_reason is not null or m.dispatch_state = 'suppressed',
               c.ai_mode
        from anchored a
        join public.messages m on m.conversation_id = a.conversation_id
        join public.conversations c on c.id = m.conversation_id and c.tenant_id = m.tenant_id
        where m.tenant_id = app.current_tenant_id() and m.tenant_id = %s
          and c.tenant_id = app.current_tenant_id()
          and ({at}) >= coalesce(a.anchor, '-infinity'::timestamptz)
          and ({at}) < %s
          and m.sender_type in ('customer', 'assistant', 'staff')
          and (m.payload ->> 'imported_from') is distinct from 'history'
          and ((m.direction = 'inbound' and m.sender_type = 'customer')
               or (m.direction = 'outbound' and m.sender_type in ('assistant', 'staff')))
        """ + _not_automation("m") + f" order by m.conversation_id, {at}, m.id",
        (tenant_id, start, end, tenant_id, start, end, tenant_id, start, tenant_id,
         end + REPLY_HORIZON))
    rows = [{"conversation_id": r[0], "direction": r[1], "sender_type": r[2], "at": r[3],
             "delivered": bool(r[4]), "suppressed": bool(r[5]), "ai_mode": r[6]}
            for r in cursor.fetchall()]

    cursor.execute(
        f"select id, conversation_id, created_at, resolved_at from public.handover_requests "
        f"where {_SCOPE} and conversation_id is not null and created_at < %s "
        "and (resolved_at is null or resolved_at >= %s) order by created_at",
        (tenant_id, end, start))
    handovers = [{"id": r[0], "conversation_id": r[1], "created_at": r[2], "resolved_at": r[3]}
                 for r in cursor.fetchall()]
    return zone, rows, handovers


def _fetch(settings: Settings, tenant_id: str, first: date | None, last: date | None,
           moment: datetime, days: int | None = None) -> dict[str, Any]:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        if days is not None:     # "the last N days" needs the business timezone to know today
            cursor.execute(f"select timezone from public.tenant_settings where {_SCOPE}",
                           (str(tenant_id),))
            found = cursor.fetchone()
            last = moment.astimezone(_zone(found[0] if found else None)).date()
            first = last - timedelta(days=days - 1)
        _check_range(first, last)
        zone, rows, handovers = _load(cursor, str(tenant_id), first, last)
    data = compute(rows, handovers, zone=zone, first=first, last=last, now=moment)
    data["tz_name"] = zone.key
    return data


def response_times(settings: Settings, tenant_id: str, first: date, last: date,
                   *, now: datetime | None = None) -> dict[str, Any]:
    """Every figure for the local days ``first``..``last`` inclusive (at most 90 days)."""
    return _fetch(settings, tenant_id, first, last, now or datetime.now(timezone.utc))


def last_days(settings: Settings, tenant_id: str, days: int,
              *, now: datetime | None = None) -> dict[str, Any]:
    """The figures for the last ``days`` local days including today (7, 30 or 90)."""
    return _fetch(settings, tenant_id, None, None, now or datetime.now(timezone.utc), days=days)


def last_seven_days(settings: Settings, tenant_id: str,
                    *, now: datetime | None = None) -> dict[str, Any]:
    """The 7-day figures for the overview card and the platform-admin row."""
    data = last_days(settings, tenant_id, 7, now=now)
    data["text"] = card_text(data)
    return data
