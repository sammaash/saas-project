"""Bookings core service (Phase 1): availability, create / cancel / reschedule / status changes.

Single source of truth for booking tables (docs/booking/BOOKING_SYSTEM_ARCHITECTURE.md, section 3
to 5). Nothing else reads or writes them. Everything is gated behind the tenant configuration flag
``configuration.bookings.enabled`` (default **false**): with the flag off every entry point raises
:class:`BookingsDisabled` before touching a booking table, and no other module imports this one,
so behaviour for existing tenants is unchanged.

Time model
----------
* Working hours are local wall-clock times in ``tenant_settings.timezone``; every instant stored or
  returned is an aware UTC ``datetime``. Each local date is converted on its own with
  ``zoneinfo`` (never "add 24 h"), so DST is handled per date. Local times that do not exist (the
  spring-forward gap) are clamped to the first instant after the gap; ambiguous local times
  (fall-back) take the first occurrence.
* A booking blocks ``[start_at, end_at + buffer_after)``; only ``buffer_after`` is used, so adjacent
  buffers are never double counted. The database derives ``end_at`` and ``blocked_until``.

Concurrency (defence in depth)
------------------------------
1. ``create`` / ``reschedule`` row-lock the staff member(s) (``select ... for update`` in a
   deterministic id order, so two transactions cannot deadlock), bounded by the session
   ``lock_timeout`` (``db_errors.apply_session_limits``); a lock or deadlock timeout is :class:`Busy`.
2. Availability is re-validated *inside* the lock with the same functions that produce slots.
3. The exclusion constraint ``bookings_no_overlap`` (SQLSTATE 23P01) is the backstop; it is
   translated to :class:`SlotUnavailable`.
4. ``(tenant_id, idempotency_key)`` is unique; a replay returns the existing booking.
5. ``bookings.version`` is an optimistic lock for reschedule and status changes.

Tenant isolation: every statement filters on ``app.current_tenant_id()`` (RLS enforces the same);
the tenant id only ever comes from the server, never from a slot token or a request body.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import zoneinfo
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterator, Sequence
from uuid import UUID

from . import booking_reminders, db_errors, plans, usage
from .tenant_context import tenant_transaction

UTC = timezone.utc

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class BookingError(Exception):
    """Base class. ``code`` is a stable machine-readable reason."""

    code = "booking_error"

    def __init__(self, message: str | None = None):
        super().__init__(message or self.code)


class PlanLimitReached(BookingError):
    """A hard plan cap (booking specialists) stops a NEW row; the message is safe to show."""

    code = "plan_limit_reached"


class BookingsDisabled(BookingError):
    code = "bookings_disabled"


class BookingNotFound(BookingError):
    code = "not_found"


class InvalidInput(BookingError):
    code = "invalid_input"


class NotAllowed(BookingError):
    """The actor may not perform this change (the route maps it to 403)."""

    code = "not_allowed"


class SlotUnavailable(BookingError):
    code = "slot_unavailable"


class OutsideBookingWindow(BookingError):
    code = "outside_booking_window"


class ServiceInactive(BookingError):
    code = "service_inactive"


class StaffUnavailable(BookingError):
    code = "staff_unavailable"


class InvalidTransition(BookingError):
    code = "invalid_transition"


class StaleVersion(BookingError):
    code = "stale_version"


class Busy(BookingError):
    code = "busy"


class CancellationCutoff(BookingError):
    code = "cancellation_cutoff"


class IdempotencyConflict(BookingError):
    code = "idempotency_conflict"


class InvalidSlotToken(BookingError):
    code = "invalid_slot_token"


class DuplicateName(BookingError):
    code = "duplicate_name"


class DuplicateLink(BookingError):
    code = "duplicate_link"


class ScheduleOverlap(InvalidInput):
    code = "schedule_overlap"


class ScheduleConflict(InvalidInput):
    code = "schedule_conflict"


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ACTOR_TYPES = ("customer", "staff", "owner", "system", "ai_flow")
SOURCES = ("whatsapp_ai", "dashboard", "walk_in", "phone", "api")
#: Sources entered by a person at the business: no minimum notice, no slot-grid requirement.
STAFF_SOURCES = ("dashboard", "walk_in", "phone")
BLOCKING_STATUSES = ("pending", "confirmed")
TRANSITIONS = {
    "pending": ("confirmed", "cancelled"),
    "confirmed": ("completed", "no_show", "cancelled"),
    "completed": ("no_show",),
    "no_show": ("completed",),
    "cancelled": (),
}
_UNSET: Any = object()   # "argument not given" (None is a real value for some)
MAX_RANGE_DAYS = 62
SLOT_TOKEN_TTL_SECONDS = 600
SLOT_TOKEN_VERSION = 1
_REFERENCE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"

DEFAULT_GRANULARITY_MINUTES = 15
DEFAULT_MIN_NOTICE_MINUTES = 60
DEFAULT_MAX_ADVANCE_DAYS = 60
DEFAULT_CANCELLATION_CUTOFF_HOURS = 2


@dataclass(frozen=True)
class Actor:
    """Who performs an action. ``user_id`` is the dashboard user, when there is one."""

    type: str
    user_id: str | None = None

    def __post_init__(self) -> None:
        if self.type not in ACTOR_TYPES:
            raise InvalidInput(f"unknown actor type {self.type!r}")

    @property
    def is_customer_side(self) -> bool:
        return self.type in ("customer", "ai_flow")

    @property
    def cancelled_by_type(self) -> str:
        if self.is_customer_side:
            return "customer"
        return "system" if self.type == "system" else "staff"


@dataclass(frozen=True)
class BookingSettings:
    enabled: bool
    timezone: str
    slot_granularity_minutes: int = DEFAULT_GRANULARITY_MINUTES
    min_notice_minutes: int = DEFAULT_MIN_NOTICE_MINUTES
    max_advance_days: int = DEFAULT_MAX_ADVANCE_DAYS
    cancellation_cutoff_hours: int = DEFAULT_CANCELLATION_CUTOFF_HOURS
    auto_confirm: bool = True
    #: Reminder send window, minutes after local midnight (Phase 3a, inclusive).
    send_window: tuple[int, int] = booking_reminders.DEFAULT_WINDOW
    #: Staff alerts and the daily schedule (Phase 3b, ``staff_alerts.enabled``; default off).
    staff_alerts: bool = False
    #: Phase 5a (D-4): when true a staff login sees and acts only on bookings assigned to its own
    #: staff profile. Default false = every member sees every calendar. Owners are never limited.
    staff_see_own_only: bool = False
    #: Phase 5b (0063): hours after completion the follow-up is due (1-72, default 3).
    followup_after_hours: int = booking_reminders.DEFAULT_FOLLOWUP_HOURS

    @property
    def tzinfo(self) -> zoneinfo.ZoneInfo:
        return _zone(self.timezone)


@dataclass(frozen=True)
class Slot:
    start_at: datetime  # aware UTC
    end_at: datetime  # start + duration (buffer not included)
    service_id: str
    staff_id: str | None  # None = "any specialist"
    token: str


# ---------------------------------------------------------------------------
# Configuration (the feature flag)
# ---------------------------------------------------------------------------


def bookings_enabled(configuration: Any) -> bool:
    """True only for the explicit ``configuration.bookings.enabled: true`` opt-in."""
    if not isinstance(configuration, dict):
        return False
    bookings = configuration.get("bookings")
    return isinstance(bookings, dict) and bookings.get("enabled") is True


#: Inclusive bounds of each stored booking setting (the dashboard validates against the same table).
SETTINGS_BOUNDS = {
    "slot_granularity_minutes": (5, 60),
    "min_notice_minutes": (0, 43200),
    "max_advance_days": (1, 730),
    "cancellation_cutoff_hours": (0, 720),
}
BUSINESS_MODELS = ("products", "services", "hybrid")


def business_model(configuration: Any) -> str:
    """``configuration.business_model``; anything unknown is the default, ``products``."""
    value = configuration.get("business_model") if isinstance(configuration, dict) else None
    return value if value in BUSINESS_MODELS else "products"


def bookings_visible(configuration: Any) -> bool:
    """Whether the dashboard shows the Bookings area: flag on AND a model that sells appointments."""
    return bookings_enabled(configuration) and business_model(configuration) != "products"


def _bounded(value: Any, default: int, low: int, high: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        number = int(str(value).strip()) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default
    return number if low <= number <= high else default


def parse_settings(configuration: Any, timezone_name: str | None) -> BookingSettings:
    """Validated settings; anything unreadable falls back to the documented default."""
    section = configuration.get("bookings") if isinstance(configuration, dict) else None
    section = section if isinstance(section, dict) else {}
    return BookingSettings(
        enabled=bookings_enabled(configuration),
        timezone=timezone_name or "Africa/Nairobi",
        slot_granularity_minutes=_bounded(
            section.get("slot_granularity_minutes"), DEFAULT_GRANULARITY_MINUTES,
            *SETTINGS_BOUNDS["slot_granularity_minutes"]),
        min_notice_minutes=_bounded(
            section.get("min_notice_minutes"), DEFAULT_MIN_NOTICE_MINUTES,
            *SETTINGS_BOUNDS["min_notice_minutes"]),
        max_advance_days=_bounded(
            section.get("max_advance_days"), DEFAULT_MAX_ADVANCE_DAYS,
            *SETTINGS_BOUNDS["max_advance_days"]),
        cancellation_cutoff_hours=_bounded(
            section.get("cancellation_cutoff_hours"), DEFAULT_CANCELLATION_CUTOFF_HOURS,
            *SETTINGS_BOUNDS["cancellation_cutoff_hours"]),
        auto_confirm=section.get("auto_confirm") is not False,
        send_window=booking_reminders.parse_window(configuration),
        staff_alerts=booking_reminders.staff_alerts_enabled(configuration),
        staff_see_own_only=section.get("staff_see_own_only") is True,
        followup_after_hours=booking_reminders.followup_after_hours(configuration),
    )


def _zone(name: str) -> zoneinfo.ZoneInfo:
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        raise InvalidInput(f"unknown tenant timezone {name!r}") from None


# ---------------------------------------------------------------------------
# Pure time arithmetic (no database): the availability matrix is tested against these
# ---------------------------------------------------------------------------

Interval = tuple[datetime, datetime]


def _aware_utc(value: datetime, field: str = "datetime") -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise InvalidInput(f"{field} must be a timezone-aware datetime")
    return value.astimezone(UTC)


def local_to_utc(local: datetime, tz: zoneinfo.ZoneInfo) -> datetime:
    """UTC instant of a naive local wall-clock time.

    Ambiguous times (fall-back) take the first occurrence (``fold=0``). A time that does not exist
    (spring-forward gap) is clamped to the first real instant after the gap.
    """
    naive = local.replace(tzinfo=None)
    first = naive.replace(tzinfo=tz, fold=0).astimezone(UTC)
    if first.astimezone(tz).replace(tzinfo=None) == naive:
        return first
    # Gap: fold=0 uses the pre-transition offset (a later instant), fold=1 the post-transition
    # one (an earlier instant); the transition lies between them. Find it to the minute.
    earlier = naive.replace(tzinfo=tz, fold=1).astimezone(UTC)
    probe = earlier
    offset_after = naive.replace(tzinfo=tz, fold=1).utcoffset()
    while probe.astimezone(tz).utcoffset() != offset_after and probe < first:
        probe += timedelta(minutes=1)
    return probe


def working_intervals_utc(
    tz: zoneinfo.ZoneInfo, day: date, rows: Sequence[dict[str, Any]]
) -> list[Interval]:
    """UTC working intervals of one staff member for one local date."""
    out: list[Interval] = []
    for row in rows:
        if int(row["weekday"]) != day.isoweekday():
            continue
        if row.get("effective_from") and day < row["effective_from"]:
            continue
        if row.get("effective_to") and day > row["effective_to"]:
            continue
        start = local_to_utc(datetime.combine(day, row["start_time"]), tz)
        end = local_to_utc(datetime.combine(day, row["end_time"]), tz)
        if end > start:
            out.append((start, end))
    return merge_intervals(out)


def merge_intervals(intervals: Sequence[Interval]) -> list[Interval]:
    merged: list[Interval] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def subtract_intervals(base: Sequence[Interval], blocks: Sequence[Interval]) -> list[Interval]:
    """``base`` minus ``blocks`` (both half-open); the result is sorted and non-empty pieces only."""
    result = list(base)
    for b_start, b_end in sorted(blocks):
        next_result: list[Interval] = []
        for start, end in result:
            if b_end <= start or b_start >= end:
                next_result.append((start, end))
                continue
            if b_start > start:
                next_result.append((start, b_start))
            if b_end < end:
                next_result.append((b_end, end))
        result = next_result
    return result


def slots_in_free_interval(
    window: Interval,
    free: Sequence[Interval],
    *,
    duration: timedelta,
    buffer: timedelta,
    granularity: timedelta,
) -> list[datetime]:
    """Start instants on the grid anchored at ``window`` start whose ``[s, s + D + B)`` fits in ``free``."""
    starts: list[datetime] = []
    need = duration + buffer
    anchor = window[0]
    for f_start, f_end in free:
        if f_end - f_start < need:
            continue
        # First grid point at or after f_start.
        steps = max(0, -(-(f_start - anchor) // granularity))
        s = anchor + steps * granularity
        while s + need <= f_end:
            if s >= f_start:
                starts.append(s)
            s += granularity
    return starts


def compute_day_slots(
    *,
    tz: zoneinfo.ZoneInfo,
    day: date,
    working_hours: Sequence[dict[str, Any]],
    time_off: Sequence[Interval],
    busy: Sequence[Interval],
    duration_minutes: int,
    buffer_minutes: int,
    granularity_minutes: int,
    now: datetime,
    min_notice_minutes: int,
    max_advance_days: int,
) -> list[datetime]:
    """Bookable start instants (UTC) for one staff member on one local date."""
    duration = timedelta(minutes=duration_minutes)
    buffer = timedelta(minutes=buffer_minutes)
    granularity = timedelta(minutes=granularity_minutes)
    earliest = now + timedelta(minutes=min_notice_minutes)
    latest = now + timedelta(days=max_advance_days)
    blocks = list(time_off) + list(busy)
    result: list[datetime] = []
    for window in working_intervals_utc(tz, day, working_hours):
        free = subtract_intervals([window], blocks)
        for start in slots_in_free_interval(
            window, free, duration=duration, buffer=buffer, granularity=granularity
        ):
            if earliest <= start <= latest:
                result.append(start)
    return sorted(set(result))


# ---------------------------------------------------------------------------
# Signed slot tokens (opaque handle for UI / bot; NEVER an authorisation)
# ---------------------------------------------------------------------------


def _token_secret(secret: str | bytes | None) -> bytes:
    value = secret or os.environ.get("BOOKING_SLOT_TOKEN_SECRET") or os.environ.get("PLATFORM_SECRET_KEY")
    if not value or len(value) < 16:
        raise InvalidSlotToken("no slot token secret configured")
    return value if isinstance(value, bytes) else value.encode("utf-8")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def make_slot_token(
    tenant_id: str, service_id: str, staff_id: str | None, start_at: datetime, *,
    secret: str | bytes | None = None, now: datetime | None = None,
    ttl_seconds: int = SLOT_TOKEN_TTL_SECONDS,
) -> str:
    issued = _aware_utc(now or datetime.now(UTC), "now")
    payload = {
        "v": SLOT_TOKEN_VERSION, "t": str(tenant_id), "sv": str(service_id),
        "st": str(staff_id) if staff_id else "*",
        "a": _aware_utc(start_at, "start_at").strftime("%Y-%m-%dT%H:%M:%SZ"),
        "x": int((issued + timedelta(seconds=ttl_seconds)).timestamp()),
    }
    body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig = _b64(hmac.new(_token_secret(secret), body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{sig}"


@dataclass(frozen=True)
class SlotRef:
    service_id: str
    staff_id: str | None
    start_at: datetime


def verify_slot_token(
    token: str, tenant_id: str, *, secret: str | bytes | None = None, now: datetime | None = None
) -> SlotRef:
    """Check signature, expiry and tenant. A token only names a slot; ``create_booking`` re-validates."""
    try:
        body, sig = str(token).split(".", 1)
        expected = _b64(hmac.new(_token_secret(secret), body.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            raise InvalidSlotToken("bad signature")
        payload = json.loads(_unb64(body))
        if payload.get("v") != SLOT_TOKEN_VERSION:
            raise InvalidSlotToken("unsupported version")
        if str(payload["t"]) != str(tenant_id):
            raise InvalidSlotToken("token belongs to another tenant")
        if (now or datetime.now(UTC)).timestamp() > int(payload["x"]):
            raise InvalidSlotToken("expired")
        staff = payload["st"]
        return SlotRef(
            service_id=str(UUID(payload["sv"])),
            staff_id=None if staff == "*" else str(UUID(staff)),
            start_at=datetime.strptime(payload["a"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC),
        )
    except InvalidSlotToken:
        raise
    except (ValueError, KeyError, TypeError, AttributeError, binascii.Error, UnicodeError):
        raise InvalidSlotToken("malformed token") from None


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------


def _rows(cursor: Any) -> list[dict[str, Any]]:
    columns = [c.name for c in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def _one(cursor: Any) -> dict[str, Any] | None:
    rows = _rows(cursor)
    return rows[0] if rows else None


def _json(value: Any) -> Any:
    from psycopg.types.json import Jsonb  # noqa: PLC0415  (lazy optional dependency)

    return Jsonb(value)


@contextlib.contextmanager
def _session(tenant_id: str, cursor: Any | None, url: str | None) -> Iterator[Any]:
    """The caller's cursor (after proving it is scoped to ``tenant_id``) or a fresh transaction."""
    if cursor is not None:
        cursor.execute("select app.current_tenant_id()")
        current = cursor.fetchone()[0]
        if current is None or str(current) != str(tenant_id):
            raise InvalidInput("cursor is not scoped to the requested tenant")
        yield cursor
        return
    with tenant_transaction(str(tenant_id), url) as fresh:
        yield fresh


