"""WhatsApp coexistence (WhatsApp Business app number connected to Samma), webhook side (T1041).

Four webhook fields arrive for a number that stays on the owner's phone (the owner subscribes the app
to ``messages`` as usual, plus these; ``messages`` is handled by the normal webhook path):

* ``smb_message_echoes`` (``value.message_echoes``): a message the owner typed in the Business app.
  Stored as an outbound ``staff`` message and treated as a staff takeover (the AI is paused exactly
  as a staff reply in the Samma inbox pauses it). Never answered, never run through the bot, never
  an automation trigger.
* ``history`` (``value.history``): chunks of past 1:1 chats the owner chose to share. Stored as
  earlier history with Meta's original timestamps and ``messages.imported_from = 'history'``.
  Imported rows never reach the reply path at all (this module is the only writer), and every
  reader that could turn an old message into an action excludes them (see ``NOT_IMPORTED_SQL``).
* ``smb_app_state_sync`` (``value.state_sync``): the phone's contacts. Acknowledged and ignored;
  only a count is logged.
* ``account_update`` (T1043): ``PARTNER_REMOVED`` / ``ACCOUNT_OFFBOARDED`` mark the channel
  disconnected (nothing is sent on it, the reason is recorded and shown); ``ACCOUNT_RECONNECTED``,
  ``PARTNER_ADDED`` and ``PARTNER_APP_INSTALLED`` (T1079: what Meta sends when the owner reconnects through
  Embedded Signup) clear that. Any other event is acknowledged and only its name is logged.

History and contact sync only start after two once-only calls, ``POST /<phone_number_id>/smb_app_data``
with ``sync_type`` ``smb_app_state_sync`` and then ``history`` (see :func:`request_syncs`).

Everything is gated by ``WHATSAPP_COEXISTENCE_ENABLED`` (default off). With the flag off the
webhook behaves exactly as before. The channel is resolved through
``app.resolve_whatsapp_coexistence_channel`` (migration 0070), which returns only a channel that a
coexistence signup connected, so a payload for any other phone_number_id lands nowhere.

No message text, name or phone number is ever logged.

Processing model: echoes and app-state syncs are cheap and handled in the request. History chunks
are NOT imported in the request: the webhook validates the delivery, stores each chunk in the durable
staging table ``public.whatsapp_history_chunks`` (idempotent on the chunk key, so a redelivery adds
nothing), marks the import 'receiving' and answers 200 at once. A background loop in the web process
(``history_import_pump``, the same pattern as ``broadcast_pump`` / ``automation_pump``; no new
dependency) claims staged chunks under ``for update skip locked`` and imports them one thread per
short transaction, idempotently (``on conflict do nothing``), then empties the staged text. A crash
leaves the claim to expire and the chunk is retried; a chunk that keeps failing marks the import
'failed'. The import status becomes 'complete' only when the final chunk has been imported.
"""

from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any

from saas.db import connect
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import conversation_control, customers as customer_service, identity as identity_service
from . import meta_graph
from . import whatsapp as whatsapp_service

logger = logging.getLogger("platform_admin")

ENV_FLAG = "WHATSAPP_COEXISTENCE_ENABLED"
ECHO_FIELD = "smb_message_echoes"
HISTORY_FIELD = "history"
STATE_SYNC_FIELD = "smb_app_state_sync"
ACCOUNT_FIELD = "account_update"
FIELDS = (ECHO_FIELD, HISTORY_FIELD, STATE_SYNC_FIELD, ACCOUNT_FIELD)

#: account_update events that end the link / restore it. Everything else is acknowledged only.
DISCONNECT_EVENTS = ("PARTNER_REMOVED", "ACCOUNT_OFFBOARDED")
RECONNECT_EVENT = "ACCOUNT_RECONNECTED"
#: Meta sends PARTNER_ADDED / PARTNER_APP_INSTALLED (not ACCOUNT_RECONNECTED) when the owner
#: reconnects through Embedded Signup after a disconnect: our app is installed on the account again.
RECONNECT_EVENTS = (RECONNECT_EVENT, "PARTNER_ADDED", "PARTNER_APP_INSTALLED")
#: Meta's documented ``disconnection_info.reason`` values (anything else is stored as OTHER).
DISCONNECT_REASONS = {
    "ACCOUNT_DISCONNECTED": "You disconnected the number in the WhatsApp Business app.",
    "BUSINESS_DOWNGRADE": "The WhatsApp Business account was downgraded.",
    "CHANGE_NUMBER": "The phone number was changed in the WhatsApp Business app.",
    "COMPANION_INACTIVITY": "Samma was inactive on the link for about 30 days.",
    "PRIMARY_INACTIVITY": "The WhatsApp Business app on your phone was not opened for about "
                          "14 days.",
    "USER_RE_REGISTERED": "The number was registered again on another phone or app.",
    "OTHER": "Meta did not say why.",
}
INITIATED_BY = ("USER", "SYSTEM")
#: The two once-only sync calls, in the order Meta requires: contacts first, then history.
SYNC_CALLS = (("contacts", "smb_app_state_sync"), ("history", "history"))
#: Meta: both calls must be made within 24 hours of onboarding.
SYNC_WINDOW_HOURS = 24
#: A sync left 'requesting' this long without an outcome is shown as "unknown".
SYNC_STALE_MINUTES = 10

#: Meta's "the business declined to share its history" error code on the history webhook.
DECLINED_ERROR_CODE = 2593109
#: Seconds one worker pass may keep claiming chunks before it lets the loop sleep.
BUDGET_SECONDS = 20.0
#: A claim older than this (a worker that died) is taken over.
CLAIM_EXPIRES_MINUTES = 10
#: A chunk that failed this many times marks the import 'failed' and stops being retried.
MAX_ATTEMPTS = 5
#: Rows per statement batch.
BATCH = 500
#: Longest stored text (the same bound the live inbound path uses).
TEXT_LIMIT = 4000
#: Reminder for the owner: the Business app must be opened at least this often or the link stops.
OPEN_APP_EVERY_DAYS = 14

