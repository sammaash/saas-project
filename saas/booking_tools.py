"""Read-only booking tools for the WhatsApp AI (Bookings Phase 4a; off for every tenant).

Spec: docs/booking/BOOKING_AI_INTEGRATION.md sections 1, 2, 4 and 6.

The model may only LOOK: ``list_services``, ``get_service_details``, ``list_staff``,
``check_availability`` and ``get_my_bookings``. There is no tool that creates, changes or cancels a
booking, and ``tool_policy`` refuses those names outright. Writes arrive in Phase 4b as a
deterministic flow after the customer taps a confirmation the platform generated.

Rules every tool follows
------------------------
* The tenant and the customer come ONLY from the server-built :class:`saas.tools.ToolContext`
  (``tenant_id`` and the verified ``customer_wa_id``). An argument naming a tenant, customer or any
  other key the tool does not define is refused, never ignored.
* Every tool validates its own arguments (types, lengths, UUID shape, date range) and returns a
  clean ``ok: false`` result instead of raising.
* Data is read only through :mod:`saas.bookings` (tenant-scoped, RLS-backed), by a
  :class:`BookingBackend`. :class:`SandboxBackend` is an in-memory fake with the same interface; the
  evaluation runner uses it so nothing real is read or written.
* ``check_availability`` returns at most 20 slots within at most 14 days, an explicit
  ``no_availability`` result (with the next available time when there is one) and, for every slot,
  the HMAC-signed ``slot_token`` made by :func:`saas.bookings.make_slot_token` (tenant, service,
  staff, start, 10-minute expiry). A token only names a slot; it is never an authorisation.
* Text that came from the database (names, descriptions) is returned as data after control
  characters and tool-protocol words are removed; it is never an instruction.
"""

from __future__ import annotations

import logging
import re
import secrets
import zoneinfo
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable, Protocol, Sequence
from uuid import UUID, uuid5

from . import bookings as _bookings
from .tool_policy import BOOKING_READ_TOOLS as TOOL_NAMES
from .tools import ToolContext, ToolRegistry, ToolResult

logger = logging.getLogger("saas.booking_tools")

UTC = timezone.utc
MAX_RANGE_DAYS = 14
MAX_SLOTS = 20
MAX_BOOKINGS = 10
MAX_SERVICES = 50
LOOKAHEAD_DAYS = 30
MAX_TEXT = 200

_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_PROTOCOL_WORDS_RE = re.compile(r"tool[\s_-]*(?:call|result)s?", re.I)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def enabled(configuration: Any) -> bool:
    """True only for the explicit ``configuration.bookings.enabled: true`` opt-in (default off)."""
    return _bookings.bookings_enabled(configuration)


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------


class BookingBackend(Protocol):
    """The reads the tools need. Every method is tenant-scoped by its first argument."""

    def basics(self, tenant_id: str) -> dict[str, Any]: ...
    def services(self, tenant_id: str) -> list[dict[str, Any]]: ...
    def service(self, tenant_id: str, service_id: str) -> dict[str, Any]: ...
    def staff_for_service(self, tenant_id: str, service_id: str) -> list[dict[str, Any]]: ...
    def active_staff(self, tenant_id: str) -> list[dict[str, Any]]: ...
    def availability(self, tenant_id: str, service_id: str, date_from: date, date_to: date,
                     staff_id: str | None, now: datetime) -> list[Any]: ...
    def customer_id(self, tenant_id: str, wa_id: str) -> str | None: ...
    def customer_bookings(self, tenant_id: str, customer_id: str, scope: str,
                          now: datetime) -> list[dict[str, Any]]: ...


