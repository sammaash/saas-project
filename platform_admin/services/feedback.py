"""Customer feedback from WhatsApp reactions (T1035).

WhatsApp gives a business no button to put under a message, but a customer can react to any
message with an emoji and Meta sends a webhook message of type ``reaction``. This module keeps
the customer's CURRENT reaction per message (``public.message_reactions``, migration 0067), says
which kind of message got it, and summarises it for the owner.

What it never does: start an AI turn, take over a booking step, count as a reply or an AI reply
for usage, touch the conversation (no reopen, no ``last_message_at``), touch consent (a reaction
is never STOP, opt-in or opt-out), send anything, or create a customer. Reading is tenant scoped
(RLS context plus an explicit ``tenant_id`` predicate on every statement). Logs carry counts only.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import identity as identity_service
from . import whatsapp as whatsapp_service

logger = logging.getLogger("platform_admin.feedback")

THUMBS_UP = "\U0001F44D"
THUMBS_DOWN = "\U0001F44E"

#: Message kinds, in the order the page lists them. The key is stored nowhere: it is derived from
#: markers already on the message row (see ``classify``).
KIND_LABELS: dict[str, str] = {
    "booking_confirmation": "Booking confirmation",
    "booking_change": "Booking change",
    "booking_cancellation": "Booking cancellation",
    "order_quotation": "Order or quotation confirmation",
    "template": "Template message",
    "broadcast": "Broadcast",
    "automation": "Automated message",
    "ai_reply": "AI reply",
    "staff_reply": "Staff reply",
    "other": "Other",
}

#: ``payload.message_key`` stamped on booking-flow messages (T1035) -> kind.
_BOOKING_KEYS = {
    "booking_confirmation": "booking_confirmation",
    "booking_reschedule": "booking_change",
    "booking_cancellation": "booking_cancellation",
}
#: ``payload.reminder_kind`` of an automated booking message (booking_reminders) -> kind.
_REMINDER_KINDS = {
    "confirmation": "booking_confirmation",
    "reschedule": "booking_change",
    "cancellation": "booking_cancellation",
}
#: ``payload.kind`` values written by automated sends that already existed.
_AUTOMATION_PAYLOAD_KINDS = frozenset({"booking_reminder", "quotation_followup", "restock_notice",
                                       "restock_offer"})
#: ``payload.kind`` of a quotation / order summary sent to the customer.
_QUOTATION_PAYLOAD_KINDS = frozenset({"quotation_quotation", "quotation_summary"})

#: Config key under ``tenant_settings.configuration`` for the optional line, and the line itself.
CONFIG_KEY = "feedback_prompt"
PROMPT_LINE = "React \U0001F44D if this helped"
SETTING_LABEL = "Add 'React \U0001F44D if this helped' to order and booking confirmations"

WINDOWS = (30, 90)
DEFAULT_DAYS = 30
MAX_DOWN_LIST = 100


# --------------------------------------------------------------------------- classification
def classify(sender_type: Any, message_type: Any, markers: Mapping[str, Any]) -> str:
    """The kind of an outbound assistant/staff message, from markers that already exist on it.

    ``markers`` carries what is read from ``messages.payload``: ``message_key``, ``kind``,
    ``reminder_kind`` (text), ``has_broadcast``, ``has_template``, ``has_quotation`` (bool) and
    ``text_only`` (True when the payload holds nothing but ``text``, which is how an AI model reply
    is recorded). Anything that cannot be told apart reliably is ``other``; this never guesses
    (a menu reply, an acknowledgement or a message from before the markers existed is ``other``).
    """
    key = markers.get("message_key")
    if key in _BOOKING_KEYS:
        return _BOOKING_KEYS[key]
    kind = markers.get("kind")
    if kind == "booking_reminder":
        return _REMINDER_KINDS.get(str(markers.get("reminder_kind") or ""), "automation")
    if kind in _AUTOMATION_PAYLOAD_KINDS:
        return "automation"
    if kind in _QUOTATION_PAYLOAD_KINDS or markers.get("has_quotation"):
        return "order_quotation"
    if markers.get("has_broadcast"):
        return "broadcast"
    if markers.get("has_template"):
        return "template"
    if kind:
        return "other"  # an acknowledgement or notice we do not label
    if sender_type == "staff":
        return "staff_reply"
    if sender_type == "assistant" and markers.get("text_only"):
        return "ai_reply"
    return "other"


#: The SQL that reads those markers from ``public.messages`` (alias ``m``). ``jsonb_typeof`` guards
#: a payload that is null or not an object.
MARKER_SQL = """
  case when jsonb_typeof(m.payload) = 'object' then m.payload->>'message_key' end as message_key,
  case when jsonb_typeof(m.payload) = 'object' then m.payload->>'kind' end as kind,
  case when jsonb_typeof(m.payload) = 'object' then m.payload->>'reminder_kind' end as reminder_kind,
  coalesce(jsonb_typeof(m.payload) = 'object' and m.payload ? 'broadcast_id', false) as has_broadcast,
  coalesce(jsonb_typeof(m.payload) = 'object' and m.payload ? 'template', false) as has_template,
  coalesce(jsonb_typeof(m.payload) = 'object' and m.payload ? 'quotation_id', false) as has_quotation,
  coalesce(jsonb_typeof(m.payload) = 'object' and (m.payload - 'text') = '{}'::jsonb
           and m.payload ? 'text', false) as text_only
