"""Plan tiers: definitions, the one server-side feature gate, and limit lookups (T1032).

Plans (Starter / Growth / Business) are DATA in ``public.plans`` (``limits`` jsonb, versioned
``{"version": 1, "features": [...], "limits": {...}}``) and each tenant's live row in
``public.subscriptions`` says which one applies. This module is the ONLY place that decides
whether a tenant may use a feature:

    plan_allows(tenant_id, feature)  -> bool
    plan_limit(tenant_id, key)       -> int | None   (None = unlimited)

Rollout switch: ``PLAN_ENFORCEMENT`` (env, default OFF). While it is off, ``plan_allows`` is
always True and ``plan_limit`` is always unlimited: the product behaves exactly as before and
usage is still counted (``saas.usage``). It is also off whenever migration 0066 is absent.

Fail-safe behaviour: a tenant with no live subscription (or no plans rows yet) is treated as
Growth, the plan every existing tenant is placed on, so nothing in use today is ever gated by a
missing row. Plan definitions below are the in-code source of truth; the database copy
(``plans.limits``) is validated against the same shape and used when valid.

No payment or charging code lives here: billing stays manual.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Iterator, Mapping

logger = logging.getLogger("saas.plans")

LIMITS_VERSION = 1
DEFAULT_PLAN = "growth"
PLAN_ORDER = ("starter", "growth", "business")

# --- feature keys (boolean gates) ------------------------------------------------------------
QUOTATIONS = "quotations"
MESSAGE_TEMPLATES = "message_templates"
BROADCASTS = "broadcasts"
AUTOMATIONS = "automations"
BOOKING_ADVANCED = "booking_advanced"
BOT_QUALITY = "bot_quality"
BOT_QUALITY_COMPARE = "bot_quality_compare"
LEAD_QUALIFICATION = "lead_qualification"

GATED_FEATURES = (QUOTATIONS, MESSAGE_TEMPLATES, BROADCASTS, AUTOMATIONS, BOOKING_ADVANCED,
                  BOT_QUALITY, BOT_QUALITY_COMPARE, LEAD_QUALIFICATION)

#: Features every plan has (documented so the matrix test covers them).
OPEN_FEATURES = ("inbox", "handover", "enquiries", "customers", "bot_studio", "whatsapp_connect",
                 "settings", "catalogue", "bookings", "booking_reminders")

ALL_FEATURES = OPEN_FEATURES + GATED_FEATURES

# --- limit keys --------------------------------------------------------------------------------
AI_REPLIES = "ai_replies_per_month"
SEATS = "seats"
CATALOGUE_PRODUCTS = "catalogue_products"
BOOKING_SPECIALISTS = "booking_specialists"
BOOKINGS = "bookings_per_month"
BROADCAST_RECIPIENTS = "broadcast_recipients_per_month"
#: T1049: active WhatsApp numbers (a hard cap on ADDING a number; existing ones keep working).
WHATSAPP_NUMBERS = "whatsapp_numbers"

LIMIT_KEYS = (AI_REPLIES, SEATS, CATALOGUE_PRODUCTS, BOOKING_SPECIALISTS, BOOKINGS,
              BROADCAST_RECIPIENTS, WHATSAPP_NUMBERS)
#: Keys a stored ``plans.limits`` row may lack (migration 0072 adds them): the in-code default
#: for the plan code is used, so the app runs with 0072 absent.
OPTIONAL_STORED_KEYS = (WHATSAPP_NUMBERS,)
#: Limits that are counted per calendar month in the tenant's timezone (soft limits).
METERED = {AI_REPLIES: "ai_replies", BOOKINGS: "bookings", BROADCAST_RECIPIENTS:
           "broadcast_recipients"}
#: Hard caps on adding NEW rows (existing rows are never deleted or hidden).
#: T1048: AI replies stay SOFT up to this multiple of the plan's monthly AI-reply limit; at or
#: above ``floor(limit * AI_PAUSE_FACTOR)`` (plus admin-recorded extras) the AI pauses for the month.
AI_PAUSE_FACTOR = 1.5
AI_PAUSE_PERCENT = 150

#: T1049: broadcasts stop at the same multiple of the monthly broadcast-recipient limit (the one
#: constant above, not a second one). Extra AI replies never raise it.
BROADCAST_STOP_PERCENT = AI_PAUSE_PERCENT
#: T1049: Meta messages Samma's card pays for per Starter tenant per month (information only).
STARTER_META_MESSAGES = 2000

HARD_CAPS = (SEATS, CATALOGUE_PRODUCTS, BOOKING_SPECIALISTS)

#: Extra AI replies, KES per 1,000 (display only; billing is manual).
EXTRA_REPLIES_KES_PER_1000 = {"starter": 1200, "growth": 500, "business": 400}

UNLIMITED = None

_FOUNDING = {"discount_percent": 30, "months": 12}

PLAN_DEFINITIONS: dict[str, dict[str, Any]] = {
    "starter": {
        "name": "Starter", "monthly_price": 2900,
        "features": [],
        "limits": {AI_REPLIES: 1000, SEATS: 2, CATALOGUE_PRODUCTS: 50, BOOKING_SPECIALISTS: 3,
                   BOOKINGS: 150, BROADCAST_RECIPIENTS: 0, WHATSAPP_NUMBERS: 1},
    },
    "growth": {
        "name": "Growth", "monthly_price": 9900,
        "features": [QUOTATIONS, MESSAGE_TEMPLATES, BROADCASTS, AUTOMATIONS, BOOKING_ADVANCED,
                     BOT_QUALITY, LEAD_QUALIFICATION],
        "limits": {AI_REPLIES: 5000, SEATS: 5, CATALOGUE_PRODUCTS: 500, BOOKING_SPECIALISTS: 5,
                   BOOKINGS: UNLIMITED, BROADCAST_RECIPIENTS: 2000, WHATSAPP_NUMBERS: 1},
    },
    "business": {
        "name": "Business", "monthly_price": 24000,
        "features": [QUOTATIONS, MESSAGE_TEMPLATES, BROADCASTS, AUTOMATIONS, BOOKING_ADVANCED,
                     BOT_QUALITY, BOT_QUALITY_COMPARE, LEAD_QUALIFICATION],
        "limits": {AI_REPLIES: 15000, SEATS: 15, CATALOGUE_PRODUCTS: UNLIMITED,
                   BOOKING_SPECIALISTS: 15, BOOKINGS: UNLIMITED, BROADCAST_RECIPIENTS: 10000,
                   WHATSAPP_NUMBERS: 2},
    },
}

#: List price history (KES a month), oldest first: ``(effective_from, price)``. Prices changed on
#: 21 December 2026 (Growth 7,500 -> 9,900, Business 18,000 -> 24,000). A founding customer keeps
#: the list price that was in force when their founding period started (display only: billing is
#: manual and nothing here charges anyone). Append a row for the next change; never edit history.
LIST_PRICE_HISTORY: dict[str, list[tuple[date, int]]] = {
    "starter": [(date.min, 2900)],
    "growth": [(date.min, 7500), (date(2026, 12, 21), 9900)],
    "business": [(date.min, 18000), (date(2026, 12, 21), 24000)],
}


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    return value if isinstance(value, date) else None


def founding_start_date(founding_until: Any, created_at: Any) -> date | None:
    """When a founding period started: ``founding_until`` minus the founding months when it is
    set, else the subscription's ``created_at``. None when neither is known."""
    until = _as_date(founding_until)
    if until is not None:
        months = until.year * 12 + (until.month - 1) - _FOUNDING["months"]
        year, month = divmod(months, 12)
        month += 1
        for day in (until.day, 28):          # 29-31 Feb etc. clamp to a valid day
            try:
                return date(year, month, day)
            except ValueError:
                continue
    return _as_date(created_at)