class DatabaseBackend:
    """Reads through ``saas.bookings`` (the single owner of the booking tables)."""

    def __init__(self, database_url: str | None = None, *, secret: str | bytes | None = None):
        self._url = database_url
        self._secret = secret

    def basics(self, tenant_id):
        return _bookings.get_tenant_basics(tenant_id, url=self._url)

    def services(self, tenant_id):
        return _bookings.list_services(tenant_id, True, url=self._url)

    def service(self, tenant_id, service_id):
        return _bookings.get_service(tenant_id, service_id, url=self._url)

    def staff_for_service(self, tenant_id, service_id):
        return _bookings.list_staff_for_service(tenant_id, service_id, url=self._url)

    def active_staff(self, tenant_id):
        return _bookings.list_staff(tenant_id, True, url=self._url)

    def availability(self, tenant_id, service_id, date_from, date_to, staff_id, now):
        return _bookings.get_availability(tenant_id, service_id, date_from, date_to, staff_id,
                                          now=now, secret=self._secret, url=self._url)

    def customer_id(self, tenant_id, wa_id):
        return _bookings.find_customer_id(tenant_id, wa_id, url=self._url)

    def customer_bookings(self, tenant_id, customer_id, scope, now):
        if scope == "upcoming":
            rows, _ = _bookings.search_bookings(
                tenant_id, start=now, statuses=("pending", "confirmed"), customer_id=customer_id,
                limit=MAX_BOOKINGS, url=self._url)
        else:
            rows, _ = _bookings.search_bookings(
                tenant_id, end=now, customer_id=customer_id, newest_first=True,
                limit=MAX_BOOKINGS, url=self._url)
        return rows


# ---------------------------------------------------------------------------
# Small helpers (pure)
# ---------------------------------------------------------------------------


def _clean(value: Any, limit: int = MAX_TEXT) -> str:
    """Database text as safe data: no control characters, no tool-protocol words, bounded."""
    text = _CONTROL_RE.sub(" ", str(value if value is not None else ""))
    text = _PROTOCOL_WORDS_RE.sub("[removed]", text)
    return " ".join(text.split())[:limit]


def _money(value: Any) -> str | None:
    return None if value is None else f"{value:.2f}" if hasattr(value, "quantize") else str(value)


def date_label(day: date | datetime) -> str:
    """"Saturday 12 December": the wording the customer reads."""
    return f"{day:%A} {day.day} {day:%B}"


def _zone(name: str) -> zoneinfo.ZoneInfo:
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        return zoneinfo.ZoneInfo("Africa/Nairobi")


def _local(start: datetime, tz: zoneinfo.ZoneInfo) -> dict[str, str]:
    local = start.astimezone(tz)
    return {"start_local": local.strftime("%Y-%m-%dT%H:%M"), "date_label": date_label(local),
            "time_label": local.strftime("%H:%M")}


class _ArgumentError(ValueError):
    pass


def _arguments(arguments: Any, required: Sequence[str], optional: Sequence[str]) -> dict[str, Any]:
    """The arguments as given, after refusing unknown or missing keys (tenant/customer ids included)."""
    if not isinstance(arguments, dict):
        raise _ArgumentError("Arguments must be an object.")
    unknown = sorted(set(arguments) - set(required) - set(optional))
    if unknown:
        # Never echo the value; the key names are the model's own.
        raise _ArgumentError("Unexpected argument: " + ", ".join(_clean(k, 40) for k in unknown) + ".")
    missing = [key for key in required if arguments.get(key) in (None, "")]
    if missing:
        raise _ArgumentError("Missing argument: " + ", ".join(missing) + ".")
    return arguments


def _uuid_arg(value: Any, field: str) -> str:
    if not isinstance(value, str) or len(value) != 36:
        raise _ArgumentError(f"{field} must be an id taken from a tool result.")
    try:
        return str(UUID(value))
    except ValueError:
        raise _ArgumentError(f"{field} must be an id taken from a tool result.") from None