def _translate_db_error(error: Exception) -> BookingError | None:
    """Map PostgreSQL failures to typed errors; None means "not one of ours"."""
    sqlstate = getattr(error, "sqlstate", None)
    constraint = getattr(getattr(error, "diag", None), "constraint_name", None)
    if sqlstate == "23P01" and constraint == "bookings_no_overlap":
        return SlotUnavailable("that time is no longer available")
    if sqlstate == "23P01" and constraint == "booking_working_hours_no_overlap":
        return ScheduleOverlap("working hours overlap")
    if sqlstate in ("55P03", "57014", "40P01"):  # lock_not_available, query_canceled, deadlock
        return Busy("the schedule is busy; try again")
    if sqlstate == "23514" and constraint == "bookings_status_transition":
        return InvalidTransition("invalid status transition")
    if sqlstate == "23505" and constraint == "booking_services_name_key":
        return DuplicateName("a service with that name already exists")
    if sqlstate == "23505" and constraint == "booking_staff_user_unique":
        return DuplicateLink("that login is already linked to another specialist")
    if sqlstate == "23503" and constraint in ("booking_services_product_fk", "booking_staff_user_fk",
                                              "booking_service_staff_staff_fk",
                                              "booking_service_staff_service_fk",
                                              "booking_working_hours_staff_fk",
                                              "booking_time_off_staff_fk"):
        return InvalidInput("referenced record does not exist for this tenant")
    return None


@contextlib.contextmanager
def _translated() -> Iterator[None]:
    try:
        yield
    except BookingError:
        raise
    except Exception as error:  # noqa: BLE001
        mapped = _translate_db_error(error)
        if mapped is None:
            raise
        raise mapped from error


def load_settings(cursor: Any) -> BookingSettings:
    cursor.execute(
        "select timezone, configuration from public.tenant_settings "
        "where tenant_id = app.current_tenant_id()"
    )
    row = cursor.fetchone()
    if row is None:
        return BookingSettings(enabled=False, timezone="Africa/Nairobi")
    return parse_settings(row[1], row[0])


def _require_enabled(cursor: Any) -> BookingSettings:
    settings = load_settings(cursor)
    if not settings.enabled:
        raise BookingsDisabled("bookings are not enabled for this tenant")
    return settings


def _require_setup(cursor: Any) -> BookingSettings:
    """Guard for setup writes (services, specialists, hours, closures, settings, verification).

    Allowed while bookings are switched off, but only for a services or hybrid business: a
    products-only tenant with bookings off has no bookings area, so it is refused exactly as before
    (with bookings on the guard is the same as ``_require_enabled``). Everything
    customer-facing keeps using :func:`_require_enabled`."""
    cursor.execute(
        "select timezone, configuration from public.tenant_settings "
        "where tenant_id = app.current_tenant_id()"
    )
    row = cursor.fetchone()
    configuration = row[1] if row is not None else None
    settings = parse_settings(configuration, row[0] if row is not None else None)
    if not settings.enabled and business_model(configuration) == "products":
        raise BookingsDisabled("bookings are not available for this tenant's business model")
    return settings


def _now(now: datetime | None) -> datetime:
    return _aware_utc(now, "now") if now is not None else datetime.now(UTC)


def _uuid(value: Any, field: str) -> str:
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise InvalidInput(f"{field} must be a UUID") from None


def _event(cursor: Any, booking_id: str, event: str, actor: Actor, detail: dict[str, Any]) -> None:
    cursor.execute(
        "insert into public.booking_events (tenant_id, booking_id, event, actor_type, "
        "actor_user_id, detail) values (app.current_tenant_id(), %s, %s, %s, %s, %s)",
        (booking_id, event, actor.type, actor.user_id, _json(detail)),
    )


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value is not None else None


# ---------------------------------------------------------------------------
# Catalogue reads
# ---------------------------------------------------------------------------


def list_services(
    tenant_id: str, only_active: bool = True, *, cursor: Any = None, url: str | None = None,
    setup: bool = False,
) -> list[dict[str, Any]]:
    with _translated(), _session(tenant_id, cursor, url) as cur:
        (_require_setup if setup else _require_enabled)(cur)
        cur.execute(
            "select * from public.booking_services where tenant_id = app.current_tenant_id() "
            "and (%s or is_active) order by sort_order, name_normalized",
            (not only_active,),
        )
        return _rows(cur)


def get_tenant_basics(
    tenant_id: str, *, cursor: Any = None, url: str | None = None
) -> dict[str, Any]:
    """The tenant's ``timezone`` and ``currency`` (read-only; used to word customer-facing results)."""
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_enabled(cur)
        cur.execute("select timezone, currency from public.tenant_settings "
                    "where tenant_id = app.current_tenant_id()")
        row = cur.fetchone()
        if row is None:
            raise BookingNotFound("tenant settings not found")
        return {"timezone": row[0] or "Africa/Nairobi", "currency": row[1] or "KES"}


