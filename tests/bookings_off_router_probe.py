"""Bookings Phase 4b-1: a fingerprint of the booking ROUTER for a tenant WITHOUT bookings.

The 4a probe (``bookings_off_probe.py``) pins prompts, allowed tools and replies. This one pins the
decision the webhook makes before any of that: does a message (with any open brief, any open
quotation, any booking wording) enter the booking flow? With ``configuration.bookings.enabled`` not
exactly true the answer must be "no" for every input, so routing, prompts, tools and replies stay
exactly what they were. ``fingerprint()`` returns plain data, recorded in
``tests/bookings_off_router_golden.json``.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from platform_admin.services import booking_flow as flow

NOW = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)
#: Every shape a tenant WITHOUT bookings can have: a product tenant, a services tenant with the flag
#: off, and malformed or look-alike values that are not the explicit boolean true.
CONFIGURATIONS: dict[str, Any] = {
    "none": None,
    "empty": {},
    "product": {"quality": {"grounding_guard": True}},
    "services_off": {"business_model": "services", "bookings": {"enabled": False}},
    "hybrid_off": {"business_model": "hybrid", "bookings": {"enabled": False}, "quotations": {"enabled": True}},
    "no_enabled_key": {"bookings": {}},
    "string_true": {"bookings": {"enabled": "true"}},
    "one": {"bookings": {"enabled": 1}},
    "null_bookings": {"bookings": None},
    "not_a_mapping": "bookings",
}
TEXTS = (
    "I want to book a haircut", "book an appointment for Monday", "I want a haircut on Monday",
    "Can I get an appointment tomorrow at 3pm?", "reserve a slot", "cancel my booking",
    "reschedule my appointment", "yes", "ok", "12", "Monday", "talk to a human",
    "I need a quotation for a cake", "how much is a haircut?", "hello", "",
)


def _brief(stage: str) -> dict[str, Any]:
    return {**flow._new_brief(NOW), "stage": stage}  # noqa: SLF001 - the probe builds real briefs


BRIEFS = {"none": None, "service": _brief("service"), "date": _brief("date"), "slots": _brief("slots"),
          "confirm": _brief("confirm"), "done": _brief("done")}


def rows_for(configuration: Any) -> list[list[Any]]:
    """``[text, brief, quotation_open, route(), applies()]`` for every input and state."""
    rows = []
    for text in TEXTS:
        for brief_label, brief in BRIEFS.items():
            for quotation_open in (False, True):
                rows.append([text, brief_label, quotation_open,
                             flow.route(configuration, text, brief, quotation_open=quotation_open, now=NOW),
                             flow.applies(text, brief, configuration)])
    return rows


def fingerprint() -> dict[str, Any]:
    """Per configuration: how many inputs were asked, how many were routed (must be 0) and a digest of
    every decision."""
    out: dict[str, Any] = {}
    for label, configuration in CONFIGURATIONS.items():
        rows = rows_for(configuration)
        out[label] = {
            "asked": len(rows), "routed": sum(1 for r in rows if r[3] or r[4]),
            "sha256": hashlib.sha256(json.dumps(rows, sort_keys=True).encode("utf-8")).hexdigest()}
    return out


if __name__ == "__main__":  # pragma: no cover - used to record the golden values
    print(json.dumps(fingerprint(), indent=1, sort_keys=True))
