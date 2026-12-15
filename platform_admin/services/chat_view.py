"""Presentation helpers for the Chats workspace (task T1024).

Pure functions: they turn rows the inbox services already return into what the chat templates
draw (initials, "today / yesterday" labels, delivery ticks, day separators and system chips).
Nothing here reads or writes the database and nothing changes a sending rule.
"""

from __future__ import annotations

from datetime import datetime, timedelta, tzinfo
from typing import Any

from . import identity as identity_service

#: Filter chips above the chat list. ``params`` are the query arguments the existing inbox
#: filters already understand (``view`` / ``status``); "All" shows everything that is not archived.
CHIPS = (
    ("all", "All", {}),
    ("unread", "Unread", {"view": "unread"}),
    ("needs", "Needs you", {"view": "needs_you"}),
    ("ai", "AI handling", {"view": "ai"}),
    ("closed", "Closed", {"status": "closed"}),
)

#: Text for a filter that matches nothing (shown instead of the list).
EMPTY_FILTER_TEXT = {
    "unread": ("No unread messages", "Every customer message has had a reply."),
    "needs": ("Nobody needs you right now", "Chats that ask for a person, or that you are handling, appear here."),
    "ai": ("No chats are being handled by Samma AI", "Chats where the AI is replying appear here."),
    "closed": ("No closed chats", "Chats you close appear here."),
    "archived": ("No archived chats", "Archived chats appear here."),
}

#: Text labels for the three conversation states. Colour is never the only signal.
STATUS_MARKS = {
    "green": ("AI replying", "Samma AI is replying"),
    "orange": ("Needs attention", "Needs you: the customer asked for a person"),
    "red": ("You're handling", "You're handling this"),
}


def active_chip(view: str | None, status: str | None) -> str:
    """Which chip is lit for the current query string ('' when it matches none, e.g. old links)."""
    if status == "archived":
        return "archived"
    if status == "closed" and not view:
        return "closed"
    if not view and not status:
        return "all"
    for key, _label, params in CHIPS:
        if params.get("view") == view and not status and "status" not in params:
            return key
    return ""


def display_name(name: Any, wa_id: Any) -> str:
    """The customer's name, else the masked number (never the full number in a list)."""
    text = str(name or "").strip()
    return text or identity_service.mask_identifier(wa_id) or "Customer"


def initials(label: str) -> str:
    """Up to two capital letters for an avatar; a number-only label gets a generic mark."""
    words = [w for w in str(label or "").replace("*", " ").split() if w]
    letters = [w[0] for w in words if w[0].isalpha()]
    if not letters:
        return "#"
    return "".join(letters[:2]).upper()


def _local(value: Any, zone: tzinfo) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value.astimezone(zone)


def list_time(value: Any, zone: tzinfo, now: datetime) -> str:
    """Today: hh:mm. Yesterday: the word. Otherwise the date (with the year when it differs)."""
    local = _local(value, zone)
    if local is None:
        return ""
    today = now.astimezone(zone).date()
    if local.date() == today:
        return local.strftime("%H:%M")
    if local.date() == today - timedelta(days=1):
        return "Yesterday"
    if local.year == today.year:
        return f"{local.day} {local.strftime('%b')}"
    return f"{local.day} {local.strftime('%b %Y')}"


def day_label(value: Any, zone: tzinfo, now: datetime) -> str:
    local = _local(value, zone)
    if local is None:
        return ""
    today = now.astimezone(zone).date()
    if local.date() == today:
        return "Today"
    if local.date() == today - timedelta(days=1):
        return "Yesterday"
    suffix = "" if local.year == today.year else f" {local.year}"
    return f"{local.strftime('%A')} {local.day} {local.strftime('%B')}{suffix}"


def clock(value: Any, zone: tzinfo) -> str:
    local = _local(value, zone)
    return local.strftime("%H:%M") if local else ""


def sender_tag(message: dict[str, Any]) -> str:
    """Who sent an outgoing bubble: Samma AI, a staff member or an automation."""
    sender = message.get("sender_type")
    if sender == "assistant":
        return "Samma AI"
    if sender == "staff":
        return "Staff"
    if sender == "system":
        return "Automation"
    return ""