"""
_MARKER_FIELDS = ("message_key", "kind", "reminder_kind", "has_broadcast", "has_template",
                  "has_quotation", "text_only")


def emoji_class(emoji: str) -> str:
    """``up`` (any thumbs-up, with or without a skin tone), ``down`` or ``other``."""
    if emoji.startswith(THUMBS_UP):
        return "up"
    if emoji.startswith(THUMBS_DOWN):
        return "down"
    return "other"


# --------------------------------------------------------------------------- the optional line
def prompt_enabled(configuration: Any) -> bool:
    """True only when the owner switched the line on (``configuration.feedback_prompt.enabled``
    is exactly ``true``). Absent, malformed or off: False, and nothing is appended anywhere."""
    section = configuration.get(CONFIG_KEY) if isinstance(configuration, dict) else None
    return isinstance(section, dict) and section.get("enabled") is True


def with_prompt_line(text: str, configuration: Any) -> str:
    """``text`` unchanged unless the setting is on, then one plain line appended. Callers pass only
    order and booking confirmations that are plain text; a message with buttons never comes here."""
    if not prompt_enabled(configuration) or not text or PROMPT_LINE in text:
        return text
    return f"{text}\n\n{PROMPT_LINE}"


def set_prompt_enabled(settings: Settings, tenant_id: str, enabled: bool) -> None:
    """Switch the line on or off. Merges ONE key into ``configuration``; the rest is untouched."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "update public.tenant_settings set configuration = jsonb_set("
            "coalesce(configuration, '{}'::jsonb), %s::text[], %s::jsonb, true), updated_at = now() "
            "where tenant_id = app.current_tenant_id() and tenant_id = %s",
            ([CONFIG_KEY], '{"enabled": %s}' % ("true" if enabled else "false"), tenant_id),
        )
        if cursor.rowcount != 1:
            raise ValueError("tenant settings row not found")


# --------------------------------------------------------------------------- availability
def available(cursor: Any) -> bool:
    """True once migration 0067 is applied (until then reactions are ignored)."""
    cursor.execute("select to_regclass('public.message_reactions') is not null")
    return bool(cursor.fetchone()[0])