def find_customer_id(
    tenant_id: str, wa_id: str, *, cursor: Any = None, url: str | None = None
) -> str | None:
    """This tenant's customer id for a verified WhatsApp id, or None (never creates a customer)."""
    value = str(wa_id or "").strip()
    if not value or len(value) > 200:
        return None
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_enabled(cur)
        cur.execute("select id from public.customers where tenant_id = app.current_tenant_id() "
                    "and wa_id = %s", (value,))
        row = cur.fetchone()
        return str(row[0]) if row else None


def customer_booking_counts(
    tenant_id: str, customer_id: str, service_id: str, day_start: datetime, day_end: datetime,
    now: datetime, *, cursor: Any = None, url: str | None = None,
) -> tuple[int, int]:
    """``(created_in_day, open_future_for_service)`` for one customer (Bookings 4b-1 limits).

    ``created_in_day`` counts every booking the customer has created in ``[day_start, day_end)``
    whatever its status today (a cancelled booking was still a creation); ``open_future_for_service``
    counts that customer's pending or confirmed bookings of one service that start at or after
    ``now``. Read only and tenant-scoped; both filters are in SQL.
    """
    customer_id = _uuid(customer_id, "customer_id")
    service_id = _uuid(service_id, "service_id")
    day_start, day_end = _aware_utc(day_start, "day_start"), _aware_utc(day_end, "day_end")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_enabled(cur)
        cur.execute(
            "select count(*) filter (where created_at >= %s and created_at < %s), "
            "       count(*) filter (where service_id = %s and status in ('pending', 'confirmed') "
            "                          and start_at >= %s) "
            "  from public.bookings where tenant_id = app.current_tenant_id() and customer_id = %s",
            (day_start, day_end, service_id, _aware_utc(now, "now"), customer_id),
        )
        row = cur.fetchone()
        return int(row[0]), int(row[1])


def list_customer_upcoming(
    tenant_id: str, customer_id: str, now: datetime, *, limit: int = 25,
    cursor: Any = None, url: str | None = None,
) -> list[dict[str, Any]]:
    """One customer's pending or confirmed bookings that start at or after ``now``, soonest first
    (Bookings 4b-2: what the reschedule/cancel flow may offer). Read only; the tenant and the
    customer are both filtered in SQL, so another customer's booking can never be returned."""
    customer_id = _uuid(customer_id, "customer_id")
    now = _aware_utc(now, "now")
    limit = max(1, min(int(limit), 50))
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_enabled(cur)
        cur.execute(
            "select * from public.bookings where tenant_id = app.current_tenant_id() "
            "and customer_id = %s and status in ('pending', 'confirmed') and start_at >= %s "
            "order by start_at, id limit %s", (customer_id, now, limit))
        return _rows(cur)


def _key_applied(cursor: Any, booking_id: str, event: str, key: str | None) -> bool:
    """True when this booking already has ``event`` recorded under this idempotency key (a repeated
    cancel/reschedule request replays instead of acting twice)."""
    if key is None:
        return False
    cursor.execute(
        "select 1 from public.booking_events where tenant_id = app.current_tenant_id() "
        "and booking_id = %s and event = %s and detail->>'idempotency_key' = %s limit 1",
        (booking_id, event, key))
    return cursor.fetchone() is not None


def _check_key(key: str | None) -> str | None:
    if key is None:
        return None
    if not isinstance(key, str) or not 1 <= len(key) <= 200:
        raise InvalidInput("idempotency_key must be 1 to 200 characters")
    return key


def list_staff_for_service(
    tenant_id: str, service_id: str, *, cursor: Any = None, url: str | None = None
) -> list[dict[str, Any]]:
    service_id = _uuid(service_id, "service_id")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_enabled(cur)
        return _eligible_staff(cur, service_id)


def _eligible_staff(cursor: Any, service_id: str, staff_id: str | None = None) -> list[dict[str, Any]]:
    """Active staff assigned to an active service, with effective duration and price."""
    cursor.execute(
        "select st.id, st.display_name, st.sort_order, "
        "       coalesce(ss.duration_minutes, sv.duration_minutes) as duration_minutes, "
        "       sv.buffer_after_minutes, coalesce(ss.price, sv.price) as price, sv.name as service_name "
        "  from public.booking_service_staff ss "
        "  join public.booking_staff st on st.id = ss.staff_id and st.tenant_id = ss.tenant_id "
        "  join public.booking_services sv on sv.id = ss.service_id and sv.tenant_id = ss.tenant_id "
        " where ss.tenant_id = app.current_tenant_id() and ss.service_id = %s "
        "   and st.is_active and sv.is_active and (%s::uuid is null or st.id = %s::uuid) "
        " order by st.sort_order, st.id",
        (service_id, staff_id, staff_id),
    )
    return _rows(cursor)


def _service(cursor: Any, service_id: str) -> dict[str, Any]:
    cursor.execute(
        "select * from public.booking_services where id = %s and tenant_id = app.current_tenant_id()",
        (service_id,),
    )
    row = _one(cursor)
    if row is None:
        raise BookingNotFound("service not found")
    return row


# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------


def _load_context(
    cursor: Any, staff_ids: Sequence[str], range_start: datetime, range_end: datetime,
    exclude_booking_id: str | None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[Interval]], dict[str, list[Interval]]]:
    """The three range reads: working hours, time off, blocked ranges (per staff)."""
    ids = list(staff_ids)
    cursor.execute(
        "select staff_id, weekday, start_time, end_time, effective_from, effective_to "
        "  from public.booking_working_hours "
        " where tenant_id = app.current_tenant_id() and staff_id = any(%s::uuid[])",
        (ids,),
    )
    hours: dict[str, list[dict[str, Any]]] = {i: [] for i in ids}
    for row in _rows(cursor):
        hours[str(row["staff_id"])].append(row)

    cursor.execute(
        "select staff_id, start_at, end_at from public.booking_time_off "
        " where tenant_id = app.current_tenant_id() and start_at < %s and end_at > %s "
        "   and (staff_id is null or staff_id = any(%s::uuid[]))",
        (range_end, range_start, ids),
    )
    off: dict[str, list[Interval]] = {i: [] for i in ids}
    for row in _rows(cursor):
        targets = ids if row["staff_id"] is None else [str(row["staff_id"])]
        for target in targets:
            off[target].append((row["start_at"], row["end_at"]))

    cursor.execute(
        "select staff_id, start_at, blocked_until from public.bookings "
        " where tenant_id = app.current_tenant_id() and staff_id = any(%s::uuid[]) "
        "   and status in ('pending', 'confirmed') and start_at < %s and blocked_until > %s "
        "   and (%s::uuid is null or id <> %s::uuid)",
        (ids, range_end, range_start, exclude_booking_id, exclude_booking_id),
    )
    busy: dict[str, list[Interval]] = {i: [] for i in ids}
    for row in _rows(cursor):
        busy[str(row["staff_id"])].append((row["start_at"], row["blocked_until"]))
    return hours, off, busy


def _day_bounds_utc(tz: zoneinfo.ZoneInfo, first: date, last: date) -> Interval:
    return (
        local_to_utc(datetime.combine(first, time(0, 0)), tz) - timedelta(days=1),
        local_to_utc(datetime.combine(last, time(0, 0)), tz) + timedelta(days=2),
    )


def _service_window(settings: BookingSettings, service: dict[str, Any]) -> tuple[int, int]:
    notice = service.get("min_notice_minutes")
    advance = service.get("max_advance_days")
    return (
        settings.min_notice_minutes if notice is None else int(notice),
        settings.max_advance_days if advance is None else int(advance),
    )


def _availability(
    cursor: Any, settings: BookingSettings, service: dict[str, Any], staff: list[dict[str, Any]],
    first: date, last: date, now: datetime, exclude_booking_id: str | None = None,
    apply_notice: bool = True,
) -> dict[str, list[datetime]]:
    """Bookable start instants per staff id."""
    if not staff:
        return {}
    tz = settings.tzinfo
    range_start, range_end = _day_bounds_utc(tz, first, last)
    hours, off, busy = _load_context(
        cursor, [str(s["id"]) for s in staff], range_start, range_end, exclude_booking_id)
    notice, advance = _service_window(settings, service)
    if not apply_notice:
        notice = -10**7  # staff-entered bookings: no minimum notice (past starts handled by caller)
    result: dict[str, list[datetime]] = {}
    for member in staff:
        sid = str(member["id"])
        starts: list[datetime] = []
        day = first
        while day <= last:
            starts.extend(compute_day_slots(
                tz=tz, day=day, working_hours=hours[sid], time_off=off[sid], busy=busy[sid],
                duration_minutes=int(member["duration_minutes"]),
                buffer_minutes=int(member["buffer_after_minutes"]),
                granularity_minutes=settings.slot_granularity_minutes, now=now,
                min_notice_minutes=notice, max_advance_days=advance,
            ))
            day += timedelta(days=1)
        result[sid] = starts
    return result


def get_availability(
    tenant_id: str, service_id: str, date_from: date, date_to: date, staff_id: str | None = None,
    *, now: datetime | None = None, secret: str | bytes | None = None,
    exclude_booking_id: str | None = None, cursor: Any = None, url: str | None = None,
) -> list[Slot]:
    """Bookable slots (local dates ``date_from..date_to`` inclusive), each with a signed token.

    With ``staff_id=None`` ("any specialist") one slot per distinct start is returned with
    ``staff_id=None``; the staff member is allocated at booking time.
    """
    service_id = _uuid(service_id, "service_id")
    staff_id = _uuid(staff_id, "staff_id") if staff_id else None
    if not isinstance(date_from, date) or not isinstance(date_to, date) or isinstance(date_from, datetime):
        raise InvalidInput("date_from and date_to must be dates")
    if date_to < date_from or (date_to - date_from).days >= MAX_RANGE_DAYS:
        raise InvalidInput(f"date range must be 1..{MAX_RANGE_DAYS} days")
    current = _now(now)
    with _translated(), _session(tenant_id, cursor, url) as cur:
        settings = _require_enabled(cur)
        service = _service(cur, service_id)
        if not service["is_active"]:
            raise ServiceInactive("service is not active")
        staff = _eligible_staff(cur, service_id, staff_id)
        per_staff = _availability(cur, settings, service, staff, date_from, date_to, current,
                                  exclude_booking_id)
    durations = {str(s["id"]): int(s["duration_minutes"]) for s in staff}
    slots: list[Slot] = []
    if staff_id is None:
        starts: dict[datetime, int] = {}
        for sid, items in per_staff.items():
            for start in items:
                starts.setdefault(start, durations[sid])
        for start in sorted(starts):
            slots.append(_slot(tenant_id, service_id, None, start, starts[start], secret, current))
    else:
        for sid, items in per_staff.items():
            for start in items:
                slots.append(_slot(tenant_id, service_id, sid, start, durations[sid], secret, current))
    return slots


def _slot(tenant_id: str, service_id: str, staff_id: str | None, start: datetime, minutes: int,
          secret: str | bytes | None, now: datetime) -> Slot:
    return Slot(
        start_at=start, end_at=start + timedelta(minutes=minutes), service_id=service_id,
        staff_id=staff_id,
        token=make_slot_token(tenant_id, service_id, staff_id, start, secret=secret, now=now),
    )