def delivery_state(message: dict[str, Any]) -> dict[str, str]:
    """Delivery of an outgoing message, from the existing columns only.

    ``key`` is one of sent / delivered / read / failed / suppressed / unknown; ``label`` is
    the words shown next to the tick; ``reason`` (failed only) is revealed on tap.
    """
    if message.get("direction") != "outbound" and message.get("sender_type") not in (
            "assistant", "staff", "system"):
        return {}
    status = str(message.get("delivery_status") or "")
    error_code = message.get("error_code")
    if status == "failed":
        return {"key": "failed", "label": "Failed to send", "reason": _reason(message)}
    if message.get("provider_message_id"):
        key = status if status in ("delivered", "read") else "sent"
        return {"key": key, "label": key.capitalize(), "reason": ""}
    if error_code == "ai_reply_suppressed":
        return {"key": "suppressed", "label": "Not sent \u2014 AI paused", "reason": ""}
    if error_code == "ambiguous_send":
        return {"key": "unknown", "label": "Outcome unknown \u2014 pending reconciliation", "reason": ""}
    if error_code or message.get("error_message"):
        return {"key": "failed", "label": "Failed to send", "reason": _reason(message)}
    return {"key": "unknown", "label": "Outcome unknown \u2014 pending reconciliation", "reason": ""}


def _reason(message: dict[str, Any]) -> str:
    text = str(message.get("error_message") or message.get("error_code") or "").strip()
    return text[:240] or "The provider did not say why."


def body_text(message: dict[str, Any]) -> str:
    text = message.get("body_text")
    if text:
        return str(text)
    return f"({message.get('message_type') or 'non-text'} message)"


def _event_time(item: dict[str, Any]) -> Any:
    return item.get("at")


def build_timeline(
    messages: list[dict[str, Any]],
    *,
    zone: tzinfo,
    now: datetime,
    events: list[dict[str, Any]] | None = None,
    extra_chips: list[dict[str, Any]] | None = None,
    event_labels: dict[str, str] | None = None,
    reactions: dict[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """Messages, control events and record chips in time order, with day separators.

    ``events`` are ``{"event_type", "created_at"}`` rows; ``extra_chips`` are
    ``{"text", "at"}`` rows (booking created, quotation sent). Chips older than the oldest
    message shown are dropped, so a "Load earlier" page never shows orphan events.
    """
    items: list[dict[str, Any]] = []
    for message in messages:
        at = message.get("received_at") or message.get("created_at")
        outbound = (message.get("direction") == "outbound"
                    or message.get("sender_type") in ("assistant", "staff", "system"))
        items.append({
            "kind": "message", "at": at, "id": str(message.get("id") or ""),
            "outbound": outbound, "sender": sender_tag(message) if outbound else "",
            "sender_type": message.get("sender_type"), "text": body_text(message),
            "time": clock(at, zone), "state": delivery_state(message),
            # The customer's emoji reactions to this message (T1035), shown under it.
            "reactions": (reactions or {}).get(str(message.get("id") or ""), []),
        })
    floor = items[0]["at"] if items else None
    labels = event_labels or {}
    chips: list[dict[str, Any]] = []
    for event in events or []:
        text = labels.get(str(event.get("event_type")))
        if text:
            chips.append({"text": text, "at": event.get("created_at")})
    chips.extend(extra_chips or [])
    for chip in chips:
        at = chip.get("at")
        if not isinstance(at, datetime):
            continue
        if isinstance(floor, datetime) and at < floor:
            continue
        items.append({"kind": "chip", "at": at, "text": chip["text"], "time": clock(at, zone)})
    far_future = datetime.max.replace(tzinfo=now.tzinfo)
    items.sort(key=lambda item: item["at"] if isinstance(item["at"], datetime) else far_future)
    out: list[dict[str, Any]] = []
    last_day = None
    for item in items:
        local = _local(item["at"], zone)
        day = local.date() if local else None
        if day != last_day:
            out.append({"kind": "day", "label": day_label(item["at"], zone, now)})
            last_day = day
        out.append(item)
    return out


def thread_view(thread: dict[str, Any], *, zone: tzinfo, now: datetime, indicator: str) -> dict[str, Any]:
    """Extra fields for one row of the chat list (the original row keys stay available)."""
    name = display_name(thread.get("customer_name"), thread.get("wa_id"))
    mark_label, mark_title = STATUS_MARKS[indicator]
    preview = thread.get("preview_text")
    direction = thread.get("preview_direction")
    return {
        "display_name": name,
        "initials": initials(name),
        "time_label": list_time(
            thread.get("preview_at") or thread.get("last_message_at") or thread.get("created_at"),
            zone, now),
        "preview": str(preview) if preview else "No messages yet",
        "preview_you": direction == "outbound" and bool(preview),
        "unread": int(thread.get("unread_count") or 0),
        "mark_label": mark_label,
        "mark_title": mark_title,
    }