def list_price_on(code: str, on: date | None, current_price: Any = None) -> int:
    """The list price in force for plan ``code`` on ``on``. When ``on`` is unknown or the plan has
    no history this is the current price: ``current_price`` (the ``public.plans`` row) when given,
    else the in-code definition."""
    history = LIST_PRICE_HISTORY.get(code)
    if on is None or not history:
        if current_price is not None:
            return int(round(float(current_price)))
        return int((PLAN_DEFINITIONS.get(code) or PLAN_DEFINITIONS[DEFAULT_PLAN])["monthly_price"])
    price = history[0][1]
    for effective_from, amount in history:
        if effective_from <= on:
            price = amount
    return int(price)


def founding_monthly_price(code: str, founding_start: date | None,
                           discount_percent: int | None, current_price: Any = None) -> int:
    """KES a month a founding customer pays: the list price in force on ``founding_start`` less
    ``discount_percent``, rounded half-up to a whole shilling. Pure. Missing start -> the current
    list price (``current_price``, the ``public.plans`` price, when given); missing discount -> the standard founding discount."""
    percent = _FOUNDING["discount_percent"] if discount_percent is None else int(discount_percent)
    percent = min(max(percent, 0), 100)
    return (list_price_on(code, _as_date(founding_start), current_price) * (100 - percent) + 50) // 100


