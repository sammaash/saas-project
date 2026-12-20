"""Monthly usage counters (T1032): AI replies, broadcast recipients, bookings.

Counted per tenant per calendar month **in the tenant's timezone**, exactly once per event: each
event carries a stable ``event_key`` (a message id, recipient id or booking id) and
``public.tenant_usage_events`` has ``UNIQUE (tenant_id, metric, event_key)``, so a retry or a
duplicate webhook is ignored by the database.

Counting NEVER breaks the flow it observes: ``record`` swallows every error (and does nothing at
all while migration 0066 is absent). Limits are SOFT: nothing here stops a customer being
served; the dashboard warns at 80% and 100% and shows the overage to the platform admin.
Counting happens whether or not PLAN_ENFORCEMENT is on.

T1048: the only thing a limit ever stops is the AI, at 150% of the AI-reply limit (``ai_paused``);
it fails open and is always off while PLAN_ENFORCEMENT is off.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import plans
from .tenant_context import tenant_transaction

logger = logging.getLogger("saas.usage")

AI_REPLIES = "ai_replies"
BROADCAST_RECIPIENTS = "broadcast_recipients"
BOOKINGS = "bookings"
METRICS = (AI_REPLIES, BROADCAST_RECIPIENTS, BOOKINGS)
#: A usage KIND that is logged but is not one of the metered plan limits (T1036, migration 0068):
#: one row per lead-qualification AI call. Never part of METRICS, so it is never summed against
#: the AI-reply allowance and never shown on the usage card.
LEAD_EXTRACTIONS = "lead_extractions"
#: metric -> the plan limit key it is measured against.
LIMIT_FOR_METRIC = {AI_REPLIES: plans.AI_REPLIES, BROADCAST_RECIPIENTS: plans.BROADCAST_RECIPIENTS,
                    BOOKINGS: plans.BOOKINGS}
LABELS = {AI_REPLIES: "AI replies", BROADCAST_RECIPIENTS: "Broadcast recipients",
          BOOKINGS: "Bookings"}

WARN_AT = 0.8
DEFAULT_ZONE = "Africa/Nairobi"

_ABSENT_UNTIL = 0.0
_ABSENT_LOCK = threading.Lock()
_ABSENT_RECHECK_SECONDS = 60.0


def _zone(name: Any) -> ZoneInfo:
    try:
        return ZoneInfo(str(name or DEFAULT_ZONE))
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return ZoneInfo("UTC")


def period_for(instant: datetime, zone_name: Any) -> str:
    """``YYYY-MM`` of ``instant`` in the tenant's timezone (naive instants are UTC)."""
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    local = instant.astimezone(_zone(zone_name))
    return f"{local.year:04d}-{local.month:02d}"


def reset_date(instant: datetime, zone_name: Any) -> date:
    """The first day of the NEXT month in the tenant's timezone (when counters reset)."""
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    local = instant.astimezone(_zone(zone_name))
    year, month = (local.year + 1, 1) if local.month == 12 else (local.year, local.month + 1)
    return date(year, month, 1)


def _missing(error: Exception) -> bool:
    return getattr(error, "sqlstate", None) in ("42P01", "42703")


def counters_available() -> bool:
    return time.monotonic() >= _ABSENT_UNTIL


def _mark_absent() -> None:
    global _ABSENT_UNTIL
    with _ABSENT_LOCK:
        _ABSENT_UNTIL = time.monotonic() + _ABSENT_RECHECK_SECONDS


def reset_availability() -> None:
    global _ABSENT_UNTIL
    with _ABSENT_LOCK:
        _ABSENT_UNTIL = 0.0


def _tenant_zone_name(cursor: Any) -> str | None:
    cursor.execute("select timezone from public.tenant_settings "
                   "where tenant_id = app.current_tenant_id()")
    row = cursor.fetchone()
    return row[0] if row else None


def record_in(cursor: Any, metric: str, event_key: str, *, at: datetime | None = None,
              qty: int = 1) -> bool:
    """Count one event inside an open tenant transaction. True when newly counted, False when
    this ``event_key`` was already counted. Raises on database errors (see ``record``)."""
    if metric not in METRICS and metric != LEAD_EXTRACTIONS:
        raise KeyError(f"unknown usage metric: {metric}")
    if not event_key:
        raise ValueError("event_key is required for exactly-once counting")
    when = at or datetime.now(timezone.utc)
    period = period_for(when, _tenant_zone_name(cursor))
    cursor.execute(
        "insert into public.tenant_usage_events (tenant_id, metric, period, event_key, qty, "
        "occurred_at) values (app.current_tenant_id(), %s, %s, %s, %s, %s) "
        "on conflict (tenant_id, metric, event_key) do nothing",
        (metric, period, str(event_key)[:200], int(qty), when))
    return cursor.rowcount == 1


