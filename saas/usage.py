"""Monthly usage counters (T1032): AI replies, broadcast recipients, bookings.

Counted per tenant per calendar month **in the tenant's timezone**, exactly once per event: each
event carries a stable ``event_key`` (a message id, recipient id or booking id) and
``public.tenant_usage_events`` has ``UNIQUE (tenant_id, metric, event_key)``, so a retry or a
duplicate webhook is ignored by the database.

Counting NEVER breaks the flow it observes: ``record`` swallows every error (and does nothing at
all while migration 0066 is absent). Limits are SOFT: nothing here stops a customer being
served; the dashboard warns at 80% and 100% and shows the overage to the platform admin.
Counting happens whether or not PLAN_ENFORCEMENT is on.
"""

from __future__ import annotations

import logging
import threading
import time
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
    for cap in caps:
        cap["state"] = state_for(cap["used"], cap["limit"])
    return {"plan": info, "period": period, "resets_on": reset_date(now, zone_name),
            "metrics": rows, "caps": caps, "enforced": plans.enforcement_enabled(),
            "extra_replies_price": info.extra_replies_price,
            "overage": {r["metric"]: r["overage"] for r in rows if r["overage"]}}


def warnings(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Soft-limit notices for the tenant owner: one per metric at 80% (warn) or 100%+ (full/over).
    Nothing is blocked; the text says customers are still served."""
    out = []
    for row in data["metrics"]:
        if row["state"] in ("warn", "full", "over"):
            out.append({"metric": row["metric"], "level": "warn" if row["state"] == "warn"
                        else "limit", **row})
    return out
