"""Plain words for business owners and staff (UI-1): one place for the text the business dashboard
shows instead of internal codes. Pure functions: no database, no network, no request."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from .catalogue import AVAILABILITY_TEXT

#: Shown whenever this server does not send WhatsApp messages. The block itself is elsewhere.
SENDING_PAUSED = "Sending is paused. Contact Samma."

WALK_IN = "Walk-in, no number"
NOT_SHARED = "Number not shared"
_PHONE_RE = re.compile(r"\+?[0-9]{5,20}|\+?[0-9]{2,6}\*{2,8}[0-9]{2,6}")  # full, or masked for display

#: One WhatsApp number's state, in the owner's words (``tenant_channels.status`` plus the
#: WhatsApp Business app link).
CHANNEL_TEXT = {
    "active": "Connected",
    "pending": "Being set up",
    "disabled": "Switched off",
    "disconnected": "Disconnected",
    "none": "Not connected",
}


def contact_label(wa_id: Any, phone: Any = None) -> str:
    """How to show a customer's WhatsApp contact: the number, or why there is none. Never an
    internal id (``walkin:...``, ``phone:...`` or a WhatsApp username id)."""
    text = str(wa_id or "").strip()
    if text.startswith("phone:"):
        text = text[len("phone:"):]
    if _PHONE_RE.fullmatch(text):
        return text
    known = str(phone or "").strip()
    if _PHONE_RE.fullmatch(known):
        return known
    if str(wa_id or "").startswith("walkin:"):
        return WALK_IN
    return NOT_SHARED


def money_label(value: Any, currency: Any) -> str:
    """``KES 2,500`` or ``KES 2,500.50``; a dash when there is no usable price."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return "—"
    if not amount.is_finite():
        return "—"
    amount = amount.quantize(Decimal("0.01"))
    text = f"{amount:,.0f}" if amount == amount.to_integral_value() else f"{amount:,.2f}"
    return f"{str(currency or '').strip().upper()} {text}".strip()


def availability_label(value: Any) -> str:
    code = str(value or "")
    if not code:
        return "—"
    return AVAILABILITY_TEXT.get(code) or code.replace("_", " ").capitalize()


def handover_summary(request: Mapping[str, Any] | None) -> str:
    """Why a customer was passed to the team and what about, as short sentences (may be empty)."""
    request = request or {}
    reason = str(request.get("reason") or "")
    parts = []
    if reason and reason != "customer_request":  # "asked for a person" is already on the page
        parts.append(f"Reason: {reason.replace('_', ' ')}.")
    about = str(request.get("requested_product") or "").strip()
    if about:
        parts.append(f"About: {about}.")
    return " ".join(parts)


def _is_disconnected(channel: Mapping[str, Any], imports: Mapping[str, Mapping[str, Any]]) -> bool:
    row = imports.get(str(channel["id"]))
    return bool(row and row.get("disconnected_at"))


def channel_state(channel: Mapping[str, Any], imports: Mapping[str, Mapping[str, Any]]) -> str:
    """A key of ``CHANNEL_TEXT`` for one number. A switched-off number stays "Switched off"."""
    status = str(channel.get("status") or "")
    if status != "disabled" and _is_disconnected(channel, imports):
        return "disconnected"
    return status if status in ("active", "pending", "disabled") else "pending"


def connection_state(channels: Iterable[Mapping[str, Any]],
                     imports: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """The business's WhatsApp state from its numbers, never from a sign-up attempt:
    ``{"state", "label", "disconnected": [channel, ...]}``. One disconnected number always wins, so
    "Connected" is never shown while Samma cannot send from a number that is in use."""
    rows = [(c, channel_state(c, imports)) for c in channels]
    states = {state for _c, state in rows}
    state = next((s for s in ("disconnected", "active", "pending", "disabled") if s in states), "none")
    return {"state": state, "label": CHANNEL_TEXT[state],
            "disconnected": [c for c, s in rows if s == "disconnected"]}


def attempt_to_show(latest: Mapping[str, Any] | None, channels: Iterable[Mapping[str, Any]],
                    imports: Mapping[str, Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """The connect attempt worth telling the owner about: unfinished or failed, known to be a WhatsApp
    connect (not "Give catalogue access"), and newer than a number that already works."""
    if not latest or latest.get("purpose") != "connect" or latest.get("status") == "ready":
        return None
    for channel in channels:
        if channel_state(channel, imports) == "active" and channel["created_at"] >= latest["created_at"]:
            return None
    return latest