def record_in_safely(cursor: Any, metric: str, event_key: str, *, at: datetime | None = None
                     ) -> bool:
    """``record_in`` inside the caller's transaction behind a savepoint: a missing table (before
    0066) or any other counting error rolls back only the savepoint and never fails the caller."""
    if not counters_available():
        return False
    try:
        cursor.execute("savepoint usage_count")
        counted = record_in(cursor, metric, event_key, at=at)
        cursor.execute("release savepoint usage_count")
        return counted
    except Exception as error:  # noqa: BLE001
        try:
            cursor.execute("rollback to savepoint usage_count")
        except Exception:  # noqa: BLE001
            raise error from None
        if _missing(error):
            _mark_absent()
        else:
            logger.warning("usage count failed metric=%s error=%s", metric, type(error).__name__)
        return False


def record(tenant_id: str, metric: str, event_key: str, url: str | None = None, *,
           at: datetime | None = None, qty: int = 1) -> bool:
    """Count one event in its own transaction. NEVER raises: counting must not break the flow
    it observes. Returns True only when newly counted."""
    if not tenant_id or not counters_available():
        return False
    try:
        with tenant_transaction(tenant_id, url) as cursor:
            return record_in(cursor, metric, event_key, at=at, qty=qty)
    except Exception as error:  # noqa: BLE001
        if _missing(error):
            _mark_absent()  # before 0066: counters are off
        else:
            logger.warning("usage count failed tenant=%s metric=%s error=%s", tenant_id, metric,
                           type(error).__name__)
        return False


def used(cursor: Any, metric: str, period: str) -> int:
    cursor.execute("select coalesce(sum(qty), 0) from public.tenant_usage_events "
                   "where tenant_id = app.current_tenant_id() and metric = %s and period = %s",
                   (metric, period))
    return int(cursor.fetchone()[0])


# --- T1048: pause the AI at 150% of the plan's AI-reply limit ---------------------------------
EXTRA_MIN = 1
EXTRA_MAX = 100_000
REASON_MAX = 500
_WARNED: set[str] = set()


@dataclass(frozen=True)
class PauseState:
    """Whether a tenant's AI is paused this month, and the figures behind the decision."""

    paused: bool = False
    used: int = 0
    threshold: int | None = None   # floor(limit x 1.5) + extras; None = unlimited / unknown
    period: str | None = None
    resets_on: date | None = None
    limit: int | None = None
    extra: int = 0
    enforced: bool = False
    readable: bool = True          # False when a counter could not be read (fail open)


def _warn_once(key: str, message: str, *args: Any) -> None:
    if key in _WARNED:
        return
    _WARNED.add(key)
    logger.warning(message, *args)


def reset_warnings() -> None:
    _WARNED.clear()


def extras_total(cursor: Any, metric: str, period: str) -> int:
    cursor.execute("select coalesce(sum(amount), 0) from public.tenant_usage_extras "
                   "where tenant_id = app.current_tenant_id() and metric = %s and period = %s",
                   (metric, period))
    return int(cursor.fetchone()[0])


def _pause_figures(cursor: Any, now: datetime) -> PauseState:
    """The pause decision inside an open tenant transaction. Raises on any read error."""
    info = plans.read_plan(cursor)
    limit = info.limit(plans.AI_REPLIES)
    zone_name = _tenant_zone_name(cursor)
    period = period_for(now, zone_name)
    resets = reset_date(now, zone_name)
    if limit is None:
        return PauseState(period=period, resets_on=resets, enforced=True)
    count = used(cursor, AI_REPLIES, period)
    extra = extras_total(cursor, AI_REPLIES, period)
    threshold = plans.ai_pause_threshold(limit) + extra
    return PauseState(paused=count >= threshold, used=count, threshold=threshold, period=period,
                      resets_on=resets, limit=limit, extra=extra, enforced=True)