#: Shown instead of media (media is never downloaded).
PLACEHOLDERS = {
    "image": "[photo sent from the WhatsApp Business app]",
    "video": "[video sent from the WhatsApp Business app]",
    "audio": "[voice message sent from the WhatsApp Business app]",
    "voice": "[voice message sent from the WhatsApp Business app]",
    "document": "[document sent from the WhatsApp Business app]",
    "sticker": "[sticker sent from the WhatsApp Business app]",
    "location": "[location sent from the WhatsApp Business app]",
    "contacts": "[contact card sent from the WhatsApp Business app]",
}
HISTORY_PLACEHOLDERS = {
    "image": "[photo]", "video": "[video]", "audio": "[voice message]", "voice": "[voice message]",
    "document": "[document]", "sticker": "[sticker]", "location": "[location]",
    "contacts": "[contact card]",
}
_STORED_TYPE = {"image": "image", "video": "video", "audio": "audio", "voice": "audio",
                "document": "document", "location": "location", "contacts": "contacts"}

#: SQL fragment (alias ``m`` = public.messages) true for every message that is NOT imported history.
#: It reads the payload marker rather than the 0070 column so a database without 0070 still works.
NOT_IMPORTED_SQL = "(m.payload ->> 'imported_from') is distinct from 'history'"