#: Lowest plan that includes each gated feature (for the "Available on Growth" screen).
FEATURE_LABELS = {
    QUOTATIONS: "Quotations", MESSAGE_TEMPLATES: "Message templates", BROADCASTS: "Broadcasts",
    AUTOMATIONS: "Automations", BOOKING_ADVANCED: "Advanced booking tools",
    BOT_QUALITY: "Bot quality", BOT_QUALITY_COMPARE: "Bot quality comparison",
    LEAD_QUALIFICATION: "Lead qualification",
}


def stored_limits(code: str, *, before_0072: bool = False) -> dict[str, Any]:
    """The value stored in ``plans.limits`` for a plan code (versioned shape).

    ``before_0072=True`` is the shape migrations 0066 / 0068 wrote: without ``whatsapp_numbers``
    (added by 0072) and with the old Starter extras price (600)."""
    d = PLAN_DEFINITIONS[code]
    limits = dict(d["limits"])
    price = EXTRA_REPLIES_KES_PER_1000[code]
    if before_0072:
        for key in OPTIONAL_STORED_KEYS:
            limits.pop(key, None)
        price = 600 if code == "starter" else price
    return {"version": LIMITS_VERSION, "features": sorted(d["features"]),
            "limits": limits, "extra_replies_kes_per_1000": price}


def validate_limits(value: Any) -> dict[str, Any]:
    """Validate a ``plans.limits`` value; returns it normalised or raises ``ValueError``."""
    if not isinstance(value, Mapping) or value.get("version") != LIMITS_VERSION:
        raise ValueError("plan limits: unsupported or missing version")
    features, limits = value.get("features"), value.get("limits")
    if not isinstance(features, (list, tuple)) or not all(f in GATED_FEATURES for f in features):
        raise ValueError("plan limits: features must be a list of known gated feature keys")
    required = set(LIMIT_KEYS) - set(OPTIONAL_STORED_KEYS)
    if not isinstance(limits, Mapping) or not required <= set(limits) <= set(LIMIT_KEYS):
        raise ValueError("plan limits: limits must define exactly the known keys")
    for key, amount in limits.items():
        if amount is not None and (isinstance(amount, bool) or not isinstance(amount, int)
                                   or amount < 0):
            raise ValueError(f"plan limits: {key} must be null (unlimited) or a whole number >= 0")
    return {"version": LIMITS_VERSION, "features": sorted(set(features)),
            "limits": dict(limits)}


def _day(value: date | None) -> str:
    """``21 Dec 2027`` (no zero padding, locale independent)."""
    return f"{value.day} {value.strftime('%b')} {value.year}"


@dataclass(frozen=True)
class PlanInfo:
    code: str
    name: str
    features: frozenset
    limits: Mapping[str, Any]
    status: str = "active"
    founding: bool = False
    from_subscription: bool = False
    #: Display only: KES a month the founding customer pays (None when not founding).
    founding_price: int | None = None
    founding_until: date | None = None
    founding_discount_percent: int | None = None

    def allows(self, feature: str) -> bool:
        if feature == BROADCASTS:
            return self.limits.get(BROADCAST_RECIPIENTS) != 0 and BROADCASTS in self.features
        return feature not in GATED_FEATURES or feature in self.features

    def limit(self, key: str) -> int | None:
        return self.limits.get(key)

    @property
    def founding_badge(self) -> str:
        """Business dashboard badge text (display only)."""
        if self.founding_price is None:
            return "Founding customer"
        text = f"Founding customer: KES {self.founding_price:,} a month"
        return text + (f" until {_day(self.founding_until)}" if self.founding_until else "")

    @property
    def founding_admin_note(self) -> str:
        """Admin tenant subscription page text (display only; billing is manual)."""
        if self.founding_price is None:
            return "Founding tenant."
        percent = 30 if self.founding_discount_percent is None else self.founding_discount_percent
        text = (f"Founding tenant: KES {self.founding_price:,} a month ({percent}% off the list "
                f"price when they joined)")
        text += f", until {_day(self.founding_until)}." if self.founding_until else "."
        return text + " Billing is manual."

    @property
    def extra_replies_price(self) -> int:
        return EXTRA_REPLIES_KES_PER_1000.get(self.code, 500)