def ai_paused(tenant_id: str, url: str | None = None, *, now: datetime | None = None
              ) -> PauseState:
    """THE check: is this tenant's AI paused for the month?

    paused  <=>  PLAN_ENFORCEMENT on AND the plan's AI-reply limit is not unlimited AND
                 AI replies used this period >= floor(limit x 1.5) + extra replies this period.
    The period is the tenant's own timezone month, as for every other counter.

    FAILS OPEN: with enforcement off nothing is read at all; if the counters or the extras table
    cannot be read (0066 / 0071 absent, database error) the AI is NOT paused and one warning is
    logged per process. A counting fault must never silence the bot.
    """
    if not plans.enforcement_enabled():
        return PauseState()
    when = now or datetime.now(timezone.utc)
    try:
        with tenant_transaction(tenant_id, url) as cursor:
            return _pause_figures(cursor, when)
    except Exception as error:  # noqa: BLE001 - fail open, always
        _warn_once("ai_paused:" + ("missing" if _missing(error) else type(error).__name__),
                   "AI pause check could not read usage counters (%s); AI left running",
                   "table missing" if _missing(error) else type(error).__name__)
        return PauseState(enforced=True, readable=False)


def add_extra_replies(tenant_id: str, url: str | None, amount: Any, reason: Any,
                      created_by: str | None, *, now: datetime | None = None,
                      on_recorded: Any = None) -> dict[str, Any]:
    """Record extra AI replies for the tenant's CURRENT period (admin only; additive).

    Raises ``ValueError`` (message safe to show) on bad input and ``LookupError`` when migration
    0071 is not applied. Billing stays manual: nothing is charged.

    ``on_recorded(entry)`` (e.g. the audit write) runs INSIDE the same transaction after the
    insert: if it raises, the grant is rolled back, so no grant is committed unaudited."""
    try:
        qty = int(str(amount).strip())
    except (TypeError, ValueError):
        raise ValueError("Enter a whole number of extra replies.") from None
    if not EXTRA_MIN <= qty <= EXTRA_MAX:
        raise ValueError(f"Extra replies must be between {EXTRA_MIN:,} and {EXTRA_MAX:,}.")
    text = " ".join(str(reason or "").split())
    if not text:
        raise ValueError("A reason is required.")
    if len(text) > REASON_MAX:
        raise ValueError(f"The reason must be at most {REASON_MAX} characters.")
    when = now or datetime.now(timezone.utc)
    try:
        with tenant_transaction(tenant_id, url) as cursor:
            period = period_for(when, _tenant_zone_name(cursor))
            cursor.execute(
                "insert into public.tenant_usage_extras (tenant_id, metric, period, amount, "
                "reason, created_by) values (app.current_tenant_id(), %s, %s, %s, %s, %s)",
                (AI_REPLIES, period, qty, text, str(created_by)[:100] if created_by else None))
            if on_recorded is not None:
                on_recorded({"period": period, "amount": qty, "reason": text})
    except Exception as error:  # noqa: BLE001
        if _missing(error):
            raise LookupError("Extra replies are not available yet.") from error
        raise
    return {"period": period, "amount": qty, "reason": text}


def extra_entries(cursor: Any, period: str, limit: int = 20) -> list[dict[str, Any]]:
    cursor.execute("select amount, reason, created_by, created_at from public.tenant_usage_extras "
                   "where tenant_id = app.current_tenant_id() and metric = %s and period = %s "
                   "order by created_at desc limit %s", (AI_REPLIES, period, limit))
    return [{"amount": int(r[0]), "reason": r[1], "created_by": r[2], "created_at": r[3]}
            for r in cursor.fetchall()]


def state_for(used_count: int, limit: int | None) -> str:
    """``ok`` | ``unlimited`` | ``warn`` (>= 80%) | ``full`` (== 100%) | ``over`` (> 100%)."""
    if limit is None:
        return "unlimited"
    if limit == 0:
        return "over" if used_count > 0 else "off"
    if used_count > limit:
        return "over"
    if used_count == limit:
        return "full"
    return "warn" if used_count >= limit * WARN_AT else "ok"


def _count(cursor: Any, sql: str) -> int:
    cursor.execute(sql)
    return int(cursor.fetchone()[0])