def _fits_free_time(
    cursor: Any, settings: BookingSettings, member: dict[str, Any], start_at: datetime,
    exclude_booking_id: str | None,
) -> bool:
    """Does ``[start, start + D + B)`` sit inside one working interval, clear of time off and bookings?"""
    tz = settings.tzinfo
    local_day = start_at.astimezone(tz).date()
    range_start, range_end = _day_bounds_utc(tz, local_day, local_day)
    hours, off, busy = _load_context(cursor, [str(member["id"])], range_start, range_end,
                                     exclude_booking_id)
    sid = str(member["id"])
    need = timedelta(minutes=int(member["duration_minutes"]) + int(member["buffer_after_minutes"]))
    for window in working_intervals_utc(tz, local_day, hours[sid]):
        for f_start, f_end in subtract_intervals([window], off[sid] + busy[sid]):
            if f_start <= start_at and start_at + need <= f_end:
                return True
    return False


def _validate_slot(
    cursor: Any, settings: BookingSettings, service: dict[str, Any], member: dict[str, Any],
    start_at: datetime, source: str, now: datetime, exclude_booking_id: str | None = None,
) -> None:
    """Re-validate a requested start for one staff member (called inside the staff lock)."""
    if source in STAFF_SOURCES:
        if start_at < now - timedelta(minutes=settings.slot_granularity_minutes):
            raise OutsideBookingWindow("that time is in the past")
        if not _fits_free_time(cursor, settings, member, start_at, exclude_booking_id):
            raise SlotUnavailable("that time is outside working hours or already taken")
        return
    notice, advance = _service_window(settings, service)
    if start_at < now + timedelta(minutes=notice) or start_at > now + timedelta(days=advance):
        raise OutsideBookingWindow("that time is outside the allowed booking window")
    local_day = start_at.astimezone(settings.tzinfo).date()
    available = _availability(
        cursor, settings, service, [member], local_day, local_day, now, exclude_booking_id)
    if start_at not in set(available.get(str(member["id"]), [])):
        raise SlotUnavailable("that time is not available")


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------


def _lock_staff(cursor: Any, staff_ids: Sequence[str]) -> None:
    """Row-lock staff in id order (deterministic, so concurrent multi-staff locks cannot deadlock)."""
    ids = sorted(set(staff_ids))
    if not ids:
        return
    cursor.execute(
        "select id from public.booking_staff where tenant_id = app.current_tenant_id() "
        "and id = any(%s::uuid[]) order by id for update",
        (ids,),
    )
    if len(cursor.fetchall()) != len(ids):
        raise BookingNotFound("staff member not found")


def _new_reference() -> str:
    return "BK-" + "".join(secrets.choice(_REFERENCE_ALPHABET) for _ in range(6))


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


def _booking_by_key(cursor: Any, key: str) -> dict[str, Any] | None:
    cursor.execute(
        "select * from public.bookings where tenant_id = app.current_tenant_id() "
        "and idempotency_key = %s", (key,))
    return _one(cursor)


def _replay(cursor: Any, existing: dict[str, Any], customer_id: str, service_id: str,
            start_at: datetime, staff_id: str | None = None) -> dict[str, Any]:
    """Return the booking a key already created, or refuse a key reused for a different request.

    The comparison is against what was *originally requested* (the ``created`` event), not the
    booking's current state, so a booking that was later rescheduled still replays its own key.
    An explicit ``staff_id`` must match; ``None`` means "any specialist".
    """
    cursor.execute(
        "select detail from public.booking_events where tenant_id = app.current_tenant_id() "
        "and booking_id = %s and event = 'created' order by created_at, id limit 1",
        (str(existing["id"]),))
    row = cursor.fetchone()
    detail = (row[0] if row else None) or {}
    original_start = detail.get("start_at")
    original_staff = detail.get("staff_id") or str(existing["staff_id"])
    same = (str(existing["customer_id"]) == customer_id and str(existing["service_id"]) == service_id
            and (original_start is None or original_start == _iso(start_at))
            and (staff_id is None or original_staff == staff_id))
    if not same:
        raise IdempotencyConflict("this idempotency key was used for a different booking")
    return {**existing, "replayed": True}


def create_booking(
    tenant_id: str, customer_id: str, service_id: str | None, staff_id: str | None,
    start_at: datetime | None, source: str, idempotency_key: str, actor: Actor,
    notes: str | None = None, *, customer_note: str | None = None, conversation_id: str | None = None,
    slot_token: str | None = None, secret: str | bytes | None = None,
    now: datetime | None = None, cursor: Any = None, url: str | None = None,
) -> dict[str, Any]:
    """Create one booking. Returns the row plus ``replayed`` (True when the key was already used).

    ``staff_id=None`` allocates the eligible staff member with the fewest bookings that local day
    (ties: lowest ``sort_order``, then id). When ``slot_token`` is given it supplies (and must agree
    with) service, staff and start; it never replaces any validation.
    """
    current = _now(now)
    key = (idempotency_key or "").strip() if isinstance(idempotency_key, str) else ""
    if not 8 <= len(key) <= 200:
        raise InvalidInput("idempotency_key must be 8..200 characters")
    if source not in SOURCES:
        raise InvalidInput(f"unknown source {source!r}")
    customer_id = _uuid(customer_id, "customer_id")
    conversation_id = _uuid(conversation_id, "conversation_id") if conversation_id else None
    if customer_note is not None and len(customer_note) > 500:
        raise InvalidInput("customer_note must be at most 500 characters")
    if notes is not None and len(notes) > 2000:
        raise InvalidInput("notes must be at most 2000 characters")

    with _translated(), _session(tenant_id, cursor, url) as cur:
        # The enabled gate comes first: a disabled tenant always gets BookingsDisabled, even
        # with a malformed token or a missing token secret.
        settings = _require_enabled(cur)
        if slot_token is not None:
            ref = verify_slot_token(slot_token, tenant_id, secret=secret, now=current)
            for given, expected, label in ((service_id, ref.service_id, "service"),
                                           (staff_id, ref.staff_id, "staff"),
                                           (start_at, ref.start_at, "start")):
                if given is not None and (_aware_utc(given) if label == "start" else str(given)) != expected:
                    raise InvalidSlotToken(f"slot token does not match the requested {label}")
            service_id, staff_id, start_at = ref.service_id, ref.staff_id, ref.start_at
        if service_id is None or start_at is None:
            raise InvalidInput("service_id and start_at are required")
        service_id = _uuid(service_id, "service_id")
        staff_id = _uuid(staff_id, "staff_id") if staff_id else None
        start_at = _aware_utc(start_at, "start_at")
        existing = _booking_by_key(cur, key)
        if existing is not None:
            return _replay(cur, existing, customer_id, service_id, start_at, staff_id)

        service = _service(cur, service_id)
        if not service["is_active"]:
            raise ServiceInactive("service is not active")
        cur.execute(
            "select id from public.customers where id = %s and tenant_id = app.current_tenant_id()",
            (customer_id,))
        if cur.fetchone() is None:
            raise BookingNotFound("customer not found")
        if conversation_id is not None:
            cur.execute(
                "select 1 from public.conversations where id = %s and customer_id = %s "
                "and tenant_id = app.current_tenant_id()", (conversation_id, customer_id))
            if cur.fetchone() is None:
                raise BookingNotFound("conversation not found")
        candidates = _eligible_staff(cur, service_id, staff_id)
        if not candidates:
            raise StaffUnavailable("no eligible staff member for this service")

        # 1. Serialise on the staff rows (all candidates, in id order).
        _lock_staff(cur, [str(c["id"]) for c in candidates])

        # A concurrent request with the same key may have committed while we waited.
        existing = _booking_by_key(cur, key)
        if existing is not None:
            return _replay(cur, existing, customer_id, service_id, start_at, staff_id)

        if staff_id is None:
            candidates = _order_any_specialist(cur, settings, candidates, start_at)
        last_error: BookingError = SlotUnavailable("that time is not available")
        for member in candidates:
            try:
                # 2. Re-validate inside the lock.
                _validate_slot(cur, settings, service, member, start_at, source, current)
            except SlotUnavailable as error:
                last_error = error
                continue
            booking = _insert_booking(
                cur, settings, service, member, customer_id, conversation_id, start_at, source,
                key, actor, notes, customer_note)
            if booking is None:  # exclusion violation on the savepoint, or lost a key race
                existing = _booking_by_key(cur, key)
                if existing is not None:
                    return _replay(cur, existing, customer_id, service_id, start_at, staff_id)
                last_error = SlotUnavailable("that time is no longer available")
                continue
            return {**booking, "replayed": False}
        raise last_error


def _order_any_specialist(
    cursor: Any, settings: BookingSettings, candidates: list[dict[str, Any]], start_at: datetime
) -> list[dict[str, Any]]:
    tz = settings.tzinfo
    day = start_at.astimezone(tz).date()
    day_start = local_to_utc(datetime.combine(day, time(0, 0)), tz)
    day_end = local_to_utc(datetime.combine(day + timedelta(days=1), time(0, 0)), tz)
    cursor.execute(
        "select staff_id, count(*) from public.bookings "
        " where tenant_id = app.current_tenant_id() and staff_id = any(%s::uuid[]) "
        "   and status in ('pending', 'confirmed', 'completed') and start_at >= %s and start_at < %s "
        " group by staff_id",
        ([str(c["id"]) for c in candidates], day_start, day_end),
    )
    counts = {str(sid): int(n) for sid, n in cursor.fetchall()}
    return sorted(candidates, key=lambda c: (counts.get(str(c["id"]), 0), int(c["sort_order"]), str(c["id"])))


def _insert_booking(
    cursor: Any, settings: BookingSettings, service: dict[str, Any], member: dict[str, Any],
    customer_id: str, conversation_id: str | None, start_at: datetime, source: str, key: str,
    actor: Actor, notes: str | None, customer_note: str | None,
) -> dict[str, Any] | None:
    status = "confirmed" if settings.auto_confirm else "pending"
    duration = int(member["duration_minutes"])
    for _attempt in range(5):  # reference collisions are astronomically rare; retry anyway
        reference = _new_reference()
        cursor.execute("savepoint booking_insert")
        try:
            cursor.execute(
                "insert into public.bookings (tenant_id, reference, customer_id, conversation_id, "
                " service_id, staff_id, start_at, end_at, buffer_after_minutes, blocked_until, "
                " status, source, is_walk_in, service_name, duration_minutes, price, notes, "
                " customer_note, idempotency_key, confirmed_at, created_by) "
                "values (app.current_tenant_id(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                " %s, %s, %s, %s, %s, %s, %s, %s) returning *",
                (reference, customer_id, conversation_id, service["id"], member["id"], start_at,
                 start_at + timedelta(minutes=duration),  # overwritten by the trigger; same value
                 int(member["buffer_after_minutes"]),
                 start_at + timedelta(minutes=duration + int(member["buffer_after_minutes"])),
                 status, source, source == "walk_in", service["name"], duration,
                 member["price"], notes, customer_note, key,
                 datetime.now(UTC) if status == "confirmed" else None, actor.user_id),
            )
            booking = _one(cursor)
            cursor.execute("release savepoint booking_insert")
        except Exception as error:  # noqa: BLE001
            cursor.execute("rollback to savepoint booking_insert")
            sqlstate = getattr(error, "sqlstate", None)
            constraint = getattr(getattr(error, "diag", None), "constraint_name", None)
            if sqlstate == "23P01":
                return None
            if sqlstate == "23505" and constraint == "bookings_idempotency_key":
                return None
            if sqlstate == "23505" and constraint == "bookings_reference_key":
                continue
            raise
        assert booking is not None
        detail = {"start_at": _iso(booking["start_at"]), "staff_id": str(member["id"]),
                  "service_id": str(service["id"]), "source": source}
        _event(cursor, str(booking["id"]), "created", actor, detail)
        # Meter one booking per created booking (the booking id is the exactly-once key).
        usage.record_in_safely(cursor, usage.BOOKINGS, f"booking:{booking['id']}")
        booking_reminders.run_safely(cursor, booking_reminders.on_created, booking,
                                     settings.staff_alerts, settings.tzinfo, _now(None))
        if status == "confirmed":
            _event(cursor, str(booking["id"]), "confirmed", actor, {"auto": True})
            booking_reminders.run_safely(cursor, booking_reminders.on_confirmed, booking,
                                         settings.tzinfo, settings.send_window, _now(None))
        return booking
    raise BookingError("could not allocate a booking reference")