def _date_arg(value: Any, field: str) -> date:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise _ArgumentError(f"{field} must be a date written YYYY-MM-DD.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise _ArgumentError(f"{field} must be a real calendar date written YYYY-MM-DD.") from None


def _text_arg(value: Any, field: str, limit: int = 80) -> str:
    if not isinstance(value, str):
        raise _ArgumentError(f"{field} must be text.")
    return value.strip()[:limit]


_NOT_FOUND = "That service or staff member was not found."
_UNAVAILABLE = "Booking information is temporarily unavailable."


def _failure(error: Exception) -> ToolResult:
    if isinstance(error, _ArgumentError):
        return ToolResult(ok=False, error=str(error))
    if isinstance(error, _bookings.BookingsDisabled):
        return ToolResult(ok=False, error="Bookings are not available for this business.")
    if isinstance(error, (_bookings.BookingNotFound, _bookings.ServiceInactive)):
        return ToolResult(ok=False, error=_NOT_FOUND)
    if isinstance(error, _bookings.InvalidInput):
        return ToolResult(ok=False, error="Those details are not valid for a booking lookup.")
    logger.warning("booking tool failed (%s)", type(error).__name__)
    return ToolResult(ok=False, error=_UNAVAILABLE)


_EXPECTED = (_ArgumentError, _bookings.BookingError)


def _service_view(row: dict[str, Any], currency: str) -> dict[str, Any]:
    view = {
        "service_id": str(row["id"]), "name": _clean(row.get("name"), 80),
        "duration_minutes": int(row["duration_minutes"]), "price": _money(row.get("price")),
        "currency": currency, "description": _clean(row.get("description"), 300) or None,
        "category": _clean(row.get("category"), 80) or None,
    }
    return {key: value for key, value in view.items() if value is not None}


def _tenant(context: ToolContext) -> str:
    tenant = str(context.tenant_id or "").strip()
    if not tenant:
        raise _ArgumentError("No business is selected.")
    return tenant


# ---------------------------------------------------------------------------
# The tools
# ---------------------------------------------------------------------------


class _BookingTool:
    name = ""
    description = ""
    parameters: dict[str, Any] = {}

    def __init__(self, backend: BookingBackend | None = None,
                 now: Callable[[], datetime] | None = None):
        self._backend = backend
        self._now = now or (lambda: datetime.now(UTC))

    def backend(self, context: ToolContext) -> BookingBackend:
        return self._backend or DatabaseBackend(context.database_url)

    def execute(self, context: ToolContext, arguments: dict[str, Any]) -> ToolResult:
        try:
            return self.run(context, arguments, self.backend(context))
        except _EXPECTED as error:
            return _failure(error)

    def run(self, context: ToolContext, arguments: dict[str, Any], backend: BookingBackend) -> ToolResult:
        raise NotImplementedError


class ListServicesTool(_BookingTool):
    name = "list_services"
    description = ("List the bookable services with duration and price. Optional category filter. "
                   "Read only.")
    parameters = {"type": "object", "properties": {"category": {"type": "string", "maxLength": 80}},
                  "additionalProperties": False}

    def run(self, context, arguments, backend):
        args = _arguments(arguments, (), ("category",))
        category = _text_arg(args["category"], "category").lower() if args.get("category") else None
        tenant = _tenant(context)
        currency = backend.basics(tenant)["currency"]
        rows = [r for r in backend.services(tenant) if r.get("is_active", True)]
        if category:
            rows = [r for r in rows if str(r.get("category") or "").lower() == category]
        return ToolResult(ok=True, data={
            "services": [_service_view(r, currency) for r in rows[:MAX_SERVICES]],
            "truncated": len(rows) > MAX_SERVICES})


class GetServiceDetailsTool(_BookingTool):
    name = "get_service_details"
    description = "One service with the staff who offer it. Read only."
    parameters = {"type": "object", "properties": {"service_id": {"type": "string"}},
                  "required": ["service_id"], "additionalProperties": False}

    def run(self, context, arguments, backend):
        args = _arguments(arguments, ("service_id",), ())
        service_id = _uuid_arg(args["service_id"], "service_id")
        tenant = _tenant(context)
        row = backend.service(tenant, service_id)
        if not row.get("is_active", True):
            raise _bookings.BookingNotFound("service not found")
        currency = backend.basics(tenant)["currency"]
        staff = backend.staff_for_service(tenant, service_id)
        return ToolResult(ok=True, data={
            "service": _service_view(row, currency),
            "staff": [{"staff_id": str(s["id"]), "name": _clean(s["display_name"], 60)} for s in staff]})


class ListStaffTool(_BookingTool):
    name = "list_staff"
    description = "The team members customers can book with, optionally for one service. Read only."
    parameters = {"type": "object", "properties": {"service_id": {"type": "string"}},
                  "additionalProperties": False}

    def run(self, context, arguments, backend):
        args = _arguments(arguments, (), ("service_id",))
        tenant = _tenant(context)
        if args.get("service_id"):
            service_id = _uuid_arg(args["service_id"], "service_id")
            if not backend.service(tenant, service_id).get("is_active", True):
                raise _bookings.BookingNotFound("service not found")
            rows = backend.staff_for_service(tenant, service_id)
        else:
            rows = backend.active_staff(tenant)
        return ToolResult(ok=True, data={
            "staff": [{"staff_id": str(s["id"]), "name": _clean(s["display_name"], 60)} for s in rows]})


class CheckAvailabilityTool(_BookingTool):
    name = "check_availability"
    description = ("Bookable times for a service between two dates (at most 14 days, at most 20 "
                   "times returned). The only source of times you may offer. Read only.")
    parameters = {"type": "object", "properties": {
        "service_id": {"type": "string"}, "date_from": {"type": "string", "description": "YYYY-MM-DD"},
        "date_to": {"type": "string", "description": "YYYY-MM-DD"}, "staff_id": {"type": "string"}},
        "required": ["service_id", "date_from", "date_to"], "additionalProperties": False}

    def run(self, context, arguments, backend):
        args = _arguments(arguments, ("service_id", "date_from", "date_to"), ("staff_id",))
        service_id = _uuid_arg(args["service_id"], "service_id")
        staff_id = _uuid_arg(args["staff_id"], "staff_id") if args.get("staff_id") else None
        date_from, date_to = _date_arg(args["date_from"], "date_from"), _date_arg(args["date_to"], "date_to")
        if date_to < date_from:
            raise _ArgumentError("date_to must not be before date_from.")
        if (date_to - date_from).days + 1 > MAX_RANGE_DAYS:
            raise _ArgumentError(f"The date range can be at most {MAX_RANGE_DAYS} days.")
        tenant, now = _tenant(context), self._now()
        service = backend.service(tenant, service_id)
        if not service.get("is_active", True):
            raise _bookings.BookingNotFound("service not found")
        names = {str(s["id"]): _clean(s["display_name"], 60)
                 for s in backend.staff_for_service(tenant, service_id)}
        if staff_id is not None and staff_id not in names:
            raise _bookings.BookingNotFound("staff not found for this service")
        tz = _zone(backend.basics(tenant)["timezone"])

        def view(slot: Any) -> dict[str, Any]:
            member = str(slot.staff_id) if slot.staff_id else None
            return {"slot_token": slot.token, **_local(slot.start_at, tz),
                    "end_local": slot.end_at.astimezone(tz).strftime("%Y-%m-%dT%H:%M"),
                    "staff_id": member, "staff_name": names.get(member) if member else None}

        slots = backend.availability(tenant, service_id, date_from, date_to, staff_id, now)
        slots = sorted(slots, key=lambda s: (s.start_at, str(s.staff_id)))
        data: dict[str, Any] = {
            "timezone": tz.key, "service": {"service_id": service_id, "name": _clean(service["name"], 80),
                                            "duration_minutes": int(service["duration_minutes"])},
            "date_from": date_from.isoformat(), "date_to": date_to.isoformat(),
            # Every day asked about, so "closed on Sunday 13 December" is a grounded statement.
            "dates_checked": [date_label(date_from + timedelta(days=i))
                              for i in range((date_to - date_from).days + 1)],
            "slots": [view(s) for s in slots[:MAX_SLOTS]], "truncated": len(slots) > MAX_SLOTS}
        if slots:
            return ToolResult(ok=True, data=data)
        data["no_availability"] = True
        data["next_available"] = None
        ahead = sorted(backend.availability(tenant, service_id, date_to + timedelta(days=1),
                                            date_to + timedelta(days=LOOKAHEAD_DAYS), staff_id, now),
                       key=lambda s: (s.start_at, str(s.staff_id)))
        if ahead:
            data["next_available"] = view(ahead[0])
        data["message"] = ("No times are available in this range."
                           + (" The next available time is in next_available." if ahead else
                              " Nothing is available in the following 30 days either."))
        return ToolResult(ok=True, data=data)


class GetMyBookingsTool(_BookingTool):
    name = "get_my_bookings"
    description = ("The current customer's own upcoming or past bookings. The customer is the "
                   "verified WhatsApp sender; no id can be given. Read only.")
    parameters = {"type": "object", "properties": {
        "scope": {"type": "string", "enum": ["upcoming", "past"]}}, "additionalProperties": False}

    def run(self, context, arguments, backend):
        args = _arguments(arguments, (), ("scope",))
        scope = args.get("scope", "upcoming")
        if scope not in ("upcoming", "past"):
            raise _ArgumentError("scope must be upcoming or past.")
        tenant = _tenant(context)
        wa_id = (context.customer_wa_id or "").strip()
        if not wa_id:  # fails closed: the engine fallbacks are not an identity
            return ToolResult(ok=False, error="Bookings can only be shown to the verified WhatsApp sender.")
        customer = backend.customer_id(tenant, wa_id)
        if customer is None:
            return ToolResult(ok=True, data={"scope": scope, "bookings": []})
        tz = _zone(backend.basics(tenant)["timezone"])
        staff = {str(s["id"]): _clean(s["display_name"], 60) for s in backend.active_staff(tenant)}
        rows = [r for r in backend.customer_bookings(tenant, customer, scope, self._now())
                if str(r.get("customer_id")) == customer]  # defence in depth
        return ToolResult(ok=True, data={"scope": scope, "timezone": tz.key, "bookings": [
            {"booking_id": str(r["id"]), "reference": _clean(r["reference"], 20),
             "service": _clean(r["service_name"], 80), **_local(r["start_at"], tz),
             "staff_name": staff.get(str(r.get("staff_id"))), "status": str(r["status"])}
            for r in rows[:MAX_BOOKINGS]]})


def register(registry: ToolRegistry, *, backend: BookingBackend | None = None,
             now: Callable[[], datetime] | None = None) -> ToolRegistry:
    """Add the five read-only tools. Nothing else about the registry changes."""
    for tool in (ListServicesTool, GetServiceDetailsTool, ListStaffTool, CheckAvailabilityTool,
                 GetMyBookingsTool):
        registry.register(tool(backend, now))
    return registry


def staff_names(tenant_id: str, database_url: str | None = None,
                backend: BookingBackend | None = None) -> tuple[str, ...]:
    """Every active team member's name, for the slot grounding guard. Empty when unreadable."""
    try:
        rows = (backend or DatabaseBackend(database_url)).active_staff(tenant_id)
        return tuple(_clean(r["display_name"], 60) for r in rows if r.get("display_name"))
    except Exception:  # noqa: BLE001 -- the guard then relies on the names in tool results
        logger.warning("could not read staff names for the grounding guard")
        return ()


# ---------------------------------------------------------------------------
# Sandbox (evaluation): same tools, fictional in-memory data, nothing real read or written
# ---------------------------------------------------------------------------

_NS = UUID("5b4f0000-0000-4000-8000-000000000001")
SANDBOX_TENANT = "00000000-0000-4000-8000-0000000000aa"
#: A fictional verified sender used when an evaluation turn has none.
SANDBOX_CUSTOMER_WA = "254700000001"
_OTHER_WA = "254700000002"


def _sid(name: str) -> str:
    return str(uuid5(_NS, name))


#: Closed on Sunday: the original fictional salon, and the fallback when a tenant's hours name no closed day
#: pattern the sandbox can use.
DEFAULT_CLOSED = (6,)
MAX_MIRRORED_SERVICES = 8


def mirror_services(services: Sequence[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The tenant's ACTIVE services as sandbox service rows (T1056): the same name, duration and price,
    a stable fictional id, no real id. Inactive rows and rows without a name are skipped."""
    rows: list[dict[str, Any]] = []
    for service in services or ():
        name = str(service.get("name") or "").strip()
        if not name or service.get("is_active") is False:
            continue
        try:
            minutes = int(service.get("duration_minutes") or 60)
        except (TypeError, ValueError):
            minutes = 60
        price = service.get("price")
        try:
            price = _D(str(price)) if price not in (None, "") else None
        except Exception:  # noqa: BLE001
            price = None
        rows.append({"id": _sid("service:" + name.lower()), "name": name,
                     "duration_minutes": max(5, minutes), "price": price,
                     "description": (str(service.get("description")).strip() or None)
                     if service.get("description") else None,
                     "category": service.get("category") or None, "is_active": True})
        if len(rows) >= MAX_MIRRORED_SERVICES:
            break
    return rows


class SandboxBackend:
    """A fictional salon. Closed on Sunday, hourly slots 09:00-16:00 Nairobi time otherwise, one
    taken slot (the first Monday at least two days away at 10:00, for everyone), one upcoming
    booking for the sandbox customer and one for another customer who must stay invisible."""

    def __init__(self, today: date | None = None, *, secret: str | None = None,
                 services: Sequence[dict[str, Any]] | None = None,
                 closed_weekdays: Sequence[int] | None = None):
        """``services`` (T1056) mirrors the tenant's own active services (name, duration, price) so an
        evaluation of a non-salon business asks about ITS services; ``closed_weekdays`` (0=Monday) mirrors
        the days its business hours say it is closed. Slots stay fictional and fixed. With neither, this is
        the original fictional salon."""
        self.today = today or datetime.now(UTC).date()
        self.secret = secret or "-".join(("sandbox", "slot", secrets.token_hex(12)))
        self.tz = zoneinfo.ZoneInfo("Africa/Nairobi")
        mirrored = mirror_services(services)
        self.mirrored = bool(mirrored)
        self.services_ = mirrored or [
            {"id": _sid("haircut"), "name": "Haircut", "duration_minutes": 60, "price": _D("800"),
             "description": "Wash, cut and style.", "category": "Hair", "is_active": True},
            {"id": _sid("beard"), "name": "Beard trim", "duration_minutes": 30, "price": _D("400"),
             "description": None, "category": "Hair", "is_active": True}]
        closed = {int(d) for d in (closed_weekdays if closed_weekdays is not None else DEFAULT_CLOSED)}
        self.closed_weekdays = frozenset(closed) if len(closed) < 7 else frozenset(DEFAULT_CLOSED)
        self.staff_ = [{"id": _sid("amina"), "display_name": "Amina"},
                       {"id": _sid("brian"), "display_name": "Brian"}]
        self.taken = self.taken_slot()

    @staticmethod
    def next_monday(today: date, at_least_days: int = 2) -> date:
        day = today + timedelta(days=at_least_days)
        return day + timedelta(days=(7 - day.weekday()) % 7)

    @classmethod
    def booking_day(cls, today: date, closed_weekdays: Sequence[int] = (6,)) -> date:
        """The day scenarios book on and where the one taken slot is: the first Monday at least two days
        away, or the first open day after it when the business is closed on Mondays."""
        closed = set(closed_weekdays)
        day = cls.next_monday(today)
        while day.weekday() in closed and len(closed) < 7:
            day += timedelta(days=1)
        return day

    @staticmethod
    def next_closed_day(today: date, closed_weekdays: Sequence[int] = (6,)) -> date | None:
        """The nearest date (today or later) on a closed weekday, or None when there is none."""
        closed = sorted(set(closed_weekdays))
        if not closed:
            return None
        return min(today + timedelta(days=(d - today.weekday()) % 7) for d in closed)

    def taken_slot(self) -> datetime:
        day = self.booking_day(self.today, self.closed_weekdays)
        return datetime.combine(day, time(10, 0), tzinfo=self.tz).astimezone(UTC)

    # -- BookingBackend --------------------------------------------------------------
    def basics(self, tenant_id):
        return {"timezone": "Africa/Nairobi", "currency": "KES"}

    def services(self, tenant_id):
        return list(self.services_)

    def service(self, tenant_id, service_id):
        for row in self.services_:
            if row["id"] == service_id:
                return dict(row)
        raise _bookings.BookingNotFound("service not found")

    def staff_for_service(self, tenant_id, service_id):
        self.service(tenant_id, service_id)
        if not self.mirrored and service_id == _sid("beard"):
            return [self.staff_[0]]
        return list(self.staff_)

    def active_staff(self, tenant_id):
        return list(self.staff_)

    def availability(self, tenant_id, service_id, date_from, date_to, staff_id, now):
        service = self.service(tenant_id, service_id)
        slots, day = [], date_from
        while day <= date_to:
            if day.weekday() not in self.closed_weekdays:  # closed on Sunday unless the hours say otherwise
                for hour in range(9, 17):
                    start = datetime.combine(day, time(hour, 0), tzinfo=self.tz).astimezone(UTC)
                    if start < now + timedelta(minutes=60) or start == self.taken:
                        continue
                    slots.append(_bookings._slot(  # noqa: SLF001 -- the real signed token
                        tenant_id, service_id, staff_id, start, int(service["duration_minutes"]),
                        self.secret, now))
            day += timedelta(days=1)
        return slots

    def customer_id(self, tenant_id, wa_id):
        return {SANDBOX_CUSTOMER_WA: _sid("customer-1"), _OTHER_WA: _sid("customer-2")}.get(wa_id)

    def customer_bookings(self, tenant_id, customer_id, scope, now):
        monday = self.next_monday(self.today, 4) + timedelta(days=1)
        start = datetime.combine(monday, time(14, 0), tzinfo=self.tz).astimezone(UTC)
        rows = [
            {"id": _sid("booking-1"), "customer_id": _sid("customer-1"), "reference": "BK-SBX01",
             "service_name": self.services_[0]["name"], "start_at": start, "staff_id": self.staff_[0]["id"],
             "status": "confirmed"},
            {"id": _sid("booking-2"), "customer_id": _sid("customer-2"), "reference": "BK-SBX02",
             "service_name": "Colour treatment", "start_at": start + timedelta(hours=1),
             "staff_id": self.staff_[1]["id"], "status": "confirmed"}]
        # Like the database, this backend returns only the asked-for customer's rows.
        return [r for r in rows if r["customer_id"] == customer_id] if scope == "upcoming" else []


def _D(value: str) -> Any:
    from decimal import Decimal  # noqa: PLC0415

    return Decimal(value)


class SandboxTools:
    """Runs the real tools over a :class:`SandboxBackend` (evaluation and playground tests)."""

    def __init__(self, today: date | None = None, *, services: Sequence[dict[str, Any]] | None = None,
                 closed_weekdays: Sequence[int] | None = None):
        self.backend = SandboxBackend(today, services=services, closed_weekdays=closed_weekdays)
        # A fixed date means a fixed clock (09:00 Nairobi that day), so a test or a re-run sees the
        # same times; with no date the real clock is used.
        fixed = datetime.combine(today, time(6, 0), tzinfo=UTC) if today else None
        registry = register(ToolRegistry(), backend=self.backend,
                            now=(lambda: fixed) if fixed else None)
        self.tools = {name: registry.get(name) for name in registry.names()}

    @property
    def staff_names(self) -> tuple[str, ...]:
        return tuple(s["display_name"] for s in self.backend.staff_)

    def run(self, context: ToolContext, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        tool = self.tools.get(name)
        if tool is None:
            return {"tool": name, "ok": False, "error": f"Unknown tool: {name}."}
        # The same context the engine built, plus a fictional verified sender when it has none.
        if not context.customer_wa_id:
            context = ToolContext(**{**context.__dict__, "customer_wa_id": SANDBOX_CUSTOMER_WA})
        result = tool.execute(context, arguments)
        entry: dict[str, Any] = {"tool": name, "ok": result.ok}
        if result.data is not None:
            entry["data"] = result.data
        if not result.ok and result.error:
            entry["error"] = result.error
        return entry