# --------------------------------------------------------------------------- capture
def _customer_id(cursor: Any, event: Mapping[str, Any]) -> str | None:
    """The existing customer who reacted (read only: a reaction never creates or merges one)."""
    keys = [event["customer_key"]]
    link = event.get("link")
    if isinstance(link, dict):
        keys.extend(str(v) for v in (link.get("phone"), link.get("bsuid")) if v)
    aliases = identity_service.available(cursor)
    for key in dict.fromkeys(keys):
        if aliases:
            found = identity_service.customer_for(cursor, key)
            if found:
                return str(found[0])
        else:
            cursor.execute(
                "select id from public.customers where tenant_id = app.current_tenant_id() "
                "and wa_id = %s", (key,))
            row = cursor.fetchone()
            if row:
                return str(row[0])
    return None


def _apply_one(cursor: Any, channel_id: str, event: Mapping[str, Any]) -> str:
    """Store, replace or clear one reaction. Returns ``stored``, ``cleared`` or ``ignored``."""
    customer_id = _customer_id(cursor, event)
    if customer_id is None:
        return "ignored"
    cursor.execute(
        "select m.id, m.conversation_id from public.messages m "
        "join public.conversations c on c.id = m.conversation_id and c.tenant_id = m.tenant_id "
        "where m.tenant_id = app.current_tenant_id() and m.channel_id = %s "
        "and m.provider_message_id = %s and m.direction = 'outbound' "
        "and m.sender_type in ('assistant', 'staff') and c.customer_id = %s",
        (channel_id, event["reacted_message_id"], customer_id))
    row = cursor.fetchone()
    if row is None:
        return "ignored"
    message_id, conversation_id = str(row[0]), str(row[1])
    if not event["emoji"]:
        cursor.execute(
            "delete from public.message_reactions where tenant_id = app.current_tenant_id() "
            "and message_id = %s and customer_id = %s", (message_id, customer_id))
        return "cleared"
    cursor.execute(
        "insert into public.message_reactions "
        "(tenant_id, message_id, conversation_id, customer_id, emoji) "
        "values (app.current_tenant_id(), %s, %s, %s, %s) "
        "on conflict (message_id, customer_id) do update "
        "set emoji = excluded.emoji, reacted_at = now(), updated_at = now() "
        "where public.message_reactions.emoji is distinct from excluded.emoji",
        (message_id, conversation_id, customer_id, event["emoji"]))
    return "stored"


def capture(settings: Settings, events: list[dict[str, str]]) -> dict[str, int]:
    """Apply the reactions of one webhook. Best effort and silent to the customer: a failure is
    counted and logged (type only), never raised, so it can never change how the rest of the
    delivery is handled. Returns counts only."""
    counts = {"stored": 0, "cleared": 0, "ignored": 0, "failed": 0}
    for event in events:
        try:
            channel = whatsapp_service.resolve_channel(settings, event["phone_number_id"])
            if channel is None:
                counts["ignored"] += 1
                continue
            with tenant_transaction(str(channel["tenant_id"]), settings.app_database_url) as cursor:
                if not available(cursor):
                    counts["ignored"] += 1
                    continue
                counts[_apply_one(cursor, str(channel["channel_id"]), event)] += 1
        except Exception as error:  # noqa: BLE001 - feedback must never break the webhook
            counts["failed"] += 1
            logger.warning("Reaction not recorded error=%s", type(error).__name__)
    logger.info("Reactions handled stored=%s cleared=%s ignored=%s failed=%s",
                counts["stored"], counts["cleared"], counts["ignored"], counts["failed"])
    return counts


# --------------------------------------------------------------------------- reading
def reactions_by_message(cursor: Any, message_ids: list[str]) -> dict[str, list[str]]:
    """``{message id: [emoji, ...]}`` for the given messages of the current tenant, oldest
    reaction first. ``{}`` while the table is absent. Used by the inbox thread."""
    if not message_ids or not available(cursor):
        return {}
    cursor.execute(
        "select message_id, emoji from public.message_reactions "
        "where tenant_id = app.current_tenant_id() and message_id = any(%s::uuid[]) "
        "order by reacted_at, id", (message_ids,))
    out: dict[str, list[str]] = {}
    for message_id, emoji in cursor.fetchall():
        out.setdefault(str(message_id), []).append(str(emoji))
    return out


