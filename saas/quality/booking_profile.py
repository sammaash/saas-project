"""What the booking evaluation sandbox mirrors from the tenant (T1056).

The booking scenarios used to run against ONE fictional salon ("Haircut", KSh 800, closed on Sunday) while
the bot's prompt described the tenant's real services, so a consulting business was asked about haircuts and
failed ``booking.ask_prices`` / ``closed_day`` / ``taken_slot`` for a reason that was not the bot's. The
profile built here carries the tenant's ACTIVE services (name, duration, price) and the weekdays its
business hours say it is closed. The sandbox backend serves exactly those services over fictional,
deterministic slots; nothing real is read or written. A tenant with no active service keeps the salon.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

from .grounding import weekdays_in_text

DEFAULT_CLOSED: tuple[int, ...] = (6,)
_CLOSED_VALUE_RE = re.compile(r"\b(?:closed|off|not\s+open|no\s+service|n/?a|none)\b|^\s*[-\u2013\u2014]\s*$", re.I)


@dataclass(frozen=True)
class BookingProfile:
    #: The tenant's active services as plain rows (empty = use the fictional salon).
    services: tuple[dict[str, Any], ...] = ()
    closed_weekdays: tuple[int, ...] = DEFAULT_CLOSED

    @property
    def mirrored(self) -> bool:
        return bool(self.services)

    @property
    def primary(self) -> str:
        """The service name the scenarios ask about."""
        return str(self.services[0]["name"]) if self.services else "Haircut"

    @property
    def primary_price(self) -> Decimal | None:
        """The primary service's price when it is greater than zero (a free service has no amount to state)."""
        if not self.services:
            return Decimal("800")
        try:
            price = Decimal(str(self.services[0].get("price")))
        except (InvalidOperation, TypeError, ValueError):
            return None
        return price if price > 0 else None

    def sandbox_args(self) -> dict[str, Any]:
        """Keyword arguments for ``booking_tools.SandboxTools`` / ``SandboxBackend`` / ``FlowSession``."""
        return {"services": list(self.services) or None, "closed_weekdays": self.closed_weekdays}


def _closed_value(value: Any) -> bool:
    if isinstance(value, Mapping):
        if value.get("closed") is True or value.get("open") is False or value.get("is_open") is False:
            return True
        return any(_closed_value(v) for k, v in value.items() if str(k).lower() in ("hours", "value", "text"))
    return isinstance(value, str) and bool(_CLOSED_VALUE_RE.search(value))


def closed_weekdays(business_hours: Any) -> tuple[int, ...]:
    """Weekdays (0=Monday) the business hours say are closed. A day the hours name as closed is closed; with
    open days named and others not mentioned, the unmentioned days are closed too. Anything the sandbox
    cannot read (no day named, or every day closed) falls back to the salon's Sunday."""
    named: set[int] = set()
    closed: set[int] = set()

    def keyed(key: str) -> set[int]:
        return weekdays_in_text(key.replace("_", "-") if key.count("_") == 1 else key.replace("_", " "))

    if isinstance(business_hours, Mapping):
        for key, value in business_hours.items():
            days = keyed(str(key))
            if not days and isinstance(value, str):
                days = weekdays_in_text(value)
            named |= days
            if _closed_value(value):
                closed |= days
    elif isinstance(business_hours, str):
        for segment in re.split(r"[;\n]|,(?=\s*[A-Za-z])", business_hours):
            days = weekdays_in_text(segment)
            named |= days
            if _CLOSED_VALUE_RE.search(segment):
                closed |= days
    opened = named - closed
    if not opened:
        return DEFAULT_CLOSED
    result = (closed | (set(range(7)) - named)) if named else set(DEFAULT_CLOSED)
    return tuple(sorted(result)) if len(result) < 7 else DEFAULT_CLOSED


def active_services(rows: Sequence[Mapping[str, Any]] | None) -> tuple[dict[str, Any], ...]:
    """Plain, JSON-safe rows (name, duration_minutes, price, description, category) of the ACTIVE services."""
    out: list[dict[str, Any]] = []
    for row in rows or ():
        name = str(row.get("name") or "").strip()
        if not name or row.get("is_active") is False:
            continue
        price = row.get("price")
        out.append({
            "name": name, "duration_minutes": row.get("duration_minutes") or 60,
            "price": None if price in (None, "") else str(price),
            "description": row.get("description") or None, "category": row.get("category") or None,
            "is_active": True})
    return tuple(out)


def profile_from_snapshot(snapshot: Mapping[str, Any]) -> BookingProfile:
    """The sandbox profile for one evaluation: the active services carried in ``snapshot['booking_services']``
    (read once by the runner from the tenant's own rows) and the closed days of its business hours."""
    services = active_services(snapshot.get("booking_services"))
    if not services:
        return BookingProfile()
    hours = (snapshot.get("settings") or {}).get("business_hours")
    return BookingProfile(services=services, closed_weekdays=closed_weekdays(hours))