def summary(tenant_id: str, url: str | None = None, *, now: datetime | None = None
            ) -> dict[str, Any]:
    """Everything the Usage card and the soft-limit warnings need, for ONE tenant.

    Raises on a plan/database error (callers decide how to degrade). Counters read as zero while
    0066 is absent."""
    now = now or datetime.now(timezone.utc)
    with tenant_transaction(tenant_id, url) as cursor:
        info = plans.read_plan(cursor)
        zone_name = _tenant_zone_name(cursor)
        period = period_for(now, zone_name)
        rows: list[dict[str, Any]] = []
        for metric in METRICS:
            try:
                cursor.execute("savepoint usage_read")
                count = used(cursor, metric, period)
                cursor.execute("release savepoint usage_read")
            except Exception as error:  # noqa: BLE001
                if not _missing(error):
                    raise
                cursor.execute("rollback to savepoint usage_read")
                count = 0
            limit = info.limit(LIMIT_FOR_METRIC[metric])
            rows.append({"metric": metric, "label": LABELS[metric], "used": count,
                         "limit": limit, "state": state_for(count, limit),
                         "overage": max(0, count - limit) if limit is not None else 0})
        ai_limit = info.limit(plans.AI_REPLIES)
        extras_ok, extra, entries = True, 0, []
        try:
            cursor.execute("savepoint extras_read")
            extra = extras_total(cursor, AI_REPLIES, period)
            entries = extra_entries(cursor, period)
            cursor.execute("release savepoint extras_read")
        except Exception as error:  # noqa: BLE001
            if not _missing(error):
                raise
            cursor.execute("rollback to savepoint extras_read")
            extras_ok = False
        caps = [
            {"key": plans.SEATS, "label": "Team seats", "limit": info.limit(plans.SEATS),
             "used": _count(cursor, "select count(*) from public.tenant_users "
                                    "where tenant_id = app.current_tenant_id() "
                                    "and status in ('active', 'invited')")},
            {"key": plans.CATALOGUE_PRODUCTS, "label": "Catalogue products",
             "limit": info.limit(plans.CATALOGUE_PRODUCTS),
             "used": _count(cursor, "select count(*) from public.products "
                                    "where tenant_id = app.current_tenant_id()")},
        ]
        try:
            cursor.execute("savepoint spec_read")
            caps.append({"key": plans.BOOKING_SPECIALISTS, "label": "Booking specialists",
                         "limit": info.limit(plans.BOOKING_SPECIALISTS),
                         "used": _count(cursor, "select count(*) from public.booking_staff "
                                                "where tenant_id = app.current_tenant_id()")})
            cursor.execute("release savepoint spec_read")
        except Exception as error:  # noqa: BLE001
            if not _missing(error):
                raise
            cursor.execute("rollback to savepoint spec_read")
    ai_used = next(r["used"] for r in rows if r["metric"] == AI_REPLIES)
    base = plans.ai_pause_threshold(ai_limit)
    pause_at = None if base is None else base + extra
    pause = {"limit": ai_limit, "pause_at": pause_at, "base_pause_at": base, "extra": extra,
             "extras_available": extras_ok, "extra_entries": entries,
             # Mirrors ai_paused(): fail open, so an unreadable extras table never shows "paused".
             "paused": bool(plans.enforcement_enabled() and extras_ok and pause_at is not None
                            and ai_used >= pause_at),
             "would_pause": bool(extras_ok and pause_at is not None and ai_used >= pause_at)}
    for cap in caps:
        cap["state"] = state_for(cap["used"], cap["limit"])
    return {"plan": info, "period": period, "resets_on": reset_date(now, zone_name),
            "metrics": rows, "caps": caps, "enforced": plans.enforcement_enabled(),
            "extra_replies_price": info.extra_replies_price, "ai_pause": pause,
            "overage": {r["metric"]: r["overage"] for r in rows if r["overage"]}}


def warnings(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Soft-limit notices for the tenant owner: one per metric at 80% (warn) or 100%+ (full/over).
    Nothing is blocked; the text says customers are still served."""
    out = []
    pause = data.get("ai_pause") or {}
    for row in data["metrics"]:
        if row["metric"] == AI_REPLIES and pause.get("paused"):
            out.append({"metric": row["metric"], "level": "paused", **row})
        elif row["state"] in ("warn", "full", "over"):
            out.append({"metric": row["metric"], "level": "warn" if row["state"] == "warn"
                        else "limit", **row})
    return out