# ---------------------------------------------------------------------------
# Read / lifecycle
# ---------------------------------------------------------------------------


def get_booking(tenant_id: str, booking_id: str, *, cursor: Any = None, url: str | None = None
                ) -> dict[str, Any]:
    booking_id = _uuid(booking_id, "booking_id")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_enabled(cur)
        row = _fetch_booking(cur, booking_id)
        if row is None:
            raise BookingNotFound("booking not found")
        return row


def _fetch_booking(cursor: Any, booking_id: str, lock: bool = False) -> dict[str, Any] | None:
    cursor.execute(
        "select * from public.bookings where id = %s and tenant_id = app.current_tenant_id()"
        + (" for update" if lock else ""), (booking_id,))
    return _one(cursor)


def list_bookings(
    tenant_id: str, start: datetime, end: datetime, *, staff_id: str | None = None,
    status: str | None = None, customer_id: str | None = None, limit: int = 500,
    cursor: Any = None, url: str | None = None,
) -> list[dict[str, Any]]:
    """Bookings whose start falls in ``[start, end)``, oldest first."""
    start, end = _aware_utc(start, "start"), _aware_utc(end, "end")
    if end <= start or end - start > timedelta(days=MAX_RANGE_DAYS + 1):
        raise InvalidInput("range must be positive and at most 63 days")
    if status is not None and status not in TRANSITIONS:
        raise InvalidInput("unknown status")
    staff_id = _uuid(staff_id, "staff_id") if staff_id else None
    customer_id = _uuid(customer_id, "customer_id") if customer_id else None
    limit = max(1, min(int(limit), 1000))
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_enabled(cur)
        cur.execute(
            "select * from public.bookings where tenant_id = app.current_tenant_id() "
            "and start_at >= %s and start_at < %s "
            "and (%s::uuid is null or staff_id = %s::uuid) "
            "and (%s::text is null or status = %s::text) "
            "and (%s::uuid is null or customer_id = %s::uuid) order by start_at, id limit %s",
            (start, end, staff_id, staff_id, status, status, customer_id, customer_id, limit))
        return _rows(cur)