def definition_for(code: str, db_limits: Any = None) -> PlanInfo:
    """Plan info for ``code``: the stored limits when valid, else the in-code definition."""
    base = PLAN_DEFINITIONS.get(code) or PLAN_DEFINITIONS[DEFAULT_PLAN]
    code = code if code in PLAN_DEFINITIONS else DEFAULT_PLAN
    features, limits = base["features"], base["limits"]
    if db_limits:
        try:
            ok = validate_limits(db_limits)
            features = ok["features"]
            # A key the stored row lacks (0072 not applied) takes the code default of its plan.
            limits = {**base["limits"], **ok["limits"]}
        except ValueError:
            logger.warning("plan %s has invalid stored limits; using the built-in definition", code)
    return PlanInfo(code=code, name=base["name"], features=frozenset(features),
                    limits=dict(limits))


# --- the rollout switch ------------------------------------------------------------------------
def broadcast_stop_threshold(limit: int | None) -> int | None:
    """T1049: ``floor(limit x 1.5)`` for broadcast recipients, from the SAME factor as the AI
    pause. None = unlimited, and also None for a limit of 0 (not included: unchanged behaviour)."""
    if limit is None or int(limit) <= 0:
        return None
    return ai_pause_threshold(limit)


def ai_pause_threshold(limit: int | None) -> int | None:
    """``floor(limit x AI_PAUSE_FACTOR)``; None for an unlimited plan. Integer maths where the
    factor is 3/2 so a float rounding error can never move a boundary."""
    if limit is None:
        return None
    if AI_PAUSE_FACTOR == 1.5:
        return (int(limit) * 3) // 2
    return int(int(limit) * AI_PAUSE_FACTOR)


def enforcement_enabled() -> bool:
    return os.environ.get("PLAN_ENFORCEMENT", "").strip().lower() in ("1", "true", "yes", "on")


# --- plan lookup (cached briefly per process) --------------------------------------------------
_CACHE: dict[tuple[str, str], tuple[PlanInfo, float]] = {}
_CACHE_LOCK = threading.Lock()
_TTL = 15.0
_CACHE_MAX = 1000


def set_cache_ttl(seconds: float) -> None:
    """Dev/test knob: 0 disables the per-process plan cache (the local UI-check server uses it so a
    plan change in the database is seen at once). Production keeps the default."""
    global _TTL
    _TTL = max(0.0, float(seconds))


def clear_cache(tenant_id: str | None = None) -> None:
    with _CACHE_LOCK:
        if tenant_id is None:
            _CACHE.clear()
        else:
            for key in [k for k in _CACHE if k[1] == str(tenant_id)]:
                _CACHE.pop(key, None)


def _schema_missing(error: Exception) -> bool:
    return getattr(error, "sqlstate", None) in ("42P01", "42703", "42883")


_LIVE = ("select p.code, p.limits, s.status, coalesce(s.founding, false), "
         "s.founding_discount_percent, s.founding_until, s.created_at, p.monthly_price "
         "from public.subscriptions s join public.plans p on p.id = s.plan_id "
         "where s.tenant_id = app.current_tenant_id() "
         "and s.status in ('trial','active','past_due','suspended') limit 1")
_LIVE_PRE_0066 = _LIVE.replace(
    "coalesce(s.founding, false), s.founding_discount_percent, s.founding_until, s.created_at, p.monthly_price",
    "false, null, null, null, p.monthly_price")


