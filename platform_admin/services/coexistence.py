"""WhatsApp coexistence (WhatsApp Business app number connected to Samma), webhook side (T1041).

Three webhook fields arrive for a number that stays on the owner's phone:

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
import time
from datetime import datetime, timezone
from typing import Any

from saas.db import connect
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import conversation_control, customers as customer_service, identity as identity_service
from . import whatsapp as whatsapp_service

logger = logging.getLogger("platform_admin")

ENV_FLAG = "WHATSAPP_COEXISTENCE_ENABLED"
ECHO_FIELD = "smb_message_echoes"
HISTORY_FIELD = "history"
STATE_SYNC_FIELD = "smb_app_state_sync"
FIELDS = (ECHO_FIELD, HISTORY_FIELD, STATE_SYNC_FIELD)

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


def _when(value: Any) -> datetime | None:
    try:
        seconds = int(str(value))
    except (TypeError, ValueError):
        return None
    if not 946684800 <= seconds <= 4102444800:  # year 2000 .. 2100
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
                if not isinstance(thread, dict):
                    continue
                customer = _key(thread.get("id"))
                if customer is None:
                    continue
                messages = []
                for message in thread.get("messages") if isinstance(
                        thread.get("messages"), list) else []:
                    if not isinstance(message, dict):
                        continue
                    message_id, at = message.get("id"), _when(message.get("timestamp"))
                    if not (isinstance(message_id, str)
                            and whatsapp_service.MESSAGE_ID_RE.fullmatch(message_id) and at):
                        continue
                    message_type, _kind, body = _body(message, HISTORY_PLACEHOLDERS)
                    sender = _key(message.get("from")) or _key(message.get("from_user_id"))
                    messages.append({"id": message_id, "at": at, "message_type": message_type,
                                     "body_text": body, "from_customer": sender == customer})
                if messages:
                    threads.append({"customer_key": customer, "messages": messages})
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


# --------------------------------------------------------------------------- handling
def handle(settings: Settings, payload: Any) -> dict[str, int]:
    """Apply every coexistence field of one delivery. Returns counts only (safe to log)."""
    result = {"echoes": 0, "history_chunks": 0, "contacts": 0, "ignored": 0}
    channels: dict[str, dict[str, Any] | None] = {}

    def channel_of(phone_number_id: str) -> dict[str, Any] | None:
        if phone_number_id not in channels:
            channels[phone_number_id] = resolve_channel(settings, phone_number_id)
        return channels[phone_number_id]

    result["contacts"] = count_state_sync(payload)
    for echo in parse_echoes(payload):
        channel = channel_of(echo["phone_number_id"])
        if channel is None:
            result["ignored"] += 1
            continue
        if record_echo(settings, channel["tenant_id"], channel["channel_id"], echo) == "stored":
            result["echoes"] += 1
    for item in parse_history(payload):
        channel = channel_of(item["phone_number_id"])
        if channel is None:
            result["ignored"] += 1
            continue
        if stage_chunk(settings, channel["tenant_id"], channel["channel_id"], item) == "staged":
            result["history_chunks"] += 1
    logger.info("coexistence webhook echoes=%s history_chunks=%s contacts=%s ignored=%s",
                result["echoes"], result["history_chunks"], result["contacts"], result["ignored"])
    return result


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
    return [{"customer_key": t["customer_key"],
             "messages": [{**m, "at": m["at"].isoformat()} for m in t["messages"]]} for t in threads]


def _load_threads(raw: Any) -> list[dict[str, Any]]:
    out = []
    for t in raw if isinstance(raw, list) else []:
        out.append({"customer_key": t["customer_key"],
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
        customer_id = _customer(cursor, thread["customer_key"], first_at, last_at)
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


def _customer(cursor: Any, key: str, first_at: datetime, last_at: datetime) -> str:
    """The thread's customer, created if needed WITHOUT touching an existing customer's dates."""
    aliases = identity_service.available(cursor)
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
        identity_service.record_new_customer(cursor, customer_id, key, None)
    return customer_id


# --------------------------------------------------------------------------- reads (pages)
def import_status(settings: Settings, tenant_id: str) -> list[dict[str, Any]]:
    """Import records of the tenant's channels (empty before migration 0070)."""
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(
                "select h.channel_id, h.status, h.chunks_received, h.message_count, "
                "h.first_message_at, h.last_message_at, h.updated_at "
                "from public.whatsapp_history_imports h "
                "where h.tenant_id = app.current_tenant_id() order by h.created_at")
            names = ("channel_id", "status", "chunks_received", "message_count",
                     "first_message_at", "last_message_at", "updated_at")
            return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
    except Exception as error:  # noqa: BLE001
        if getattr(error, "sqlstate", None) in ("42P01", "42703"):
            return []
        raise


IMPORT_LABELS = {
    "pending": "Waiting for Meta to send your chats",
    "receiving": "Receiving your chats",
    "complete": "Imported",
    "declined": "You chose not to share past chats",
    "failed": "Import failed",
}
