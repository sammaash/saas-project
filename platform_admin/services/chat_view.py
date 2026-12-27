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
    ("ai", "Samma AI", {"view": "ai"}),
    ("closed", "Closed", {"status": "closed"}),
)

#: Text for a filter that matches nothing (shown instead of the list).
EMPTY_FILTER_TEXT = {
    "unread": ("No unread messages", "Every customer message has had a reply."),
    "needs": ("Nobody needs you right now", "Chats that ask for a person, or that you are handling, appear here."),
    "ai": ("No chats are being handled by Samma AI", "Chats where Samma AI is replying appear here."),
    "closed": ("No closed chats", "Chats you close appear here."),
    "archived": ("No archived chats", "Archived chats appear here."),
}

#: Text labels for the three conversation states. Colour is never the only signal.
STATUS_MARKS = {
    "green": ("Samma AI replying", "Samma AI is replying"),
    "orange": ("Needs you", "Needs you"),
    "red": ("You're handling", "You're handling this"),
}


#: ``needs_attention_set`` wording by source (``conversation_control_events.metadata.source``).
ATTENTION_SET_BY_SOURCE = {
    "order": "New order, needs your attention",
    "plan_limit": "Samma AI paused: plan limit reached",
}
#: Sources that are not a customer asking for a person, so they never get the "asked for a person" chip.
_NOT_A_PERSON_SOURCES = frozenset(ATTENTION_SET_BY_SOURCE)


def chip_label(event_type: Any, source: Any, labels: dict[str, str] | None = None) -> str | None:
    """The chip text of a control event. A flag raised by a customer's request for a person says so;
    one raised by an order or the plan limit says that; one with no known source stays neutral."""
    labels = labels or {}
    if event_type == "needs_attention_set" and source:
        if source in ATTENTION_SET_BY_SOURCE:
            return ATTENTION_SET_BY_SOURCE[source]
        if source not in _NOT_A_PERSON_SOURCES:
            return "Customer asked for a person"
    return labels.get(str(event_type))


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
        return {"key": "suppressed", "label": "Not sent: Samma AI paused", "reason": ""}
    if error_code == "ambiguous_send":
        return {"key": "unknown", "label": "Not confirmed by WhatsApp", "reason": ""}
    if error_code or message.get("error_message"):
        return {"key": "failed", "label": "Failed to send", "reason": _reason(message)}
    return {"key": "unknown", "label": "Not confirmed by WhatsApp", "reason": ""}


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
            "reactions": list(message.get("reactions") or []),
        })
    floor = items[0]["at"] if items else None
    labels = event_labels or {}
    chips: list[dict[str, Any]] = []
    for event in events or []:
        text = (chip_label(event.get("event_type"), event.get("source"), labels)
                if event_labels is not None else labels.get(str(event.get("event_type"))))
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


def attention_mark(items: list[dict[str, Any]]) -> tuple[str, str, str]:
    """``(label, tooltip, "+N")`` of a chat with open attention items (T1104): the most important
    reason is the label, ``+N`` counts the others."""
    top = items[0]
    more = f"+{len(items) - 1}" if len(items) > 1 else ""
    tip = "; ".join(item["text"] for item in items[:4])
    return top["label"], tip + (f"; and {len(items) - 4} more" if len(items) > 4 else ""), more


def thread_view(thread: dict[str, Any], *, zone: tzinfo, now: datetime, indicator: str,
                attention: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Extra fields for one row of the chat list (the original row keys stay available).

    ``attention`` (T1104): the chat's open items. With any, the status label is the most important
    reason (never "asked for a person" unless that is the reason) and ``mark_more`` holds ``+N``."""
    name = display_name(thread.get("customer_name"), thread.get("wa_id"))
    mark_label, mark_title = STATUS_MARKS[indicator]
    mark_more = ""
    if attention:
        mark_label, mark_title, mark_more = attention_mark(attention)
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
        "mark_more": mark_more,
        "attention": attention or [],
    }