def read_plan(cursor: Any) -> PlanInfo:
    """The tenant's plan, read inside an open tenant transaction (``app.current_tenant_id()``).

    A tenant with no live subscription is on Growth (the existing-tenant default)."""
    cursor.execute("savepoint plan_read")
    try:
        cursor.execute(_LIVE)
        row = cursor.fetchone()
    except Exception as error:  # noqa: BLE001
        if not _schema_missing(error):
            raise
        cursor.execute("rollback to savepoint plan_read")
        cursor.execute(_LIVE_PRE_0066)
        row = cursor.fetchone()
    cursor.execute("release savepoint plan_read")
    if row is None:
        return definition_for(DEFAULT_PLAN)
    code, limits, status, founding, percent, until, created_at, db_price = row
    info = definition_for(str(code), limits)
    price = None
    if founding:
        price = founding_monthly_price(info.code, founding_start_date(until, created_at), percent,
                                       db_price)
    return PlanInfo(code=info.code, name=info.name, features=info.features, limits=info.limits,
                    status=str(status), founding=bool(founding), from_subscription=True,
                    founding_price=price, founding_until=_as_date(until),
                    founding_discount_percent=None if percent is None else int(percent))


def tenant_plan(tenant_id: str, url: str | None = None, *, fresh: bool = False) -> PlanInfo:
    """The tenant's plan (cached for a few seconds). Raises on a database error."""
    from .tenant_context import tenant_transaction  # noqa: PLC0415

    key = (str(url or ""), str(tenant_id))
    now = time.monotonic()
    if not fresh and _TTL > 0:
        with _CACHE_LOCK:
            hit = _CACHE.get(key)
        if hit and now - hit[1] < _TTL:
            return hit[0]
    with tenant_transaction(tenant_id, url) as cursor:
        info = read_plan(cursor)
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            _CACHE.clear()
        _CACHE[key] = (info, now)
    return info


# --- THE gate -----------------------------------------------------------------------------------
def plan_allows(tenant_id: str, feature: str, url: str | None = None) -> bool:
    """May this tenant use ``feature``? Always True while PLAN_ENFORCEMENT is off.

    A database error propagates (callers fail closed: the web gate answers 503, workers skip)."""
    if feature not in ALL_FEATURES:
        raise KeyError(f"unknown plan feature: {feature}")
    if not enforcement_enabled():
        return True
    return tenant_plan(tenant_id, url).allows(feature)


def plan_limit(tenant_id: str, key: str, url: str | None = None) -> int | None:
    """The tenant's numeric limit for ``key`` (None = unlimited; also None while enforcement is
    off, because nothing is limited then)."""
    if key not in LIMIT_KEYS:
        raise KeyError(f"unknown plan limit: {key}")
    if not enforcement_enabled():
        return None
    return tenant_plan(tenant_id, url).limit(key)


def cheapest_plan_for(feature: str) -> str:
    for code in PLAN_ORDER:
        if definition_for(code).allows(feature) or feature not in GATED_FEATURES:
            return code
    return PLAN_ORDER[-1]