def _like_escape(text: str) -> str:
    return text.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def search_bookings(
    tenant_id: str, *, start: datetime | None = None, end: datetime | None = None,
    statuses: Sequence[str] | None = None, staff_id: str | None = None, source: str | None = None,
    customer_id: str | None = None, query: str | None = None,
    exclude_upcoming_from: datetime | None = None, newest_first: bool = False,
    limit: int = 25, offset: int = 0, cursor: Any = None, url: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Filtered, paginated bookings for the dashboard list: ``(rows, total)``.

    ``start`` / ``end`` bound ``start_at`` (``[start, end)``; either may be None). ``query`` matches
    the customer's name, phone digits or the booking reference. ``exclude_upcoming_from`` leaves out
    pending/confirmed bookings starting at or after that instant (the customer "history" view).
    Every statement is tenant-scoped; user text only ever reaches the database as parameters.
    """
    start = _aware_utc(start, "start") if start is not None else None
    end = _aware_utc(end, "end") if end is not None else None
    exclude_from = (_aware_utc(exclude_upcoming_from, "exclude_upcoming_from")
                    if exclude_upcoming_from is not None else None)
    statuses = list(statuses) if statuses else None
    if statuses is not None and any(s not in TRANSITIONS for s in statuses):
        raise InvalidInput("unknown status")
    if source is not None and source not in SOURCES:
        raise InvalidInput("unknown source")
    staff_id = _uuid(staff_id, "staff_id") if staff_id else None
    customer_id = _uuid(customer_id, "customer_id") if customer_id else None
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    text = (query or "").strip()[:80]
    like = f"%{_like_escape(text.lower())}%" if text else None
    digits = re.sub(r"\D", "", text)
    digit_like = f"%{digits}%" if len(digits) >= 3 else None
    where = (
        "b.tenant_id = app.current_tenant_id() "
        "and (%s::timestamptz is null or b.start_at >= %s) "
        "and (%s::timestamptz is null or b.start_at < %s) "
        "and (%s::text[] is null or b.status = any(%s::text[])) "
        "and (%s::uuid is null or b.staff_id = %s::uuid) "
        "and (%s::text is null or b.source = %s::text) "
        "and (%s::uuid is null or b.customer_id = %s::uuid) "
        "and (%s::timestamptz is null or not (b.status in ('pending', 'confirmed') "
        "     and b.start_at >= %s)) "
        "and (%s::text is null or upper(b.reference) like upper(%s) escape '!' or exists ("
        "     select 1 from public.customers c where c.id = b.customer_id "
        "     and c.tenant_id = app.current_tenant_id() and ("
        "       lower(coalesce(c.name, '')) like %s escape '!' "
        "       or (%s::text is not null and regexp_replace(coalesce(c.phone_normalized, c.wa_id), "
        "           '[^0-9]', '', 'g') like %s))))"
    )
    params = (start, start, end, end, statuses, statuses, staff_id, staff_id, source, source,
              customer_id, customer_id, exclude_from, exclude_from, like, like, like,
              digit_like, digit_like)
    order = "b.start_at desc, b.id" if newest_first else "b.start_at, b.id"
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_enabled(cur)
        cur.execute(f"select count(*) from public.bookings b where {where}", params)
        total = int(cur.fetchone()[0])
        cur.execute(f"select b.* from public.bookings b where {where} order by {order} "
                    "limit %s offset %s", params + (limit, offset))
        return _rows(cur), total


def time_off_between(
    tenant_id: str, start: datetime, end: datetime, *, staff_id: str | None = None,
    limit: int = 1000, cursor: Any = None, url: str | None = None,
) -> list[dict[str, Any]]:
    """Time-off entries overlapping ``[start, end)``: every specialist's plus tenant-wide closures,
    or, with ``staff_id``, only that specialist's entries plus the closures."""
    start, end = _aware_utc(start, "start"), _aware_utc(end, "end")
    if end <= start or end - start > timedelta(days=MAX_RANGE_DAYS + 2):
        raise InvalidInput("range must be positive and at most 64 days")
    staff_id = _uuid(staff_id, "staff_id") if staff_id else None
    limit = max(1, min(int(limit), 1000))
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_enabled(cur)
        cur.execute(
            "select id, staff_id, start_at, end_at, kind, reason from public.booking_time_off "
            "where tenant_id = app.current_tenant_id() and start_at < %s and end_at > %s "
            "and (%s::uuid is null or staff_id is null or staff_id = %s::uuid) "
            "order by start_at, id limit %s", (end, start, staff_id, staff_id, limit))
        return _rows(cur)


def list_events(tenant_id: str, booking_id: str, *, cursor: Any = None, url: str | None = None
                ) -> list[dict[str, Any]]:
    booking_id = _uuid(booking_id, "booking_id")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_enabled(cur)
        cur.execute(
            "select * from public.booking_events where tenant_id = app.current_tenant_id() "
            "and booking_id = %s order by id", (booking_id,))
        return _rows(cur)


def _check_version(row: dict[str, Any], expected_version: int | None) -> None:
    if expected_version is not None and int(row["version"]) != int(expected_version):
        raise StaleVersion("the booking was changed by someone else; reload and retry")


def _enforce_cutoff(settings: BookingSettings, booking: dict[str, Any], actor: Actor,
                    now: datetime) -> None:
    if actor.is_customer_side and now > booking["start_at"] - timedelta(
            hours=settings.cancellation_cutoff_hours):
        raise CancellationCutoff(
            f"changes are not possible within {settings.cancellation_cutoff_hours} hours of the start")


def cancel_booking(
    tenant_id: str, booking_id: str, actor: Actor, reason: str | None = None, *,
    expected_version: int | None = None, now: datetime | None = None,
    cursor: Any = None, url: str | None = None, idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Cancel a pending/confirmed booking. Customer-side actors respect the cancellation cutoff.

    ``idempotency_key`` (optional): a repeat of the same key returns the booking as it is
    (``replayed`` true) and changes nothing."""
    booking_id = _uuid(booking_id, "booking_id")
    idempotency_key = _check_key(idempotency_key)
    current = _now(now)
    if reason is not None and len(reason) > 300:
        raise InvalidInput("reason must be at most 300 characters")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        settings = _require_enabled(cur)
        row = _fetch_booking(cur, booking_id, lock=True)
        if row is None:
            raise BookingNotFound("booking not found")
        if _key_applied(cur, booking_id, "cancelled", idempotency_key):
            return {**row, "replayed": True}
        _check_version(row, expected_version)
        if "cancelled" not in TRANSITIONS[row["status"]]:
            raise InvalidTransition(f"a {row['status']} booking cannot be cancelled")
        _enforce_cutoff(settings, row, actor, current)
        cur.execute(
            "update public.bookings set status = 'cancelled', cancelled_at = %s, "
            "cancelled_by_type = %s, cancel_reason = %s, version = version + 1 "
            "where id = %s and tenant_id = app.current_tenant_id() returning *",
            (current, actor.cancelled_by_type, reason, booking_id))
        updated = _one(cur)
        _event(cur, booking_id, "cancelled", actor,
               {"by": actor.cancelled_by_type, "start_at": _iso(row["start_at"]),
                **({"idempotency_key": idempotency_key} if idempotency_key else {})})
        booking_reminders.run_safely(cur, booking_reminders.on_cancelled, updated,
                                     by_customer=actor.is_customer_side)
        return updated  # type: ignore[return-value]


def set_status(
    tenant_id: str, booking_id: str, new_status: str, actor: Actor, *,
    expected_version: int | None = None, now: datetime | None = None,
    cursor: Any = None, url: str | None = None,
) -> dict[str, Any]:
    """confirm / complete / no_show via the allowed-transition table (cancel has its own entry point)."""
    booking_id = _uuid(booking_id, "booking_id")
    current = _now(now)
    if new_status not in TRANSITIONS or new_status in ("cancelled", "pending"):
        raise InvalidTransition(f"status {new_status!r} cannot be set here")
    if actor.is_customer_side:
        raise InvalidTransition("customers cannot change a booking's status")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_enabled(cur)
        row = _fetch_booking(cur, booking_id, lock=True)
        if row is None:
            raise BookingNotFound("booking not found")
        _check_version(row, expected_version)
        old = row["status"]
        if new_status not in TRANSITIONS[old]:
            raise InvalidTransition(f"{old} -> {new_status} is not allowed")
        if old in ("completed", "no_show") and actor.type not in ("owner", "system"):
            raise InvalidTransition("only the owner can correct a closed booking")
        if new_status in ("completed", "no_show") and row["start_at"] > current:
            raise InvalidTransition("a booking cannot be completed or marked no-show before it starts")
        cur.execute(
            "update public.bookings set status = %s, "
            "confirmed_at = case when %s = 'confirmed' then %s else confirmed_at end, "
            "completed_at = case when %s = 'completed' then %s else null end, "
            "version = version + 1 where id = %s and tenant_id = app.current_tenant_id() returning *",
            (new_status, new_status, current, new_status, current, booking_id))
        updated = _one(cur)
        _event(cur, booking_id, "confirmed" if new_status == "confirmed" else "status_changed",
               actor, {"from": old, "to": new_status})
        if new_status == "confirmed":
            settings = load_settings(cur)
            booking_reminders.run_safely(cur, booking_reminders.on_confirmed, updated,
                                         settings.tzinfo, settings.send_window, current)
        else:
            booking_reminders.run_safely(cur, booking_reminders.stop_pending, booking_id,
                                         "booking_closed",
                                         kinds=tuple(k for k in booking_reminders.ALL_WORK_KINDS
                                                     if k not in booking_reminders.POST_VISIT_KINDS))
            if old == "completed":
                # A completed booking corrected to another status (Phase 5b).
                booking_reminders.run_safely(cur, booking_reminders.on_status_corrected, booking_id)
            if new_status == "completed":
                settings = load_settings(cur)
                booking_reminders.run_safely(cur, booking_reminders.on_completed, updated,
                                             settings.tzinfo, settings.send_window, current,
                                             settings.followup_after_hours)
        return updated  # type: ignore[return-value]


def reschedule_booking(
    tenant_id: str, booking_id: str, new_start_at: datetime, new_staff_id: str | None,
    actor: Actor, expected_version: int | None = None, *, now: datetime | None = None,
    cursor: Any = None, url: str | None = None, idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Move a pending/confirmed booking atomically; the booking itself never blocks its new slot.

    ``new_staff_id=None`` keeps the current staff member. ``idempotency_key`` (optional): a repeat
    of the same key returns the booking as it is (``replayed`` true) and moves nothing.
    """
    booking_id = _uuid(booking_id, "booking_id")
    idempotency_key = _check_key(idempotency_key)
    new_start_at = _aware_utc(new_start_at, "new_start_at")
    new_staff_id = _uuid(new_staff_id, "new_staff_id") if new_staff_id else None
    current = _now(now)
    with _translated(), _session(tenant_id, cursor, url) as cur:
        settings = _require_enabled(cur)
        peek = _fetch_booking(cur, booking_id)
        if peek is None:
            raise BookingNotFound("booking not found")
        target_staff = new_staff_id or str(peek["staff_id"])
        _lock_staff(cur, [str(peek["staff_id"]), target_staff])
        row = _fetch_booking(cur, booking_id, lock=True)
        if row is None:
            raise BookingNotFound("booking not found")
        if _key_applied(cur, booking_id, "rescheduled", idempotency_key):
            return {**row, "replayed": True}
        _check_version(row, expected_version)
        if row["status"] not in BLOCKING_STATUSES:
            raise InvalidTransition(f"a {row['status']} booking cannot be rescheduled")
        _enforce_cutoff(settings, row, actor, current)
        service = _service(cur, str(row["service_id"]))
        if not service["is_active"]:
            raise ServiceInactive("service is not active")
        members = _eligible_staff(cur, str(row["service_id"]), target_staff)
        if not members:
            raise StaffUnavailable("that staff member does not perform this service")
        member = members[0]
        source = "dashboard" if not actor.is_customer_side else "api"
        _validate_slot(cur, settings, service, member, new_start_at, source, current,
                       exclude_booking_id=booking_id)
        duration = int(member["duration_minutes"])
        cur.execute(
            "update public.bookings set start_at = %s, staff_id = %s, duration_minutes = %s, "
            "buffer_after_minutes = %s, price = %s, rescheduled_from_start_at = %s, "
            "version = version + 1 where id = %s and tenant_id = app.current_tenant_id() returning *",
            (new_start_at, target_staff, duration, int(member["buffer_after_minutes"]),
             member["price"], row["start_at"], booking_id))
        updated = _one(cur)
        _event(cur, booking_id, "rescheduled", actor, {
            "from_start_at": _iso(row["start_at"]), "to_start_at": _iso(new_start_at),
            "from_staff_id": str(row["staff_id"]), "to_staff_id": target_staff,
            **({"idempotency_key": idempotency_key} if idempotency_key else {})})
        booking_reminders.run_safely(cur, booking_reminders.on_rescheduled, updated,
                                     settings.tzinfo, settings.send_window, current)
        booking_reminders.run_safely(cur, booking_reminders.on_moved, updated,
                                     settings.staff_alerts, settings.tzinfo, current)
        return updated  # type: ignore[return-value]


def update_notes(
    tenant_id: str, booking_id: str, notes: str | None, actor: Actor, *,
    expected_version: int | None = None, cursor: Any = None, url: str | None = None,
) -> dict[str, Any]:
    """Edit the internal staff note (optimistic version). The event records no note text."""
    booking_id = _uuid(booking_id, "booking_id")
    if notes is not None and len(notes) > 2000:
        raise InvalidInput("notes must be at most 2000 characters")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_enabled(cur)
        row = _fetch_booking(cur, booking_id, lock=True)
        if row is None:
            raise BookingNotFound("booking not found")
        _check_version(row, expected_version)
        cur.execute(
            "update public.bookings set notes = %s, version = version + 1 "
            "where id = %s and tenant_id = app.current_tenant_id() returning *", (notes, booking_id))
        updated = _one(cur)
        _event(cur, booking_id, "note_changed", actor, {})
        return updated  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Catalogue / schedule management (used by the dashboard wrapper in Phase 2)
# ---------------------------------------------------------------------------


def create_service(
    tenant_id: str, *, name: str, duration_minutes: int, buffer_after_minutes: int = 0,
    price: Decimal | None = None, description: str | None = None, category: str | None = None,
    product_id: str | None = None, sort_order: int = 0, min_notice_minutes: int | None = None,
    max_advance_days: int | None = None, rebook_after_days: int | None = None,
    cursor: Any = None, url: str | None = None,
) -> dict[str, Any]:
    product_id = _uuid(product_id, "product_id") if product_id else None
    if rebook_after_days is not None:
        low, high = booking_reminders.REBOOK_DAYS_BOUNDS
        if (isinstance(rebook_after_days, bool) or not isinstance(rebook_after_days, int)
                or not low <= rebook_after_days <= high):
            raise InvalidInput(f"rebook_after_days must be a whole number from {low} to {high}")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_setup(cur)
        cur.execute(
            "insert into public.booking_services (tenant_id, name, duration_minutes, "
            "buffer_after_minutes, price, description, category, product_id, sort_order, "
            "min_notice_minutes, max_advance_days, attributes) "
            "values (app.current_tenant_id(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            "case when %s::int is null then '{}'::jsonb "
            "     else jsonb_build_object('rebook_after_days', %s::int) end) returning *",
            (name, duration_minutes, buffer_after_minutes, price, description, category,
             product_id, sort_order, min_notice_minutes, max_advance_days,
             rebook_after_days, rebook_after_days))
        return _one(cur)  # type: ignore[return-value]


def get_service(tenant_id: str, service_id: str, *, cursor: Any = None,
                url: str | None = None, setup: bool = False) -> dict[str, Any]:
    service_id = _uuid(service_id, "service_id")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        (_require_setup if setup else _require_enabled)(cur)
        return _service(cur, service_id)


def update_service(
    tenant_id: str, service_id: str, *, name: str, duration_minutes: int,
    buffer_after_minutes: int = 0, price: Decimal | None = None, description: str | None = None,
    category: str | None = None, product_id: str | None = None, sort_order: int = 0,
    min_notice_minutes: int | None = None, max_advance_days: int | None = None,
    rebook_after_days: Any = _UNSET, cursor: Any = None, url: str | None = None,
) -> dict[str, Any]:
    """Replace the editable fields of a service. ``is_active`` changes only via archive / restore.

    Existing bookings keep the name, duration and price they were made with (they carry a copy).
    ``rebook_after_days`` (Phase 5b) is stored in ``attributes`` (other keys are kept): left out =
    unchanged, ``None`` = no rebook reminder for this service, else a whole number 7-365.
    """
    if rebook_after_days is not _UNSET and rebook_after_days is not None:
        low, high = booking_reminders.REBOOK_DAYS_BOUNDS
        if (isinstance(rebook_after_days, bool) or not isinstance(rebook_after_days, int)
                or not low <= rebook_after_days <= high):
            raise InvalidInput(f"rebook_after_days must be a whole number from {low} to {high}")
    service_id = _uuid(service_id, "service_id")
    product_id = _uuid(product_id, "product_id") if product_id else None
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_setup(cur)
        cur.execute(
            "update public.booking_services set name = %s, duration_minutes = %s, "
            "buffer_after_minutes = %s, price = %s, description = %s, category = %s, "
            "product_id = %s, sort_order = %s, min_notice_minutes = %s, max_advance_days = %s, "
            "attributes = case when %s then attributes else "
            "  case when %s::int is null then attributes - 'rebook_after_days' "
            "       else attributes || jsonb_build_object('rebook_after_days', %s::int) end end "
            "where id = %s and tenant_id = app.current_tenant_id() returning *",
            (name, duration_minutes, buffer_after_minutes, price, description, category,
             product_id, sort_order, min_notice_minutes, max_advance_days,
             rebook_after_days is _UNSET,
             None if rebook_after_days is _UNSET else rebook_after_days,
             None if rebook_after_days is _UNSET else rebook_after_days, service_id))
        row = _one(cur)
        if row is None:
            raise BookingNotFound("service not found")
        return row


def list_service_staff(tenant_id: str, service_id: str, *, cursor: Any = None,
                       url: str | None = None, setup: bool = False) -> list[dict[str, Any]]:
    """Every specialist of the tenant with this service's assignment (and overrides) if any."""
    service_id = _uuid(service_id, "service_id")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        (_require_setup if setup else _require_enabled)(cur)
        _service(cur, service_id)
        cur.execute(
            "select st.id, st.display_name, st.is_active, st.sort_order, "
            "       (ss.staff_id is not null) as assigned, ss.duration_minutes, ss.price "
            "  from public.booking_staff st "
            "  left join public.booking_service_staff ss on ss.staff_id = st.id "
            "   and ss.tenant_id = st.tenant_id and ss.service_id = %s "
            " where st.tenant_id = app.current_tenant_id() "
            " order by st.is_active desc, st.sort_order, st.display_name, st.id", (service_id,))
        return _rows(cur)


def set_service_active(tenant_id: str, service_id: str, active: bool, *, cursor: Any = None,
                       url: str | None = None) -> None:
    """Archive / restore (bookings are never deleted; neither are services)."""
    service_id = _uuid(service_id, "service_id")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_setup(cur)
        cur.execute(
            "update public.booking_services set is_active = %s where id = %s "
            "and tenant_id = app.current_tenant_id()", (active, service_id))
        if cur.rowcount != 1:
            raise BookingNotFound("service not found")


_STAFF_COLUMNS = ("id, display_name, user_id, wa_number, wa_verified_number, wa_verified_at, "
                  "is_active, sort_order, created_at, receives_alerts, alert_scope, "
                  "(wa_verify_code_hash is not null and wa_verify_expires_at > now()) "
                  "as verify_pending")   # never the verification code hash itself


def create_staff(
    tenant_id: str, *, display_name: str, user_id: str | None = None, sort_order: int = 0,
    wa_number: str | None = None, cursor: Any = None, url: str | None = None,
) -> dict[str, Any]:
    user_id = _uuid(user_id, "user_id") if user_id else None
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_setup(cur)
        try:
            plans.check_cap_in(cur, plans.BOOKING_SPECIALISTS)  # hard cap on NEW specialists
        except plans.PlanLimitError as error:
            raise PlanLimitReached(error.message) from None
        cur.execute(
            "insert into public.booking_staff (tenant_id, display_name, user_id, sort_order, "
            "wa_number) values (app.current_tenant_id(), %s, %s, %s, %s) "
            f"returning {_STAFF_COLUMNS}",
            (display_name, user_id, sort_order, wa_number))
        return _one(cur)  # type: ignore[return-value]


def set_staff_active(tenant_id: str, staff_id: str, active: bool, *, cursor: Any = None,
                     url: str | None = None) -> None:
    staff_id = _uuid(staff_id, "staff_id")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_setup(cur)
        cur.execute(
            "update public.booking_staff set is_active = %s where id = %s "
            "and tenant_id = app.current_tenant_id()", (active, staff_id))
        if cur.rowcount != 1:
            raise BookingNotFound("staff member not found")


def list_staff(tenant_id: str, only_active: bool = False, *, cursor: Any = None,
               url: str | None = None, setup: bool = False) -> list[dict[str, Any]]:
    with _translated(), _session(tenant_id, cursor, url) as cur:
        (_require_setup if setup else _require_enabled)(cur)
        cur.execute(
            f"select {_STAFF_COLUMNS} from public.booking_staff "
            "where tenant_id = app.current_tenant_id() and (%s or is_active) "
            "order by is_active desc, sort_order, display_name, id", (not only_active,))
        return _rows(cur)


def get_staff(tenant_id: str, staff_id: str, *, cursor: Any = None,
              url: str | None = None, setup: bool = False) -> dict[str, Any]:
    staff_id = _uuid(staff_id, "staff_id")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        (_require_setup if setup else _require_enabled)(cur)
        cur.execute(f"select {_STAFF_COLUMNS} from public.booking_staff "
                    "where id = %s and tenant_id = app.current_tenant_id()", (staff_id,))
        row = _one(cur)
        if row is None:
            raise BookingNotFound("staff member not found")
        return row


def staff_for_user(tenant_id: str, user_id: str, *, cursor: Any = None,
                   url: str | None = None, setup: bool = False) -> dict[str, Any] | None:
    """The specialist profile linked to a dashboard login, if any."""
    user_id = _uuid(user_id, "user_id")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        (_require_setup if setup else _require_enabled)(cur)
        cur.execute(f"select {_STAFF_COLUMNS} from public.booking_staff "
                    "where user_id = %s and tenant_id = app.current_tenant_id()", (user_id,))
        return _one(cur)


def update_staff(
    tenant_id: str, staff_id: str, *, display_name: str, user_id: str | None = None,
    wa_number: str | None = None, sort_order: int = 0, cursor: Any = None, url: str | None = None,
) -> dict[str, Any]:
    """Edit a specialist. The number is written as given: the database trigger
    ``booking_staff_number_guard`` clears verification (and alerts) whenever it changes (D-12),
    and every alert or daily schedule still scheduled for them stops (``number_changed``)."""
    staff_id = _uuid(staff_id, "staff_id")
    user_id = _uuid(user_id, "user_id") if user_id else None
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_setup(cur)
        cur.execute("select wa_number from public.booking_staff where id = %s "
                    "and tenant_id = app.current_tenant_id() for update", (staff_id,))
        before = cur.fetchone()
        cur.execute(
            "update public.booking_staff set display_name = %s, user_id = %s, wa_number = %s, "
            "sort_order = %s where id = %s and tenant_id = app.current_tenant_id() "
            f"returning {_STAFF_COLUMNS}",
            (display_name, user_id, wa_number, sort_order, staff_id))
        row = _one(cur)
        if row is None:
            raise BookingNotFound("staff member not found")
        if before is not None and before[0] != wa_number:
            booking_reminders.run_safely(cur, booking_reminders.stop_staff_pending, staff_id,
                                         "number_changed")
        return row


# ---------------------------------------------------------------------------
# Staff number verification and alerts (Phase 3b, decision D-12)
# ---------------------------------------------------------------------------
VERIFY_MINUTES = 15
VERIFY_MAX_ATTEMPTS = 5   # matches booking_staff_verify_attempts_check (0..5)
ALERT_SCOPES = ("assigned_only", "all_bookings")
_VERIFY_TEXT = re.compile(r"^\s*verify\s+([0-9]{6})\s*$", re.IGNORECASE)


def parse_verify(text: Any) -> str | None:
    """The six-digit code of a ``VERIFY 123456`` message, else None."""
    found = _VERIFY_TEXT.match(str(text or ""))
    return found.group(1) if found else None


def _code_hash(staff_id: str, code: str) -> str:
    return hashlib.sha256(f"booking-staff-verify:{staff_id}:{code}".encode()).hexdigest()


def start_verification(tenant_id: str, staff_id: str, *, cursor: Any = None,
                       url: str | None = None) -> str:
    """A new six-digit code for the specialist's current number (returned once; only its hash
    is stored). Any earlier code stops working."""
    staff_id = _uuid(staff_id, "staff_id")
    code = f"{secrets.randbelow(10 ** 6):06d}"
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_setup(cur)
        cur.execute(
            "update public.booking_staff set wa_verify_code_hash = %s, wa_verify_attempts = 0, "
            "wa_verify_expires_at = now() + make_interval(mins => %s) where id = %s "
            "and tenant_id = app.current_tenant_id() and wa_number is not null and is_active "
            "returning id", (_code_hash(staff_id, code), VERIFY_MINUTES, staff_id))
        if cur.fetchone() is None:
            raise InvalidInput("add a WhatsApp number to an active specialist first")
    return code


def verify_number(tenant_id: str, number: str, code: str, *, cursor: Any = None,
                  url: str | None = None) -> tuple[str, dict[str, Any] | None]:
    """A ``VERIFY <code>`` message from ``number`` (+E.164). Outcome and the specialist:

    ``verified``; ``wrong_code`` (attempt counted); ``locked`` (too many attempts: the code is
    void); ``expired``; ``none`` (no pending code for this number here, or Bookings off: the
    message is an ordinary customer message)."""
    with _translated(), _session(tenant_id, cursor, url) as cur:
        if not load_settings(cur).enabled:
            return "none", None
        cur.execute(
            "select id, display_name, wa_verify_code_hash, wa_verify_expires_at > now(), "
            "wa_verify_attempts from public.booking_staff where tenant_id = app.current_tenant_id() "
            "and wa_number = %s and wa_verify_code_hash is not null and is_active "
            "order by id for update", (number,))
        pending = cur.fetchall()
        if not pending:
            return "none", None
        live = [r for r in pending if r[3]]
        if not live:
            return "expired", {"id": str(pending[0][0]), "display_name": pending[0][1]}
        for row in live:
            if hmac.compare_digest(str(row[2]), _code_hash(str(row[0]), code)):
                cur.execute(
                    "update public.booking_staff set wa_verified_number = wa_number, "
                    "wa_verified_at = now(), wa_verify_code_hash = null, wa_verify_expires_at = null, "
                    "wa_verify_attempts = 0 where id = %s and tenant_id = app.current_tenant_id()",
                    (row[0],))
                return "verified", {"id": str(row[0]), "display_name": row[1]}
        outcome = "wrong_code"
        for row in live:
            attempts = int(row[4]) + 1
            if attempts >= VERIFY_MAX_ATTEMPTS:
                cur.execute("update public.booking_staff set wa_verify_code_hash = null, "
                            "wa_verify_expires_at = null, wa_verify_attempts = %s where id = %s "
                            "and tenant_id = app.current_tenant_id()",
                            (VERIFY_MAX_ATTEMPTS, row[0]))
                outcome = "locked"
            else:
                cur.execute("update public.booking_staff set wa_verify_attempts = %s where id = %s "
                            "and tenant_id = app.current_tenant_id()", (attempts, row[0]))
        return outcome, {"id": str(live[0][0]), "display_name": live[0][1]}


def set_staff_alerts(tenant_id: str, staff_id: str, *, receives_alerts: bool, alert_scope: str,
                     cursor: Any = None, url: str | None = None) -> dict[str, Any]:
    """Switch a specialist's WhatsApp alerts. Only a verified number can receive them (the
    database CHECK ``booking_staff_alerts_verified_check`` enforces it too)."""
    staff_id = _uuid(staff_id, "staff_id")
    if alert_scope not in ALERT_SCOPES:
        raise InvalidInput("alert_scope must be assigned_only or all_bookings")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_setup(cur)
        cur.execute(
            "update public.booking_staff set receives_alerts = %s, alert_scope = %s "
            "where id = %s and tenant_id = app.current_tenant_id() and (not %s or ("
            "wa_number is not null and wa_verified_number = wa_number and wa_verified_at is not null)) "
            f"returning {_STAFF_COLUMNS}",
            (receives_alerts, alert_scope, staff_id, receives_alerts))
        row = _one(cur)
        if row is None:
            cur.execute("select 1 from public.booking_staff where id = %s "
                        "and tenant_id = app.current_tenant_id()", (staff_id,))
            if cur.fetchone() is None:
                raise BookingNotFound("staff member not found")
            raise InvalidInput("verify the WhatsApp number before switching alerts on")
        if not receives_alerts:
            booking_reminders.run_safely(cur, booking_reminders.stop_staff_pending, staff_id,
                                         "alerts_off")
        return row


def list_schedule(tenant_id: str, staff_id: str, today: date, *, cursor: Any = None,
                  url: str | None = None, setup: bool = False) -> list[dict[str, Any]]:
    """Working-hour rows of a specialist that are in force on ``today`` or start later."""
    staff_id = _uuid(staff_id, "staff_id")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        (_require_setup if setup else _require_enabled)(cur)
        cur.execute(
            "select weekday, start_time, end_time, effective_from, effective_to "
            "  from public.booking_working_hours "
            " where tenant_id = app.current_tenant_id() and staff_id = %s "
            "   and (effective_to is null or effective_to >= %s) "
            " order by coalesce(effective_from, '-infinity'::date), weekday, start_time",
            (staff_id, today))
        return _rows(cur)


def assign_staff_to_service(
    tenant_id: str, service_id: str, staff_id: str, *, duration_minutes: int | None = None,
    price: Decimal | None = None, cursor: Any = None, url: str | None = None,
) -> None:
    service_id, staff_id = _uuid(service_id, "service_id"), _uuid(staff_id, "staff_id")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_setup(cur)
        cur.execute(
            "insert into public.booking_service_staff (tenant_id, service_id, staff_id, "
            "duration_minutes, price) values (app.current_tenant_id(), %s, %s, %s, %s) "
            "on conflict (tenant_id, service_id, staff_id) do update set "
            "duration_minutes = excluded.duration_minutes, price = excluded.price",
            (service_id, staff_id, duration_minutes, price))


def unassign_staff_from_service(
    tenant_id: str, service_id: str, staff_id: str, actor: Actor, *, cursor: Any = None,
    url: str | None = None,
) -> None:
    """Stop offering a specialist for a service (owner / system only).

    Only the ``booking_service_staff`` row goes: it stops FUTURE availability for the pair. Existing
    bookings carry their own service and staff ids and are not touched; the other assignments and
    their overrides are unchanged. An unknown or other-tenant id (or a pair that is not assigned)
    is ``BookingNotFound``.
    """
    service_id, staff_id = _uuid(service_id, "service_id"), _uuid(staff_id, "staff_id")
    if actor.type not in ("owner", "system"):
        raise NotAllowed("only the owner may remove a specialist from a service")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_setup(cur)
        cur.execute(
            "delete from public.booking_service_staff where tenant_id = app.current_tenant_id() "
            "and service_id = %s and staff_id = %s returning staff_id", (service_id, staff_id))
        if cur.fetchone() is None:
            raise BookingNotFound("assignment not found")


def replace_schedule(
    tenant_id: str, staff_id: str, effective_from: date | None,
    rows: Sequence[dict[str, Any]], *, cursor: Any = None, url: str | None = None,
) -> None:
    """Save a new weekly schedule starting on ``effective_from`` in one transaction.

    Current open-ended rows are closed the day before ``effective_from``; the new rows open on it, so
    old and new schedules coexist without overlapping. Rows are never deleted, so a schedule that
    already starts on or after ``effective_from`` is refused. ``effective_from=None`` is only
    allowed for a staff member with no working hours yet (the first, open-ended template).
    Each row: ``{"weekday": 1..7, "start_time": time, "end_time": time}``.
    """
    staff_id = _uuid(staff_id, "staff_id")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_setup(cur)
        _lock_staff(cur, [staff_id])
        if effective_from is None:
            cur.execute(
                "select count(*) from public.booking_working_hours "
                "where tenant_id = app.current_tenant_id() and staff_id = %s", (staff_id,))
            if cur.fetchone()[0]:
                raise ScheduleConflict("effective_from is required when a schedule already exists")
        else:
            cur.execute(
                "select count(*) from public.booking_working_hours "
                "where tenant_id = app.current_tenant_id() and staff_id = %s "
                "and effective_from >= %s", (staff_id, effective_from))
            if cur.fetchone()[0]:
                raise ScheduleConflict("a schedule already starts on or after that date")
            cur.execute(
                "update public.booking_working_hours set effective_to = %s "
                "where tenant_id = app.current_tenant_id() and staff_id = %s "
                "and (effective_to is null or effective_to >= %s) "
                "and (effective_from is null or effective_from < %s)",
                (effective_from - timedelta(days=1), staff_id, effective_from, effective_from))
        for row in rows:
            cur.execute(
                "insert into public.booking_working_hours (tenant_id, staff_id, weekday, "
                "start_time, end_time, effective_from) "
                "values (app.current_tenant_id(), %s, %s, %s, %s, %s)",
                (staff_id, row["weekday"], row["start_time"], row["end_time"], effective_from))


def add_time_off(
    tenant_id: str, *, staff_id: str | None, start_at: datetime, end_at: datetime,
    kind: str = "unavailable", reason: str | None = None, created_by: str | None = None,
    cursor: Any = None, url: str | None = None,
) -> dict[str, Any]:
    """Staff leave/break, or a tenant-wide closure when ``staff_id`` is None."""
    staff_id = _uuid(staff_id, "staff_id") if staff_id else None
    start_at, end_at = _aware_utc(start_at, "start_at"), _aware_utc(end_at, "end_at")
    if end_at <= start_at:
        raise InvalidInput("end must be after start")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_setup(cur)
        cur.execute(
            "insert into public.booking_time_off (tenant_id, staff_id, start_at, end_at, kind, "
            "reason, created_by) values (app.current_tenant_id(), %s, %s, %s, %s, %s, %s) returning *",
            (staff_id, start_at, end_at, kind, reason, created_by))
        return _one(cur)  # type: ignore[return-value]


def list_time_off(
    tenant_id: str, *, staff_id: str | None = None, tenant_wide: bool = False,
    from_at: datetime | None = None, limit: int = 100, cursor: Any = None, url: str | None = None,
    setup: bool = False,
) -> list[dict[str, Any]]:
    """Time off of one specialist (``staff_id``) or the tenant-wide closures (``tenant_wide``).

    ``from_at`` hides entries that ended before it (None lists everything). Soonest first.
    """
    if (staff_id is None) == (not tenant_wide):
        raise InvalidInput("choose either a specialist or tenant-wide closures")
    staff_id = _uuid(staff_id, "staff_id") if staff_id else None
    from_at = _aware_utc(from_at, "from_at") if from_at is not None else None
    with _translated(), _session(tenant_id, cursor, url) as cur:
        (_require_setup if setup else _require_enabled)(cur)
        cur.execute(
            "select id, staff_id, start_at, end_at, kind, reason, created_by from "
            "public.booking_time_off where tenant_id = app.current_tenant_id() "
            "and staff_id is not distinct from %s::uuid and (%s::timestamptz is null or end_at > %s) "
            "order by start_at, id limit %s",
            (staff_id, from_at, from_at, max(1, min(int(limit), 500))))
        return _rows(cur)


def get_time_off(tenant_id: str, time_off_id: str, *, cursor: Any = None,
                 url: str | None = None, setup: bool = False) -> dict[str, Any]:
    time_off_id = _uuid(time_off_id, "time_off_id")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        (_require_setup if setup else _require_enabled)(cur)
        cur.execute(
            "select id, staff_id, start_at, end_at, kind, reason, created_by from "
            "public.booking_time_off where id = %s and tenant_id = app.current_tenant_id()",
            (time_off_id,))
        row = _one(cur)
        if row is None:
            raise BookingNotFound("time off not found")
        return row


def update_time_off(
    tenant_id: str, time_off_id: str, *, start_at: datetime, end_at: datetime,
    kind: str = "unavailable", reason: str | None = None, cursor: Any = None,
    url: str | None = None,
) -> dict[str, Any]:
    """Edit dates, kind and reason. Who it belongs to never changes."""
    time_off_id = _uuid(time_off_id, "time_off_id")
    start_at, end_at = _aware_utc(start_at, "start_at"), _aware_utc(end_at, "end_at")
    if end_at <= start_at:
        raise InvalidInput("end must be after start")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_setup(cur)
        cur.execute(
            "update public.booking_time_off set start_at = %s, end_at = %s, kind = %s, reason = %s "
            "where id = %s and tenant_id = app.current_tenant_id() "
            "returning id, staff_id, start_at, end_at, kind, reason, created_by",
            (start_at, end_at, kind, reason, time_off_id))
        row = _one(cur)
        if row is None:
            raise BookingNotFound("time off not found")
        return row


def delete_time_off(tenant_id: str, time_off_id: str, actor: Actor, *, cursor: Any = None,
                    url: str | None = None) -> dict[str, Any]:
    """Remove a time-off entry or closure; the time becomes bookable again (migration 0059).

    Authorisation is decided here from the row itself: the owner (and the system) may remove any
    entry or closure; a staff actor only their OWN specialist's entry (their login linked to that
    profile), never a closure or a colleague's; customer-side actors never. An id of another tenant
    is ``BookingNotFound`` (RLS), not a refusal. Returns the removed row (for the audit record).
    """
    time_off_id = _uuid(time_off_id, "time_off_id")
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_setup(cur)
        entry = get_time_off(tenant_id, time_off_id, cursor=cur, setup=True)
        if actor.type not in ("owner", "system"):
            mine = (staff_for_user(tenant_id, actor.user_id, cursor=cur, setup=True)
                    if actor.type == "staff" and actor.user_id else None)
            if entry["staff_id"] is None or mine is None or str(mine["id"]) != str(entry["staff_id"]):
                raise NotAllowed("you can only remove your own time off")
        cur.execute("delete from public.booking_time_off where id = %s "
                    "and tenant_id = app.current_tenant_id() returning id", (time_off_id,))
        if cur.fetchone() is None:
            raise BookingNotFound("time off not found")
        return entry


def update_settings(tenant_id: str, values: dict[str, Any], *, cursor: Any = None,
                    url: str | None = None) -> dict[str, Any]:
    """Merge validated booking rules into ``configuration.bookings`` (other keys are untouched).

    Out-of-range numbers are refused here (``parse_settings`` would silently fall back to a
    default, which must never hide a wrong value the owner typed). Returns the settings as
    ``parse_settings`` reads them back.
    """
    allowed = set(SETTINGS_BOUNDS) | {"auto_confirm", "send_window", "staff_alerts",
                                      "staff_see_own_only", "followup_after_hours"}
    if not isinstance(values, dict) or set(values) - allowed:
        raise InvalidInput("unknown booking setting")
    clean: dict[str, Any] = {}
    for key, value in values.items():
        if key == "staff_alerts":
            keys = {"enabled", "new_booking_template_id", "daily_template_id"}
            if not isinstance(value, dict) or set(value) != keys or not isinstance(
                    value["enabled"], bool):
                raise InvalidInput("staff_alerts needs enabled and the two template ids")
            clean[key] = {"enabled": value["enabled"],
                          **{k: (_uuid(value[k], k) if value[k] else None)
                             for k in ("new_booking_template_id", "daily_template_id")}}
            if value["enabled"] and not (clean[key]["new_booking_template_id"]
                                         and clean[key]["daily_template_id"]):
                raise InvalidInput("staff alerts need both templates before they are switched on")
            continue
        if key == "send_window":
            window = value if isinstance(value, dict) and set(value) == {"start", "end"} else {}
            start = booking_reminders._minutes(window.get("start"))  # noqa: SLF001
            end = booking_reminders._minutes(window.get("end"))  # noqa: SLF001
            if start is None or end is None or end - start < 60:
                raise InvalidInput("send_window must be HH:MM times at least one hour apart")
            clean[key] = {"start": window["start"], "end": window["end"]}
            continue
        if key in ("auto_confirm", "staff_see_own_only"):
            if not isinstance(value, bool):
                raise InvalidInput(f"{key} must be true or false")
            clean[key] = value
            continue
        low, high = (booking_reminders.FOLLOWUP_HOURS_BOUNDS if key == "followup_after_hours"
                     else SETTINGS_BOUNDS[key])
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise InvalidInput(f"{key} must be a whole number from {low} to {high}")
        clean[key] = value
    with _translated(), _session(tenant_id, cursor, url) as cur:
        _require_setup(cur)
        alerts = clean.get("staff_alerts")
        chosen = [t for t in (alerts or {}).values() if isinstance(t, str)]
        if chosen:
            # Only this tenant's own UTILITY templates (the sender re-checks approval at send time).
            cur.execute("select count(*) from public.whatsapp_templates where tenant_id = "
                        "app.current_tenant_id() and id = any(%s::uuid[]) and status <> "
                        "'archived_local' and coalesce(meta_category, category) = 'UTILITY'",
                        (chosen,))
            if cur.fetchone()[0] != len(set(chosen)):
                raise InvalidInput("staff alert templates must be this business's UTILITY templates")
        cur.execute("select timezone, configuration from public.tenant_settings "
                    "where tenant_id = app.current_tenant_id() for update")
        row = cur.fetchone()
        if row is None:
            raise BookingNotFound("tenant settings not found")
        configuration = dict(row[1]) if isinstance(row[1], dict) else {}
        section = configuration.get("bookings")
        configuration["bookings"] = {**(section if isinstance(section, dict) else {}), **clean}
        cur.execute("update public.tenant_settings set configuration = %s "
                    "where tenant_id = app.current_tenant_id()", (_json(configuration),))
        return parse_settings(configuration, row[0]).__dict__