def enabled(environ: dict[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return str(env.get(ENV_FLAG, "")).strip().lower() in ("1", "true", "yes", "on")


# --------------------------------------------------------------------------- parsing
def has_coexistence_fields(payload: Any) -> bool:
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        return False
    return any(isinstance(change, dict) and change.get("field") in FIELDS
               for entry in payload.get("entry") or [] if isinstance(entry, dict)
               for change in entry.get("changes") or [])


_EPOCH_MIN = int(datetime(2000, 1, 1, tzinfo=timezone.utc).timestamp())
_EPOCH_MAX = int(datetime(2100, 1, 1, tzinfo=timezone.utc).timestamp())


def _when(value: Any) -> datetime | None:
    try:
        seconds = int(str(value))
    except (TypeError, ValueError):
        return None
    if not _EPOCH_MIN <= seconds <= _EPOCH_MAX:  # year 2000 .. 2100
        return None
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


def _key(value: Any) -> str | None:
    """A customer key from a phone number (digits, no +) or a BSUID."""
    phone = whatsapp_service.normalize_phone(value) if isinstance(value, str) else None
    if phone:
        return phone
    return value if whatsapp_service.is_bsuid(value) else None


def _body(message: dict[str, Any], placeholders: dict[str, str]) -> tuple[str, str, str | None]:
    """``(stored message_type, kind, body_text)``; text as sent, media as a placeholder."""
    kind = str(message.get("type") or "text")
    if kind == "text":
        text = message.get("text")
        body = text.get("body") if isinstance(text, dict) else None
        if isinstance(body, str) and body.strip():
            return "text", kind, body[:TEXT_LIMIT]
        return "other", kind, None
    placeholder = placeholders.get(kind)
    return (_STORED_TYPE.get(kind, "other"), kind,
            placeholder or "[message of a type Samma does not show]")


def _changes(payload: Any, field: str):
    for entry in payload.get("entry") or [] if isinstance(payload, dict) else []:
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes") or []:
            if not isinstance(change, dict) or change.get("field") != field:
                continue
            value = change.get("value")
            metadata = value.get("metadata") if isinstance(value, dict) else None
            phone_number_id = metadata.get("phone_number_id") if isinstance(metadata, dict) else None
            if isinstance(phone_number_id, str) and whatsapp_service.PHONE_ID_RE.fullmatch(
                    phone_number_id):
                yield phone_number_id, value


def parse_echoes(payload: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for phone_number_id, value in _changes(payload, ECHO_FIELD):
        echoes = value.get("message_echoes")
        for message in echoes if isinstance(echoes, list) else []:
            if not isinstance(message, dict):
                continue
            message_id = message.get("id")
            customer = _key(message.get("to")) or _key(message.get("to_user_id")) \
                or _key(message.get("recipient"))
            if not (isinstance(message_id, str) and whatsapp_service.MESSAGE_ID_RE.fullmatch(
                    message_id) and customer):
                continue
            message_type, _kind, body = _body(message, PLACEHOLDERS)
            out.append({"phone_number_id": phone_number_id, "message_id": message_id,
                        "customer_key": customer, "message_type": message_type,
                        "body_text": body, "at": _when(message.get("timestamp"))})
    return out


def _bsuid(value: Any) -> str | None:
    return value if whatsapp_service.is_bsuid(value) else None


def _thread(thread: Any) -> dict[str, Any] | None:
    """One history thread as ``{customer_key, bsuid, messages}``, or None when it cannot be attributed.

    Meta may omit the customer's phone number (``thread.id``); the customer is then known only by
    business-scoped user id (``context.user_id``, or ``from_user_id`` / ``to_user_id`` on the
    messages). The key is the phone number when there is one, else the BSUID (the same rule the live
    webhook uses, so the 0064 alias logic finds the same customer). ``bsuid`` is set only when the
    thread carries BOTH identifiers from Meta, so the importer can link them. A thread whose messages
    name more than one BSUID and no phone number is ambiguous and is skipped, never guessed."""
    if not isinstance(thread, dict):
        return None
    context = thread.get("context") if isinstance(thread.get("context"), dict) else {}
    raw = [m for m in thread.get("messages") if isinstance(m, dict)] if isinstance(
        thread.get("messages"), list) else []
    phones = {k for k in (whatsapp_service.normalize_phone(thread.get("id")),
                          whatsapp_service.normalize_phone(context.get("wa_id"))) if k}
    bsuids = {k for k in (_bsuid(thread.get("id")), _bsuid(context.get("user_id")),
                          *(_bsuid(m.get("from_user_id")) for m in raw),
                          *(_bsuid(m.get("to_user_id")) for m in raw)) if k}
    if len(phones) > 1 or len(bsuids) > 1:
        return None  # two different customers in one thread: not attributable
    phone, bsuid = next(iter(phones), None), next(iter(bsuids), None)
    customer = phone or bsuid
    if customer is None:
        return None
    messages = []
    for message in raw:
        message_id, at = message.get("id"), _when(message.get("timestamp"))
        if not (isinstance(message_id, str)
                and whatsapp_service.MESSAGE_ID_RE.fullmatch(message_id) and at):
            continue
        message_type, _kind, body = _body(message, HISTORY_PLACEHOLDERS)
        # Meta puts from_user_id on customer messages only; a business message's ``from`` is the
        # business number.
        from_customer = (_bsuid(message.get("from_user_id")) is not None
                         or (phone is not None
                             and whatsapp_service.normalize_phone(message.get("from")) == phone))
        messages.append({"id": message_id, "at": at, "message_type": message_type,
                         "body_text": body, "from_customer": from_customer})
    if not messages:
        return None
    return {"customer_key": customer, "bsuid": bsuid if phone else None, "messages": messages}


def parse_history(payload: Any) -> list[dict[str, Any]]:
    """One item per ``history`` entry: chunk metadata, outcome and the threads' messages."""
    out: list[dict[str, Any]] = []
    for phone_number_id, value in _changes(payload, HISTORY_FIELD):
        entries = value.get("history")
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            errors = entry.get("errors") if isinstance(entry.get("errors"), list) else []
            codes = {e.get("code") for e in errors if isinstance(e, dict)}
            outcome = "chunk"
            if DECLINED_ERROR_CODE in codes or str(DECLINED_ERROR_CODE) in {str(c) for c in codes}:
                outcome = "declined"
            elif codes:
                outcome = "failed"
            meta = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
            threads: list[dict[str, Any]] = []
            for thread in entry.get("threads") if isinstance(entry.get("threads"), list) else []:
                parsed = _thread(thread)
                if parsed is not None:
                    threads.append(parsed)
            progress = meta.get("progress")
            out.append({"phone_number_id": phone_number_id, "outcome": outcome,
                        "chunk": f"{meta.get('phase', 0)}:{meta.get('chunk_order', 0)}",
                        "progress": progress if isinstance(progress, int) else None,
                        "threads": threads})
    return out


def count_state_sync(payload: Any) -> int:
    total = 0
    for _phone, value in _changes(payload, STATE_SYNC_FIELD):
        items = value.get("state_sync")
        total += len(items) if isinstance(items, list) else 0
    return total


_EVENT_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,59}$")
_WABA_RE = re.compile(r"^[0-9]{1,32}$")


def parse_account_updates(payload: Any) -> list[dict[str, Any]]:
    """One item per ``account_update`` change: the account, the event name and (for a disconnect)
    Meta's reason. Only whitelisted values are kept, so nothing free-form is stored or logged."""
    out: list[dict[str, Any]] = []
    for entry in payload.get("entry") or [] if isinstance(payload, dict) else []:
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes") or []:
            if not isinstance(change, dict) or change.get("field") != ACCOUNT_FIELD:
                continue
            value = change.get("value") if isinstance(change.get("value"), dict) else {}
            info = value.get("waba_info") if isinstance(value.get("waba_info"), dict) else {}
            waba = next((str(w) for w in (info.get("waba_id"), entry.get("id"))
                         if w is not None and _WABA_RE.fullmatch(str(w))), None)
            event = value.get("event")
            event = event if isinstance(event, str) and _EVENT_RE.fullmatch(event) else "UNKNOWN"
            disconnection = value.get("disconnection_info") if isinstance(
                value.get("disconnection_info"), dict) else {}
            reason = disconnection.get("reason")
            if event in DISCONNECT_EVENTS:
                # a missing reason stays missing; an unrecognised one is never stored as given
                reason = reason if reason in DISCONNECT_REASONS else ("OTHER" if reason else None)
            else:
                reason = None
            initiated = disconnection.get("initiated_by")
            out.append({"waba_id": waba, "event": event, "reason": reason,
                        "initiated_by": initiated if initiated in INITIATED_BY else None,
                        "at": _when(entry.get("time"))})
    return out


# --------------------------------------------------------------------------- channel
def resolve_channel(settings: Settings, phone_number_id: str) -> dict[str, Any] | None:
    """The coexistence channel for this phone number id, or None (unknown, or migration absent)."""
    try:
        with connect(settings.app_database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute("select tenant_id, channel_id from "
                               "app.resolve_whatsapp_coexistence_channel(%s)", (phone_number_id,))
                row = cursor.fetchone()
    except Exception as error:  # noqa: BLE001
        if getattr(error, "sqlstate", None) in ("42883", "42P01", "42703"):
            return None
        raise
    return {"tenant_id": str(row[0]), "channel_id": str(row[1])} if row else None


def resolve_channels_by_waba(settings: Settings, waba_id: str) -> list[dict[str, str]]:
    """The coexistence channels of this WhatsApp Business Account (empty: unknown, not a
    coexistence account, or migration absent)."""
    try:
        with connect(settings.app_database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute("select tenant_id, channel_id, phone_number_id from "
                               "app.resolve_whatsapp_coexistence_channels_by_waba(%s)", (waba_id,))
                rows = cursor.fetchall()
    except Exception as error:  # noqa: BLE001
        if getattr(error, "sqlstate", None) in ("42883", "42P01", "42703"):
            return []
        raise
    return [{"tenant_id": str(r[0]), "channel_id": str(r[1]), "phone_number_id": r[2]}
            for r in rows]


# --------------------------------------------------------------------------- handling
class CoexistenceError(Exception):
    """At least one change of a delivery could not be stored (the webhook answers 503 so Meta
    redelivers; every step is idempotent). The other changes were still processed."""


def handle(settings: Settings, payload: Any) -> dict[str, int]:
    """Apply every coexistence change of one delivery, each one independently. Returns counts only
    (safe to log). A change that fails does not stop the others; afterwards ``CoexistenceError``
    is raised so the webhook is answered with a retry."""
    result = {"echoes": 0, "history_chunks": 0, "contacts": 0, "account_updates": 0, "ignored": 0}
    channels: dict[str, dict[str, Any] | None] = {}
    failures = 0

    def channel_of(phone_number_id: str) -> dict[str, Any] | None:
        if phone_number_id not in channels:
            channels[phone_number_id] = resolve_channel(settings, phone_number_id)
        return channels[phone_number_id]

    result["contacts"] = count_state_sync(payload)
    for echo in parse_echoes(payload):
        try:
            channel = channel_of(echo["phone_number_id"])
            if channel is None:
                result["ignored"] += 1
            elif record_echo(settings, channel["tenant_id"], channel["channel_id"], echo) == "stored":
                result["echoes"] += 1
        except Exception as error:  # noqa: BLE001
            failures += 1
            logger.error("Coexistence echo failed type=%s", type(error).__name__)
    for item in parse_history(payload):
        try:
            channel = channel_of(item["phone_number_id"])
            if channel is None:
                result["ignored"] += 1
            elif stage_chunk(settings, channel["tenant_id"], channel["channel_id"], item) == "staged":
                result["history_chunks"] += 1
        except Exception as error:  # noqa: BLE001
            failures += 1
            logger.error("Coexistence history failed type=%s", type(error).__name__)
    for update in parse_account_updates(payload):
        try:
            if handle_account_update(settings, update):
                result["account_updates"] += 1
            else:
                result["ignored"] += 1
        except Exception as error:  # noqa: BLE001
            failures += 1
            logger.error("Coexistence account_update failed type=%s", type(error).__name__)
    logger.info("coexistence webhook echoes=%s history_chunks=%s contacts=%s account_updates=%s "
                "ignored=%s", result["echoes"], result["history_chunks"], result["contacts"],
                result["account_updates"], result["ignored"])
    if failures:
        raise CoexistenceError(f"{failures} change(s) not stored")
    return result


# --------------------------------------------------------------------------- account_update
def handle_account_update(settings: Settings, update: dict[str, Any]) -> bool:
    """Apply one account_update. True when it changed a coexistence channel's state; False when it
    was acknowledged on purpose (an event we do not act on, an account that is not a coexistence
    account of any tenant). Only the event name is logged."""
    event = update["event"]
    if event not in DISCONNECT_EVENTS and event not in RECONNECT_EVENTS:
        logger.info("WhatsApp account_update acknowledged event=%s", event)
        return False
    if update["waba_id"] is None:
        return False
    applied = False
    for channel in resolve_channels_by_waba(settings, update["waba_id"]):
        set_connection_state(settings, channel["tenant_id"], channel["channel_id"], update)
        applied = True
    logger.info("WhatsApp account_update event=%s applied=%s", event, applied)
    return applied


def set_connection_state(settings: Settings, tenant_id: str, channel_id: str,
                         update: dict[str, Any]) -> None:
    """Mark a channel disconnected (reason kept, sends stop) or reconnected (state cleared)."""
    event = update["event"]
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        if event not in DISCONNECT_EVENTS:
            clear_disconnected(cursor, channel_id, event, update.get("at"))
            return
        _ensure_import_row(cursor, channel_id)
        cursor.execute(
            "select disconnected_at is not null from public.whatsapp_history_imports "
            "where channel_id = %s and tenant_id = app.current_tenant_id() for update",
            (channel_id,))
        was_disconnected = bool(cursor.fetchone()[0])
        cursor.execute(
            "update public.whatsapp_history_imports set "
            "disconnected_at = coalesce(disconnected_at, now()), disconnect_event = %s, "
            "disconnect_reason = coalesce(%s, disconnect_reason), "
            "disconnect_initiated_by = coalesce(%s, disconnect_initiated_by), "
            "updated_at = now() where channel_id = %s and tenant_id = app.current_tenant_id()",
            (event, update["reason"], update["initiated_by"], channel_id))
        if not was_disconnected:
            _audit_connection(cursor, channel_id, "whatsapp_coexistence.disconnected", event,
                              update["reason"], update["initiated_by"])


def _audit_connection(cursor: Any, channel_id: str, action: str, event: str,
                      reason: str | None, initiated_by: str | None) -> None:
    from psycopg.types.json import Jsonb  # noqa: PLC0415

    cursor.execute(
        "insert into public.audit_log (tenant_id, actor_user_id, actor_type, action, "
        "entity_type, entity_id, metadata) values (app.current_tenant_id(), null, "
        "'system', %s, 'whatsapp_channel', %s, %s)",
        (action, channel_id, Jsonb({"event": event, "reason": reason,
                                    "initiated_by": initiated_by})))


def clear_disconnected(cursor: Any, channel_id: str, event: str,
                       at: datetime | None = None) -> bool:
    """Clear a channel's disconnected mark inside the caller's tenant transaction and write one
    ``whatsapp_coexistence.reconnected`` audit row. True only when the state really changed: a
    channel that was not disconnected (or has no import record) is left alone and gets no audit row.
    ``at`` is Meta's event time when known: a reconnect older than the stored disconnect was
    delivered out of order and is not applied. No timestamp means it is applied."""
    cursor.execute(
        "select disconnected_at from public.whatsapp_history_imports "
        "where channel_id = %s and tenant_id = app.current_tenant_id() for update", (channel_id,))
    row = cursor.fetchone()
    if row is None or row[0] is None:
        return False
    if at is not None and at < row[0]:
        logger.info("WhatsApp coexistence reconnect ignored as older than the disconnect event=%s",
                    event)
        return False
    cursor.execute(
        "update public.whatsapp_history_imports set disconnected_at = null, "
        "disconnect_event = null, disconnect_reason = null, disconnect_initiated_by = null, "
        "updated_at = now() where channel_id = %s and tenant_id = app.current_tenant_id()",
        (channel_id,))
    _audit_connection(cursor, channel_id, "whatsapp_coexistence.reconnected", event, None, None)
    return True


def is_disconnected(settings: Settings, tenant_id: str, phone_number_id: str) -> bool:
    """True while the Business-app link of this number is marked disconnected. Used as a send guard,
    so it is cheap and answers False before migration 0070 exists. Answers False while
    WHATSAPP_COEXISTENCE_ENABLED is off, so the flag is a real kill switch."""
    if not enabled():
        return False
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(
                "select 1 from public.whatsapp_history_imports h join public.tenant_channels c "
                "on c.id = h.channel_id and c.tenant_id = h.tenant_id "
                "where h.tenant_id = app.current_tenant_id() and c.phone_number_id = %s "
                "and h.disconnected_at is not null limit 1", (phone_number_id,))
            return cursor.fetchone() is not None
    except Exception as error:  # noqa: BLE001
        if getattr(error, "sqlstate", None) in ("42P01", "42703"):
            return False
        raise


def disconnect_text(row: dict[str, Any]) -> str | None:
    """The owner-facing sentence for a disconnected channel (None when connected)."""
    if not row.get("disconnected_at"):
        return None
    reason = DISCONNECT_REASONS.get(row.get("disconnect_reason") or "")
    if reason is None:
        reason = ("The number was removed from the WhatsApp Business account."
                  if row.get("disconnect_event") == "ACCOUNT_OFFBOARDED"
                  else DISCONNECT_REASONS["OTHER"])
    return reason


# --------------------------------------------------------------------------- sync requests
def _sync_fix(error: str | None) -> str:
    if error == "window_expired":
        return ("Meta only accepts this within 24 hours of connecting. In the WhatsApp Business "
                "app disconnect the number (Settings > Account > Business Platform), then connect "
                "it again here.")
    return ("Open the WhatsApp Business app on your phone and make sure it is up to date, then press "
            "Request again (within 24 hours of connecting). If more than 24 hours have passed, "
            "disconnect the number in the app and connect it again.")


def _sync_request(settings: Settings, tenant_id: str, channel_id: str, token: str,
                  phone_number_id: str, which: str, sync_type: str, *, retry: bool) -> str:
    """One once-only smb_app_data call. ``requested`` / ``failed`` / ``skipped``.

    The row is moved to 'requesting' BEFORE the call, in the same transaction that checks it, so two
    workers cannot both call and a crash can never cause a second automatic call. Only an explicit
    owner retry may call again, and only after a recorded failure."""
    col = f"{which}_sync"
    allowed = f"{col}_status = 'failed'" if retry else f"{col}_status is null"
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        _ensure_import_row(cursor, channel_id)
        cursor.execute(
            f"select created_at < now() - make_interval(hours => %s), {col}_status "  # noqa: S608
            "from public.whatsapp_history_imports where channel_id = %s "
            "and tenant_id = app.current_tenant_id() for update", (SYNC_WINDOW_HOURS, channel_id))
        expired, status = cursor.fetchone()
        if (status != "failed") if retry else (status is not None):
            return "skipped"
        if expired:
            cursor.execute(
                f"update public.whatsapp_history_imports set {col}_status = 'failed', "  # noqa: S608
                f"{col}_error = 'window_expired', {col}_at = now(), updated_at = now() "
                "where channel_id = %s and tenant_id = app.current_tenant_id()", (channel_id,))
            return "failed"
        cursor.execute(
            f"update public.whatsapp_history_imports set {col}_status = 'requesting', "  # noqa: S608
            f"{col}_error = null, {col}_request_id = null, {col}_at = now(), updated_at = now() "
            f"where channel_id = %s and tenant_id = app.current_tenant_id() and {allowed}",
            (channel_id,))
        if cursor.rowcount != 1:
            return "skipped"
    try:
        request_id = meta_graph.request_smb_app_data(
            settings.whatsapp_graph_api_version, token, phone_number_id, sync_type)
        outcome, error = "requested", None
    except meta_graph.MetaGraphError as failure:
        request_id, outcome, error = None, "failed", f"meta:{failure.code_label}"[:100]
    except Exception as failure:  # noqa: BLE001 - recorded, never raised into the signup
        request_id, outcome, error = None, "failed", f"error:{type(failure).__name__}"[:100]
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            f"update public.whatsapp_history_imports set {col}_status = %s, "  # noqa: S608
            f"{col}_request_id = %s, {col}_error = %s, {col}_at = now(), updated_at = now() "
            "where channel_id = %s and tenant_id = app.current_tenant_id()",
            (outcome, request_id, error, channel_id))
    logger.info("WhatsApp smb_app_data sync=%s outcome=%s", sync_type, outcome)
    return outcome


def request_syncs(settings: Settings, tenant_id: str, channel_id: str, token: str,
                  phone_number_id: str, *, retry: bool = False) -> dict[str, str]:
    """Ask Meta to start the contacts sync and then the history sync for a coexistence number.

    Idempotent and once-only per sync type (see :func:`_sync_request`); called when the signup
    reaches ready (``retry=False``: a sync that already has any status is left alone) and by the
    owner's "Request again" button (``retry=True``: only syncs recorded as failed are called).
    Never raises: a failure is recorded and shown on the connection page."""
    outcomes: dict[str, str] = {}
    for which, sync_type in SYNC_CALLS:
        try:
            outcomes[which] = _sync_request(settings, tenant_id, channel_id, token, phone_number_id,
                                            which, sync_type, retry=retry)
        except Exception as error:  # noqa: BLE001
            logger.error("WhatsApp smb_app_data bookkeeping failed type=%s", type(error).__name__)
            outcomes[which] = "error"
    return outcomes


def record_echo(settings: Settings, tenant_id: str, channel_id: str, echo: dict[str, Any]) -> str:
    """Store one phone reply and take over the conversation. ``stored`` or ``duplicate``."""
    customer = customer_service.get_or_create_customer(
        settings, tenant_id, channel_id, echo["customer_key"])
    conversation = customer_service.get_or_create_conversation(
        settings, tenant_id, str(customer["id"]), channel_id)
    conversation_id = str(conversation["id"])
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute("select set_config('lock_timeout', '5s', true)")
        cursor.execute("select ai_mode, needs_attention from public.conversations "
                       "where id = %s and tenant_id = app.current_tenant_id() for update",
                       (conversation_id,))
        row = cursor.fetchone()
        if row is None:
            return "duplicate"
        previous, attention = row[0], bool(row[1])
        cursor.execute("select 1 from public.messages where tenant_id = app.current_tenant_id() "
                       "and channel_id = %s and provider_message_id = %s",
                       (channel_id, echo["message_id"]))
        if cursor.fetchone():
            return "duplicate"
        if attention:
            conversation_control.clear_attention_locked(
                cursor, conversation_id, None, "phone_reply")
        if previous != "human":
            cursor.execute("update public.conversations set ai_mode = 'human', updated_at = now() "
                           "where id = %s and tenant_id = app.current_tenant_id()",
                           (conversation_id,))
            conversation_control.record_event(
                cursor, conversation_id=conversation_id, actor_user_id=None,
                event_type="human_takeover", previous_mode=previous, new_mode="human",
                metadata={"source": "phone_reply"})
        at = echo["at"] or datetime.now(timezone.utc)
        from psycopg.types.json import Jsonb  # noqa: PLC0415

        cursor.execute(
            "insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
            "sender_type, provider_message_id, message_type, body_text, payload, provider_timestamp, "
            "received_at) values (app.current_tenant_id(), %s, %s, 'outbound', 'staff', %s, %s, %s, "
            "%s, %s, %s)",
            (channel_id, conversation_id, echo["message_id"], echo["message_type"],
             echo["body_text"], Jsonb({"source": "business_app_echo"}), at, at))
        cursor.execute("update public.conversations set last_message_at = greatest("
                       "coalesce(last_message_at, %s), %s), updated_at = now() where id = %s "
                       "and tenant_id = app.current_tenant_id()", (at, at, conversation_id))
    return "stored"


# --------------------------------------------------------------------------- history
def _ensure_import_row(cursor: Any, channel_id: str) -> None:
    cursor.execute("insert into public.whatsapp_history_imports (tenant_id, channel_id) "
                   "values (app.current_tenant_id(), %s) on conflict do nothing", (channel_id,))


def ensure_pending_import(settings: Settings, tenant_id: str, channel_id: str) -> None:
    """Called when a coexistence number is connected: the import is 'pending' until Meta sends it."""
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            _ensure_import_row(cursor, channel_id)
    except Exception as error:  # noqa: BLE001 - never blocks the signup
        if getattr(error, "sqlstate", None) not in ("42P01", "42703"):
            logger.warning("history import record not created type=%s", type(error).__name__)


def _set_status(settings: Settings, tenant_id: str, channel_id: str, status: str) -> None:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        _ensure_import_row(cursor, channel_id)
        # A finished import is never downgraded by a late "receiving" signal.
        cursor.execute(
            "update public.whatsapp_history_imports set status = %s, updated_at = now() "
            "where channel_id = %s and tenant_id = app.current_tenant_id() "
            "and (status in ('pending', 'receiving') or %s in ('declined', 'failed', 'complete'))",
            (status, channel_id, status))


def _dump_threads(threads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"customer_key": t["customer_key"], "bsuid": t.get("bsuid"),
             "messages": [{**m, "at": m["at"].isoformat()} for m in t["messages"]]} for t in threads]


def _load_threads(raw: Any) -> list[dict[str, Any]]:
    out = []
    for t in raw if isinstance(raw, list) else []:
        out.append({"customer_key": t["customer_key"], "bsuid": t.get("bsuid"),
                    "messages": [{**m, "at": datetime.fromisoformat(m["at"])}
                                 for m in t["messages"]]})
    return out


def stage_chunk(settings: Settings, tenant_id: str, channel_id: str, item: dict[str, Any]) -> str:
    """What the webhook does with a history entry: ``declined``/``failed`` are recorded at once, a
    chunk is stored in the staging table (``staged``, or ``duplicate`` for a resend). Cheap by design."""
    if item["outcome"] in ("declined", "failed"):
        _set_status(settings, tenant_id, channel_id, item["outcome"])
        return item["outcome"]
    from psycopg.types.json import Jsonb  # noqa: PLC0415

    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        _ensure_import_row(cursor, channel_id)
        cursor.execute(
            "insert into public.whatsapp_history_chunks (tenant_id, channel_id, chunk_key, progress, "
            "threads) values (app.current_tenant_id(), %s, %s, %s, %s) "
            "on conflict (tenant_id, channel_id, chunk_key) do nothing",
            (channel_id, item["chunk"], item["progress"], Jsonb(_dump_threads(item["threads"]))))
        staged = cursor.rowcount > 0
        cursor.execute(
            "update public.whatsapp_history_imports set status = 'receiving', updated_at = now() "
            "where channel_id = %s and tenant_id = app.current_tenant_id() and status = 'pending'",
            (channel_id,))
    return "staged" if staged else "duplicate"


def due_tenants(settings: Settings) -> list[str]:
    """Tenants with a staged chunk to import (definer function from migration 0070)."""
    try:
        with connect(settings.app_database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute("select * from app.whatsapp_history_chunk_tenants()")
                return [str(r[0]) for r in cursor.fetchall() if r[0] is not None]
    except Exception as error:  # noqa: BLE001
        if getattr(error, "sqlstate", None) in ("42883", "42P01"):
            return []
        raise


def _claim(settings: Settings, tenant_id: str) -> dict[str, Any] | None:
    """Claim the oldest unprocessed chunk of the tenant, or None. A chunk that has failed too often
    is retired and its import marked 'failed'."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select channel_id, chunk_key, progress, threads, attempts "
            "from public.whatsapp_history_chunks where tenant_id = app.current_tenant_id() "
            "and processed_at is null and (claimed_at is null or claimed_at < now() - "
            "make_interval(mins => %s)) order by created_at, chunk_key limit 1 "
            "for update skip locked", (CLAIM_EXPIRES_MINUTES,))
        row = cursor.fetchone()
        if row is None:
            return None
        channel_id, chunk_key, progress, threads, attempts = row
        if attempts >= MAX_ATTEMPTS:
            cursor.execute(
                "update public.whatsapp_history_chunks set processed_at = now(), threads = '[]'::jsonb "
                "where channel_id = %s and chunk_key = %s and tenant_id = app.current_tenant_id()",
                (channel_id, chunk_key))
            cursor.execute(
                "update public.whatsapp_history_imports set status = 'failed', updated_at = now() "
                "where channel_id = %s and tenant_id = app.current_tenant_id() "
                "and status <> 'declined'", (channel_id,))
            return {"retired": True}
        cursor.execute(
            "update public.whatsapp_history_chunks set claimed_at = now(), attempts = attempts + 1 "
            "where channel_id = %s and chunk_key = %s and tenant_id = app.current_tenant_id()",
            (channel_id, chunk_key))
    return {"channel_id": str(channel_id), "chunk": chunk_key, "progress": progress,
            "threads": _load_threads(threads)}


def process_pending(settings: Settings, budget: float = BUDGET_SECONDS) -> int:
    """One worker pass: import staged chunks (oldest first, every tenant) until none is left or the
    time budget is spent. Returns the number of NEW messages stored. Never raises for one bad chunk."""
    started = time.monotonic()
    stored = 0
    for tenant_id in due_tenants(settings):
        while time.monotonic() - started < budget:
            try:
                claim = _claim(settings, tenant_id)
                if claim is None:
                    break
                if claim.get("retired"):
                    continue
                stored += import_chunk(settings, tenant_id, claim["channel_id"], claim)
                with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
                    cursor.execute(
                        "update public.whatsapp_history_chunks set processed_at = now(), "
                        "threads = '[]'::jsonb where channel_id = %s and chunk_key = %s "
                        "and tenant_id = app.current_tenant_id()",
                        (claim["channel_id"], claim["chunk"]))
            except Exception as error:  # noqa: BLE001 - the claim expires and the chunk is retried
                logger.error("History chunk import failed type=%s", type(error).__name__)
                break
    return stored


def import_chunk(settings: Settings, tenant_id: str, channel_id: str, item: dict[str, Any]) -> int:
    """Store one staged history chunk. Returns the number of NEW messages stored (0 for a resend)."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        _ensure_import_row(cursor, channel_id)
        cursor.execute("select chunk_keys, status from public.whatsapp_history_imports "
                       "where channel_id = %s and tenant_id = app.current_tenant_id() for update",
                       (channel_id,))
        seen, status = cursor.fetchone()
    if item["chunk"] in (seen or []) and status in ("receiving", "complete"):
        return 0  # a chunk that was already imported completely
    stored = 0
    for thread in item["threads"]:
        stored += _import_thread(settings, tenant_id, channel_id, thread)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select count(*), min(received_at), max(received_at) from public.messages "
            "where tenant_id = app.current_tenant_id() and channel_id = %s "
            "and imported_from = 'history'", (channel_id,))
        count, first, last = cursor.fetchone()
        # Complete once a chunk that reports 100% has been imported and no other chunk is still
        # waiting (the in-flight chunk's own row is still unprocessed, so it is excluded).
        cursor.execute(
            "select exists (select 1 from public.whatsapp_history_chunks where channel_id = %s "
            "and tenant_id = app.current_tenant_id() and progress >= 100 and "
            "(processed_at is not null or chunk_key = %s)) and not exists (select 1 from "
            "public.whatsapp_history_chunks where channel_id = %s and tenant_id = "
            "app.current_tenant_id() and processed_at is null and chunk_key <> %s)",
            (channel_id, item["chunk"], channel_id, item["chunk"]))
        final = bool(cursor.fetchone()[0])
        cursor.execute(
            "update public.whatsapp_history_imports set "
            "chunk_keys = case when %s = any(chunk_keys) then chunk_keys "
            "                  else array_append(chunk_keys, %s) end, "
            "chunks_received = cardinality(case when %s = any(chunk_keys) then chunk_keys "
            "                  else array_append(chunk_keys, %s) end), "
            "message_count = %s, first_message_at = %s, last_message_at = %s, "
            "status = case when status = 'complete' or %s then 'complete' "
            "              when status in ('declined', 'failed') then status else 'receiving' end, "
            "updated_at = now() "
            "where channel_id = %s and tenant_id = app.current_tenant_id()",
            (item["chunk"], item["chunk"], item["chunk"], item["chunk"], count, first, last,
             final, channel_id))
    return stored


def _import_thread(settings: Settings, tenant_id: str, channel_id: str,
                   thread: dict[str, Any]) -> int:
    from psycopg.types.json import Jsonb  # noqa: PLC0415

    messages = sorted(thread["messages"], key=lambda m: (m["at"], m["id"]))
    first_at, last_at = messages[0]["at"], messages[-1]["at"]
    stored = 0
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        customer_id = _customer(cursor, thread["customer_key"], thread.get("bsuid"), first_at, last_at)
        cursor.execute(
            "select id from public.conversations where tenant_id = app.current_tenant_id() "
            "and customer_id = %s and channel_id = %s and status = 'open' "
            "order by updated_at desc limit 1", (customer_id, channel_id))
        row = cursor.fetchone()
        if row:
            conversation_id = str(row[0])
        else:
            # created_at / last_message_at carry the chat's own dates, so an imported chat sorts
            # where it belongs and does not look like new activity.
            cursor.execute(
                "insert into public.conversations (tenant_id, customer_id, channel_id, status, "
                "created_at, updated_at, last_message_at) values (app.current_tenant_id(), %s, %s, "
                "'open', %s, %s, %s) returning id", (customer_id, channel_id, first_at, last_at,
                                                     last_at))
            conversation_id = str(cursor.fetchone()[0])
        marker = Jsonb({"imported_from": "history"})
        for start in range(0, len(messages), BATCH):
            batch = messages[start:start + BATCH]
            cursor.executemany(
                "insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                "sender_type, provider_message_id, message_type, body_text, payload, "
                "provider_timestamp, received_at, created_at, imported_from) values "
                "(app.current_tenant_id(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'history') "
                "on conflict (tenant_id, channel_id, provider_message_id) do nothing",
                [(channel_id, conversation_id,
                  "inbound" if m["from_customer"] else "outbound",
                  "customer" if m["from_customer"] else "staff",
                  m["id"], m["message_type"], m["body_text"], marker, m["at"], m["at"], m["at"])
                 for m in batch])
            stored += max(cursor.rowcount, 0)
    return stored


def _customer(cursor: Any, key: str, bsuid: str | None, first_at: datetime,
              last_at: datetime) -> str:
    """The thread's customer, created if needed WITHOUT touching an existing customer's dates.

    ``key`` is the phone number, or the BSUID when Meta gave no number. When the thread carries both
    (``bsuid`` set) the pair is linked the way a live message links it (0064 aliases)."""
    aliases = identity_service.available(cursor)
    link = {"phone": key, "bsuid": bsuid} if (bsuid and aliases) else None
    if link:
        found_id, _wa = identity_service.resolve(cursor, key, link)
        if found_id:
            return found_id
    found = identity_service.customer_for(cursor, key) if aliases else None
    if found is None:
        cursor.execute("select id from public.customers where tenant_id = app.current_tenant_id() "
                       "and wa_id = %s", (key,))
        row = cursor.fetchone()
        found = (str(row[0]), key) if row else None
    if found:
        return found[0]
    if aliases:
        identity_service._lock_identity(cursor)
    cursor.execute(
        "insert into public.customers (tenant_id, wa_id, metadata, created_at, updated_at, "
        "last_interaction_at) values (app.current_tenant_id(), %s, '{}'::jsonb, %s, %s, %s) "
        "on conflict (tenant_id, wa_id) do update set wa_id = excluded.wa_id returning id",
        (key, first_at, last_at, last_at))
    customer_id = str(cursor.fetchone()[0])
    if aliases:
        identity_service.record_new_customer(cursor, customer_id, key, link)
    return customer_id


# --------------------------------------------------------------------------- reads (pages)
_STATUS_COLUMNS = ("channel_id", "status", "chunks_received", "message_count", "first_message_at",
                   "last_message_at", "updated_at", "contacts_sync_status", "contacts_sync_request_id",
                   "contacts_sync_error", "contacts_sync_at", "history_sync_status",
                   "history_sync_request_id", "history_sync_error", "history_sync_at",
                   "disconnected_at", "disconnect_event", "disconnect_reason",
                   "disconnect_initiated_by", "created_at")


def import_status(settings: Settings, tenant_id: str) -> list[dict[str, Any]]:
    """Import, sync and connection records of the tenant's channels (empty before migration 0070).
    Each row also carries ``disconnect_text`` and ``sync_problems`` (what failed and how to fix it)."""
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(
                "select " + ", ".join(f"h.{c}" for c in _STATUS_COLUMNS) + " "  # noqa: S608
                "from public.whatsapp_history_imports h "
                "where h.tenant_id = app.current_tenant_id() order by h.created_at")
            rows = [dict(zip(_STATUS_COLUMNS, row, strict=True)) for row in cursor.fetchall()]
    except Exception as error:  # noqa: BLE001
        if getattr(error, "sqlstate", None) in ("42P01", "42703"):
            return []
        raise
    now = datetime.now(timezone.utc)
    for row in rows:
        row["disconnect_text"] = disconnect_text(row)
        row["sync_problems"] = _sync_problems(row, now)
    return rows


def _sync_problems(row: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    labels = {"contacts": "Contacts sync", "history": "Chat history sync"}
    problems = []
    for which, _type in SYNC_CALLS:
        status, error = row.get(f"{which}_sync_status"), row.get(f"{which}_sync_error")
        at = row.get(f"{which}_sync_at")
        if status == "failed":
            problems.append({"which": which, "label": labels[which], "error": error,
                             "fix": _sync_fix(error), "retry": error != "window_expired"})
        elif status == "requesting" and at and (now - at).total_seconds() > SYNC_STALE_MINUTES * 60:
            # The call may or may not have reached Meta. It is never repeated automatically.
            problems.append({"which": which, "label": labels[which], "error": "unknown_outcome",
                             "fix": _sync_fix(None), "retry": True})
    return problems


def retry_failed_syncs(settings: Settings, tenant_id: str, channel_id: str,
                       token: str, phone_number_id: str) -> dict[str, str]:
    """The owner's explicit "Request again": calls only the syncs recorded as failed (or stuck)."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "update public.whatsapp_history_imports set "
            "contacts_sync_status = case when contacts_sync_status = 'requesting' and contacts_sync_at "
            "< now() - make_interval(mins => %s) then 'failed' else contacts_sync_status end, "
            "history_sync_status = case when history_sync_status = 'requesting' and history_sync_at "
            "< now() - make_interval(mins => %s) then 'failed' else history_sync_status end "
            "where channel_id = %s and tenant_id = app.current_tenant_id()",
            (SYNC_STALE_MINUTES, SYNC_STALE_MINUTES, channel_id))
    return request_syncs(settings, tenant_id, channel_id, token, phone_number_id, retry=True)


IMPORT_LABELS = {
    "pending": "Waiting for Meta to send your chats",
    "receiving": "Receiving your chats",
    "complete": "Imported",
    "declined": "You chose not to share past chats",
    "failed": "Import failed",
}

SYNC_LABELS = {
    "requesting": "Requesting from Meta",
    "requested": "Requested. Meta is sending it",
    "failed": "Could not be requested",
}