def for_messages(settings: Settings, tenant_id: str, message_ids: list[str]) -> dict[str, list[str]]:
    """``reactions_by_message`` in its own tenant transaction (a savepoint inside the inbox page's
    shared one). ``{}`` while the table is absent."""
    if not message_ids:
        return {}
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        return reactions_by_message(cursor, message_ids)


def resolve_days(raw: Any) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_DAYS
    return value if value in WINDOWS else DEFAULT_DAYS


def summary(settings: Settings, tenant_id: str, days: int, *, now: datetime | None = None
            ) -> dict[str, Any]:
    """The feedback page numbers for the last ``days`` days: 👍 / 👎 / other-emoji counts per message
    kind, and the 👎 reactions (newest first) with the conversation to open. Read only.

    ``enabled`` is False while migration 0067 is not applied (the page then says so).
    """
    days = resolve_days(days)
    since = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    rows = {key: {"key": key, "label": label, "up": 0, "down": 0, "other": 0}
            for key, label in KIND_LABELS.items()}
    downs: list[dict[str, Any]] = []
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        if not available(cursor):
            return {"enabled": False, "days": days, "kinds": [], "totals": {}, "downs": [],
                    "downs_truncated": False}
        cursor.execute(
            f"select {MARKER_SQL}, "
            "case when left(r.emoji, 1) = %s then 'up' when left(r.emoji, 1) = %s then 'down' "
            "else 'other' end as cls, m.sender_type, m.message_type, count(*) "
            "from public.message_reactions r "
            "join public.messages m on m.id = r.message_id and m.tenant_id = r.tenant_id "
            "where r.tenant_id = app.current_tenant_id() and r.tenant_id = %s "
            "and r.reacted_at >= %s "
            "group by 1, 2, 3, 4, 5, 6, 7, 8, 9, 10",
            (THUMBS_UP, THUMBS_DOWN, tenant_id, since))
        for record in cursor.fetchall():
            markers = dict(zip(_MARKER_FIELDS, record[:7], strict=True))
            cls, sender_type, message_type, count = record[7], record[8], record[9], record[10]
            rows[classify(sender_type, message_type, markers)][cls] += int(count)
        cursor.execute(
            f"select r.conversation_id, r.reacted_at, r.emoji, m.sender_type, m.message_type, "
            f"left(coalesce(m.body_text, ''), 160), {MARKER_SQL} "
            "from public.message_reactions r "
            "join public.messages m on m.id = r.message_id and m.tenant_id = r.tenant_id "
            "where r.tenant_id = app.current_tenant_id() and r.tenant_id = %s "
            "and r.reacted_at >= %s and left(r.emoji, 1) = %s "
            "order by r.reacted_at desc, r.id limit %s",
            (tenant_id, since, THUMBS_DOWN, MAX_DOWN_LIST + 1))
        fetched = cursor.fetchall()
    for record in fetched[:MAX_DOWN_LIST]:
        markers = dict(zip(_MARKER_FIELDS, record[6:13], strict=True))
        kind = classify(record[3], record[4], markers)
        downs.append({"conversation_id": str(record[0]), "at": record[1], "emoji": record[2],
                      "kind": kind, "kind_label": KIND_LABELS[kind], "excerpt": record[5]})
    kinds = [row for row in rows.values() if row["up"] or row["down"] or row["other"]]
    totals = {cls: sum(row[cls] for row in kinds) for cls in ("up", "down", "other")}
    return {"enabled": True, "days": days, "kinds": kinds, "totals": totals, "downs": downs,
            "downs_truncated": len(fetched) > MAX_DOWN_LIST}