# --- hard caps ----------------------------------------------------------------------------------
class PlanLimitError(Exception):
    """Adding one more row would pass a hard cap. ``message`` is safe to show to a person."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


_CAP_LABELS = {SEATS: ("seat", "seats", "team members"),
               CATALOGUE_PRODUCTS: ("product", "products", "catalogue products"),
               BOOKING_SPECIALISTS: ("specialist", "specialists", "booking specialists")}


def cap_message(info: PlanInfo, key: str, limit: int) -> str:
    return (f"Your {info.name} plan includes {limit:,} {_CAP_LABELS[key][2]} and you have "
            f"reached that. Existing ones are kept; upgrade your plan to add more.")


def check_cap(tenant_id: str, key: str, current: int, url: str | None = None, *,
              adding: int = 1) -> None:
    """Raise ``PlanLimitError`` when ``current + adding`` would pass the hard cap ``key``.

    ``current`` is the count of existing rows, read by the caller in the same scope. No-op while
    enforcement is off."""
    if key not in HARD_CAPS:
        raise KeyError(f"not a hard cap: {key}")
    if not enforcement_enabled():
        return
    info = tenant_plan(tenant_id, url)
    limit = info.limit(key)
    if limit is not None and current + adding > limit:
        raise PlanLimitError(cap_message(info, key, limit))


_COUNT_SQL = {
    SEATS: "select count(*) from public.tenant_users where tenant_id = app.current_tenant_id() "
           "and status in ('active', 'invited')",
    CATALOGUE_PRODUCTS: "select count(*) from public.products "
                        "where tenant_id = app.current_tenant_id()",
    BOOKING_SPECIALISTS: "select count(*) from public.booking_staff "
                         "where tenant_id = app.current_tenant_id()",
}


_LOCK_SQL = "select pg_advisory_xact_lock(hashtextextended(%s, 0))"


def _lock_key(tenant_id: str, key: str) -> str:
    return f"plan_cap:{tenant_id}:{key}"


@contextlib.contextmanager
def cap_lock(tenant_id: str, key: str, url: str | None = None) -> Iterator[None]:
    """Serialise additions of a capped resource for ONE tenant across processes, for callers
    whose count and insert cannot share a tenant transaction (seats: the membership insert runs
    in the platform transaction). Holds a session-level advisory lock on a dedicated connection
    from before the count until after the insert; closing the connection also releases it. No-op
    while enforcement is off (nothing is checked, nothing to serialise)."""
    if key not in HARD_CAPS:
        raise KeyError(f"not a hard cap: {key}")
    if not enforcement_enabled():
        yield
        return
    from .db import connect_platform  # noqa: PLC0415

    conn = connect_platform(url)
    locked = False
    try:
        with conn.cursor() as cursor:
            cursor.execute("set lock_timeout = '15s'")
            cursor.execute("select pg_advisory_lock(hashtextextended(%s, 0))",
                           (_lock_key(str(tenant_id), key),))
            locked = True
        conn.commit()
        yield
    finally:
        try:
            if locked:
                # Explicit: a pooled connection is parked, not closed, so the session lock
                # would otherwise outlive this block.
                conn.rollback()
                with conn.cursor() as cursor:
                    cursor.execute("select pg_advisory_unlock_all()")
                conn.commit()
        except Exception:  # noqa: BLE001 - a broken connection is really closed below
            logger.warning("cap lock release failed")
        finally:
            conn.close()


def check_cap_in(cursor: Any, key: str, *, adding: int = 1) -> None:
    """``check_cap`` inside an open tenant transaction: reads the plan and the current count
    itself, so the check and the insert that follows share one transaction. No queries at all
    while enforcement is off."""
    if key not in HARD_CAPS:
        raise KeyError(f"not a hard cap: {key}")
    if not enforcement_enabled():
        return
    # Per-tenant, per-resource transaction lock: a concurrent add waits here until this
    # transaction commits, then counts the committed row, so the cap cannot be exceeded.
    cursor.execute(_LOCK_SQL.replace("%s", "'plan_cap:' || app.current_tenant_id()::text || %s"),
                   (":" + key,))
    info = read_plan(cursor)
    limit = info.limit(key)
    if limit is None:
        return
    cursor.execute(_COUNT_SQL[key])
    if int(cursor.fetchone()[0]) + adding > limit:
        raise PlanLimitError(cap_message(info, key, limit))


def worker_allows(tenant_id: str, feature: str, url: str | None = None, *, what: str = "send"
                  ) -> bool:
    """Gate for background senders. False (and a log line) when the tenant's plan does not
    include ``feature`` or the plan could not be read (fail closed: never send on doubt)."""
    try:
        if plan_allows(tenant_id, feature, url):
            return True
    except Exception as error:  # noqa: BLE001
        logger.warning("plan check failed; skipping %s tenant=%s feature=%s error=%s", what,
                       tenant_id, feature, type(error).__name__)
        return False
    logger.info("plan gate: skipped %s tenant=%s feature=%s (not on this plan)", what, tenant_id,
                feature)
    return False


SKIP_REASON = "plan_not_included"


def worker_allows_in(cursor: Any, feature: str, *, what: str = "send") -> bool:
    """``worker_allows`` for code already inside a tenant transaction (the senders' own
    ``_stop_reason`` checks, which also run again under the dispatch lock). Always True while
    enforcement is off; fails closed (False) when the plan cannot be read."""
    if not enforcement_enabled():
        return True
    try:
        allowed = read_plan(cursor).allows(feature)
    except Exception as error:  # noqa: BLE001
        logger.warning("plan check failed; skipping %s feature=%s error=%s", what, feature,
                       type(error).__name__)
        return False
    if not allowed:
        logger.info("plan gate: skipped %s feature=%s (not on this plan)", what, feature)
    return allowed
