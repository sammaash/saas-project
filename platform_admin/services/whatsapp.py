"""Verified WhatsApp webhook routing and the gated outbound text adapter.

Inbound parsing is deliberately strict and typed: an event carries a ``kind`` so the
caller can decide what to do with it instead of assuming free text. Delivery-status
webhooks are parsed separately because they describe messages we sent, not messages a
customer sent, and they are not deduplicated by the webhook-claim table.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import uuid
import urllib.error
import urllib.request
from typing import Any

import contextvars

from saas import db_errors
from saas.bot import MAX_HISTORY_TURNS
from saas.db import connect
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import product_images
from .validation import ServiceError

# Messages the provider accepted during the current request (S1). The database-
# unavailable fallback reads it so it can never follow a reply that already went out.
_sent_in_request: contextvars.ContextVar[int] = contextvars.ContextVar(
    "whatsapp_sent_in_request", default=0
)


def reset_request_sends() -> None:
    _sent_in_request.set(0)


def sent_in_request() -> int:
    return _sent_in_request.get()


PHONE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")
# Meta's message ids look like "wamid.HBgMMjU0NzIzNTk1MzM0FQIAERgSRjk2NDBCNUIwQzFGQkI5RkQyAA==".
# The payload is base64, so it can contain "+", "/" and "=" padding. An earlier pattern
# excluded those characters, which made every real inbound message fail validation and be
# silently ignored (200 {"ignored": true}, no rows written) while the tests passed because
# their fixtures used a simplified id.
MESSAGE_ID_RE = re.compile(r"^[A-Za-z0-9_.:+/=-]{1,200}$")
#: Longest reaction emoji kept (a ZWJ family sequence is ~11 code points); anything longer is not an emoji.
MAX_REACTION_EMOJI_LENGTH = 32
CUSTOMER_KEY_RE = re.compile(r"^\+?[1-9][0-9]{6,30}$")
#: Business-scoped user id (BSUID), Meta 2026: "<ISO 3166 alpha-2>.<up to 128 alphanumerics>",
#: e.g. "US.13491208655302741918". A customer who has a WhatsApp username arrives with this in
#: ``from_user_id`` and NO phone number in ``from`` until the business has an earlier chat
#: with them, so it becomes their customer key. Parent BSUIDs ("US.ENT.…") are not used.
BSUID_RE = re.compile(r"^[A-Z]{2}\.[A-Za-z0-9]{1,128}$")


def is_bsuid(value: Any) -> bool:
    """True when ``value`` is a business-scoped user id rather than a phone number."""
    return isinstance(value, str) and BSUID_RE.fullmatch(value) is not None


def _sender_key(message: dict[str, Any]) -> str | None:
    """The customer key for one inbound message: the phone number, else the BSUID.

    The phone number wins whenever Meta includes it, so existing customers keep the key they
    already have; the BSUID is used only when Meta withholds the number.
    """
    sender = message.get("from")
    if isinstance(sender, str) and CUSTOMER_KEY_RE.fullmatch(sender):
        return sender
    user_id = message.get("from_user_id")
    return user_id if is_bsuid(user_id) else None


def normalize_phone(value: Any) -> str | None:
    """A phone number in the alias form (digits only, no ``+``), or None when it is not one."""
    if isinstance(value, str) and CUSTOMER_KEY_RE.fullmatch(value):
        return value.lstrip("+")
    return None


def _link_evidence(message: dict[str, Any], contacts: Any) -> dict[str, str] | None:
    """A verified phone <-> BSUID pair for the sender of ``message``, or None.

    A link exists only when Meta itself puts BOTH identifiers on the same sender in the
    structured webhook fields: ``messages[].from`` (phone) with ``messages[].from_user_id``
    (BSUID), and/or the sender's ``contacts[]`` entry (``wa_id`` with ``user_id`` or ``from_user_id``). Message
    text, profile names and anything else are never read here. If two sources disagree about
    either identifier the result is None (ambiguous), never a guess.
    """
    phones: set[str] = set()
    bsuids: set[str] = set()
    sender_phone = normalize_phone(message.get("from"))
    sender_bsuid = message.get("from_user_id") if is_bsuid(message.get("from_user_id")) else None
    if sender_phone:
        phones.add(sender_phone)
    if sender_bsuid:
        bsuids.add(sender_bsuid)
    if isinstance(contacts, list):
        for contact in contacts:
            if not isinstance(contact, dict):
                continue
            contact_phone = normalize_phone(contact.get("wa_id"))
            contact_bsuid = next((c for c in (contact.get("user_id"), contact.get("from_user_id"))
                                  if is_bsuid(c)), None)
            if not (contact_phone and contact_bsuid):
                continue  # one identifier is no link
            # Only the sender's own contact entry counts, not another contact in the batch.
            if contact_phone != sender_phone and contact_bsuid != sender_bsuid:
                continue
            phones.add(contact_phone)
            bsuids.add(contact_bsuid)
    if len(phones) == 1 and len(bsuids) == 1:
        return {"phone": next(iter(phones)), "bsuid": next(iter(bsuids))}
    return None


def _addressed(payload: dict[str, Any]) -> dict[str, Any]:
    """Address a send to a BSUID through Meta's ``recipient`` field (``to`` is phones only)."""
    recipient = payload.get("to")
    if not is_bsuid(recipient):
        return payload
    addressed = {key: value for key, value in payload.items() if key != "to"}
    addressed["recipient_type"] = "individual"
    addressed["recipient"] = recipient
    return addressed

#: Meta documents 256 characters for an interactive reply id. Anything longer did not come
#: from our own renderer, so it is dropped rather than trusted.
ACTION_ID_MAX = 256
#: Provider error text is stored for diagnosis, never shown to a customer.
PROVIDER_ERROR_TEXT_MAX = 500
#: The four statuses the messages table accepts (0033). A status outside this set is
#: ignored instead of writing a value the CHECK constraint would reject.
DELIVERY_STATUSES = frozenset({"sent", "delivered", "read", "failed"})


class WhatsAppSendError(ServiceError):
    """A send that failed, carrying Meta's diagnostic fields.

    ``message`` stays exactly what it was before this class existed, so the response
    body Meta receives does not change. The extra attributes exist only so the webhook
    can record a structured error against the outbound row.
    """

    def __init__(
        self,
        message: str,
        status: int = 502,
        *,
        provider_code: str | None = None,
        provider_message: str | None = None,
        http_status: int | None = None,
        ambiguous: bool = False,
    ):
        super().__init__(message, status)
        self.provider_code = provider_code
        self.provider_message = provider_message
        #: HTTP status when Meta answered at all. None for transport failures.
        self.http_status = http_status
        #: True when the message may have been accepted even though this call failed.
        #: Callers must never retry automatically in that case.
        self.ambiguous = ambiguous


def verify_signature(raw_body: bytes, header: str | None, app_secret: str | None) -> bool:
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(header[7:], expected)


def _valid_action_id(value: Any) -> str | None:
    """A usable interactive reply id, or None.

    The id is opaque to us (it is echoed back verbatim), so the only checks are the
    ones that keep it safe to store and match: a real string, bounded length, no NUL.
    """
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > ACTION_ID_MAX or "\x00" in cleaned:
        return None
    return cleaned


def _first_provider_error(errors: Any) -> tuple[str | None, str | None]:
    """Meta's first error entry as (code, text). Never raises."""
    if not isinstance(errors, list) or not errors:
        return None, None
    first = errors[0]
    if not isinstance(first, dict):
        return None, None
    code = first.get("code")
    code_text = None if code is None else str(code).strip()[:40] or None
    message = first.get("message") or first.get("title") or first.get("error_data")
    if isinstance(message, dict):
        message = message.get("details")
    if not isinstance(message, str) or not message.strip():
        return code_text, None
    return code_text, message.strip()[:PROVIDER_ERROR_TEXT_MAX].replace("\x00", "")



def _profile_name(contacts: Any, sender: str) -> str | None:
    """The sender's WhatsApp profile name from the webhook ``contacts`` block, if any."""
    if not isinstance(contacts, list):
        return None
    for contact in contacts:
        if not isinstance(contact, dict):
            continue
        # The contact belongs to this sender when its phone (wa_id) or, for a username
        # customer with no phone shared, its BSUID (user_id) is the sender's key. A contact
        # with neither id is accepted as before (single-contact deliveries).
        ids = (contact.get("wa_id"), contact.get("user_id"))
        if sender not in ids and ids != (None, None):
            continue
        profile = contact.get("profile")
        name = profile.get("name") if isinstance(profile, dict) else None
        if isinstance(name, str):
            cleaned = " ".join(name.split())[:200]
            if cleaned and "\x00" not in cleaned:
                return cleaned
    return None


def parse_template_buttons(payload: Any) -> list[dict[str, str]]:
    """Every template quick-reply tap in the payload, in order (see ``parse_event``).

    ``parse_event`` returns one event per webhook delivery (text wins). A customer's
    "Stop promotions" tap batched with a text message must still be honoured, so the
    webhook asks for the taps separately; each carries its own message id, so the normal
    per-message claim keeps every one of them single-use.
    """
    taps: list[dict[str, str]] = []
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        return taps
    for entry in payload.get("entry", []):
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes", []):
            value = change.get("value") if isinstance(change, dict) else None
            if not isinstance(value, dict):
                continue
            messages = value.get("messages")
            if not isinstance(messages, list):
                continue
            for message in messages:
                if not isinstance(message, dict) or message.get("type") != "button":
                    continue
                single = {**payload, "entry": [{"changes": [{"value": {
                    **value, "messages": [message]}}]}]}
                event = parse_event(single)
                if event and event.get("action_type") == "template_button":
                    taps.append(event)
    return taps


def parse_event(payload: Any) -> dict[str, str] | None:
    """The first actionable inbound message, typed, or None.

    Only two kinds are produced:
      * ``text``        -- ``text`` carries the (truncated) body.
      * ``interactive`` -- ``action_type``/``action_id``/``action_title`` describe the tap.
        A quick-reply button on a template arrives as ``action_type`` ``template_button``.

    Text wins over a tap when both appear in one payload: a batch is delivered in order,
    but dropping a typed message because a button event arrived first would lose a real
    customer request. A tap is therefore remembered and returned only if the payload
    contains no text at all.

    Anything else (media, reactions, unsupported interactive types) still returns None,
    which the route acknowledges and ignores exactly as before. A customer-visible
    fallback for unsupported messages is a separate, unapproved change.
    """
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        return None
    interactive_event: dict[str, str] | None = None
    for entry in payload.get("entry", []):
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes", []):
            value = change.get("value") if isinstance(change, dict) else None
            if not isinstance(value, dict):
                continue
            metadata = value.get("metadata")
            messages = value.get("messages")
            if not isinstance(metadata, dict) or not isinstance(messages, list):
                continue
            phone_number_id = metadata.get("phone_number_id")
            if not isinstance(phone_number_id, str) or not PHONE_ID_RE.fullmatch(phone_number_id):
                continue
            for message in messages:
                if not isinstance(message, dict):
                    continue
                message_id = message.get("id")
                sender = _sender_key(message)
                if not (
                    isinstance(message_id, str) and MESSAGE_ID_RE.fullmatch(message_id)
                    and sender is not None
                ):
                    continue
                base = {
                    "phone_number_id": phone_number_id,
                    "message_id": message_id,
                    "customer_key": sender,
                }
                profile_name = _profile_name(value.get("contacts"), sender)
                if profile_name:
                    base["profile_name"] = profile_name
                link = _link_evidence(message, value.get("contacts"))
                if link:
                    base["link"] = link
                # The wamid of the message a reply or tap answers (e.g. the button message).
                context = message.get("context")
                context_id = context.get("id") if isinstance(context, dict) else None
                if isinstance(context_id, str) and MESSAGE_ID_RE.fullmatch(context_id):
                    base["context_id"] = context_id
                text = message.get("text")
                body = text.get("body") if isinstance(text, dict) else None
                if isinstance(body, str) and body.strip():
                    return {**base, "kind": "text", "text": body[:4000]}
                # A quick-reply button on a template we sent (e.g. Meta's "Stop promotions").
                button = message.get("button") if message.get("type") == "button" else None
                if isinstance(button, dict) and interactive_event is None:
                    button_text = button.get("text")
                    action_id = _valid_action_id(button.get("payload")) or _valid_action_id(
                        button_text
                    )
                    if action_id:
                        interactive_event = {
                            **base,
                            "kind": "interactive",
                            "action_type": "template_button",
                            "action_id": action_id,
                            "action_title": (
                                button_text[:200] if isinstance(button_text, str) else ""
                            ),
                        }
                interactive = message.get("interactive")
                if isinstance(interactive, dict):
                    action_type = interactive.get("type")
                    if action_type == "nfm_reply":
                        # A WhatsApp Flow completion (T1063). The reply is untrusted: only a
                        # bounded raw string is kept here; menu.parse_flow_response validates it.
                        reply = interactive.get("nfm_reply")
                        raw = reply.get("response_json") if isinstance(reply, dict) else None
                        if isinstance(raw, str) and interactive_event is None:
                            event = {
                                **base,
                                "kind": "interactive",
                                "action_type": "nfm_reply",
                                "action_id": FLOW_REPLY_ACTION_ID,
                                "action_title": "Flow completed",
                            }
                            if len(raw) <= FLOW_RESPONSE_MAX_CHARS:
                                event["flow_response"] = raw
                            else:
                                event["flow_response_oversized"] = "1"
                            interactive_event = event
                    if action_type in ("button_reply", "list_reply"):
                        reply = interactive.get(action_type)
                        action_id = _valid_action_id(
                            reply.get("id") if isinstance(reply, dict) else None
                        )
                        if action_id:
                            title = reply.get("title") if isinstance(reply, dict) else None
                            # Remember the first tap but keep scanning: a text message
                            # later in the same batch must not be lost.
                            if interactive_event is None:
                                interactive_event = {
                                    **base,
                                    "kind": "interactive",
                                    "action_type": str(action_type),
                                    "action_id": action_id,
                                    "action_title": (
                                        title[:200] if isinstance(title, str) else ""
                                    ),
                                }
    return interactive_event


def parse_reaction_events(payload: Any) -> list[dict[str, str]]:
    """Every customer reaction in a webhook (T1035), in order. Never raises.

    A reaction is a message of type ``reaction``: ``reaction.message_id`` is the wamid of the
    message reacted to and ``reaction.emoji`` is empty (or absent) when the reaction is removed.
    This is separate from ``parse_event`` on purpose: a reaction is never an actionable customer
    message (it must not start an AI turn, a booking step, a reply, or a consent change), so
    ``parse_event`` keeps ignoring it exactly as before and a text in the same payload is still
    handled normally. Each item has ``phone_number_id``, ``customer_key``, ``reacted_message_id``,
    ``emoji`` ("" = removed) and, when Meta sent both identifiers, ``link``.
    """
    events: list[dict[str, str]] = []
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        return events
    entries = payload.get("entry")
    for entry in entries if isinstance(entries, list) else []:
        changes = entry.get("changes") if isinstance(entry, dict) else None
        for change in changes if isinstance(changes, list) else []:
            value = change.get("value") if isinstance(change, dict) else None
            if not isinstance(value, dict):
                continue
            metadata = value.get("metadata")
            messages = value.get("messages")
            if not isinstance(metadata, dict) or not isinstance(messages, list):
                continue
            phone_number_id = metadata.get("phone_number_id")
            if not isinstance(phone_number_id, str) or not PHONE_ID_RE.fullmatch(phone_number_id):
                continue
            for message in messages:
                if not isinstance(message, dict) or message.get("type") != "reaction":
                    continue
                reaction = message.get("reaction")
                sender = _sender_key(message)
                if not isinstance(reaction, dict) or sender is None:
                    continue
                target = reaction.get("message_id")
                if not (isinstance(target, str) and MESSAGE_ID_RE.fullmatch(target)):
                    continue
                emoji = reaction.get("emoji")
                if emoji is None:
                    emoji = ""
                if not isinstance(emoji, str):
                    continue
                emoji = emoji.strip()
                if len(emoji) > MAX_REACTION_EMOJI_LENGTH:
                    continue
                item = {
                    "phone_number_id": phone_number_id,
                    "customer_key": sender,
                    "reacted_message_id": target,
                    "emoji": emoji,
                }
                link = _link_evidence(message, value.get("contacts"))
                if link:
                    item["link"] = link
                events.append(item)
    return events


def parse_status_events(payload: Any) -> list[dict[str, str]]:
    """Every delivery-status entry in a webhook, in order. Never raises.

    Status webhooks describe messages *we* sent. They are not deduplicated by
    ``whatsapp_webhook_events`` (there is no customer message id to claim), so applying
    one must be idempotent -- which is why the update is guarded by a transition rule
    rather than by the claim table.
    """
    events: list[dict[str, str]] = []
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        return events
    for entry in payload.get("entry", []):
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes", []):
            value = change.get("value") if isinstance(change, dict) else None
            if not isinstance(value, dict):
                continue
            metadata = value.get("metadata")
            statuses = value.get("statuses")
            if not isinstance(metadata, dict) or not isinstance(statuses, list):
                continue
            phone_number_id = metadata.get("phone_number_id")
            if not isinstance(phone_number_id, str) or not PHONE_ID_RE.fullmatch(phone_number_id):
                continue
            for item in statuses:
                if not isinstance(item, dict):
                    continue
                message_id = item.get("id")
                status = item.get("status")
                if not (
                    isinstance(message_id, str) and MESSAGE_ID_RE.fullmatch(message_id)
                    and isinstance(status, str) and status in DELIVERY_STATUSES
                ):
                    continue
                error_code, error_message = _first_provider_error(item.get("errors"))
                callback = item.get("biz_opaque_callback_data")
                events.append(
                    {
                        "phone_number_id": phone_number_id,
                        "provider_message_id": message_id,
                        "status": status,
                        "error_code": error_code or "",
                        # Correlates a status with the outbound row even when the send
                        # response (and therefore the wamid) was never recorded.
                        "biz_opaque_callback_data": (
                            callback[:200]
                            if isinstance(callback, str) and len(callback) <= 200
                            else ""
                        ),
                        "error_message": error_message or "",
                    }
                )
    return events



def resolve_channel(settings: Settings, phone_number_id: str) -> dict[str, Any] | None:
    with connect(settings.app_database_url) as connection:
        with connection.cursor() as cursor:
            db_errors.apply_session_limits(cursor)
            cursor.execute(
                "select * from app.resolve_whatsapp_channel(%s)", (phone_number_id,)
            )
            row = cursor.fetchone()
            if row is None:
                return None
            return dict(zip((column.name for column in cursor.description), row, strict=True))


def get_channel(settings: Settings, tenant_id: str, channel_id: str) -> dict[str, Any] | None:
    """One tenant channel by id (for outbound sends), scoped to the caller's tenant."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select * from public.tenant_channels "
            "where id = %s and tenant_id = app.current_tenant_id()",
            (channel_id,),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        return dict(zip((column.name for column in cursor.description), row, strict=True))


def claim_event(
    settings: Settings, tenant_id: str, channel_id: str, message_id: str, customer_key: str
) -> bool:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            """
            insert into public.whatsapp_webhook_events
                (tenant_id, channel_id, message_id, customer_key)
            values (app.current_tenant_id(), %s, %s, %s)
            on conflict (message_id) do nothing
            """,
            (channel_id, message_id, customer_key),
        )
        return cursor.rowcount == 1


def reclaim_failed_event(
    settings: Settings, tenant_id: str, message_id: str, error_code: str
) -> bool:
    """Take back an inbound event that failed with ``error_code``, for a redelivery to retry.

    Atomic: of two concurrent redeliveries only one gets it back.
    """
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            """
            update public.whatsapp_webhook_events
            set status = 'processing', error_code = null, processed_at = null
            where message_id = %s and tenant_id = app.current_tenant_id()
              and status = 'failed' and error_code = %s
            """,
            (message_id, error_code),
        )
        return cursor.rowcount == 1


def update_event(
    settings: Settings,
    tenant_id: str,
    message_id: str,
    status: str,
    error_code: str | None = None,
    response_message_id: str | None = None,
) -> None:
    """Record the outcome of one claimed inbound message.

    ``response_message_id`` is the wamid of the reply we sent for it. It is written with
    ``coalesce`` so a later failure update cannot erase a wamid that was already recorded;
    that value is how a redelivery can tell "already replied" from "never replied".
    """
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            """
            update public.whatsapp_webhook_events
            set status = %s,
                error_code = %s,
                response_message_id = coalesce(%s, response_message_id),
                processed_at = now()
            where message_id = %s and tenant_id = app.current_tenant_id()
            """,
            (status, error_code, response_message_id, message_id),
        )


def conversation_history(
    settings: Settings, tenant_id: str, customer_key: str
) -> list[dict[str, str]]:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            """
            select history from public.whatsapp_conversations
            where tenant_id = app.current_tenant_id() and customer_key = %s
            """,
            (customer_key,),
        )
        row = cursor.fetchone()
        return row[0] if row and isinstance(row[0], list) else []


def save_conversation(
    settings: Settings, tenant_id: str, customer_key: str, history: list[dict[str, str]]
) -> None:
    from psycopg.types.json import Jsonb  # noqa: PLC0415

    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            """
            insert into public.whatsapp_conversations
                (tenant_id, customer_key, history)
            values (app.current_tenant_id(), %s, %s)
            on conflict (tenant_id, customer_key) do update
            set history = excluded.history, updated_at = now()
            """,
            # Store the same number of turns the model receives (S2, D7): 12. Each turn is
            # already cut to 1,000 characters by the callers; the model's 6,000-character
            # total cap is applied when the history is read (BotResponseEngine._history).
            (customer_key, Jsonb(history[-MAX_HISTORY_TURNS:])),
        )


class VaultUnreadable(ServiceError):
    """The database holding the vault could not be read (not: a refused credential)."""


def _vault_business_token(
    settings: Settings, tenant_id: str, phone_number_id: str
) -> str | None:
    """The channel's vault ``business_token``, or None when the channel has no vault row.

    The contract from docs/CHANNEL_CREDENTIALS.md (0040), made kind-specific by 0054:

    * live row            -> its decrypted token;
    * revoked/expired row -> VaultError (refuse; NEVER fall back to the environment);
    * no row              -> None (the pre-existing environment-variable path).

    A database without migration 0054 has no accessor function; that is the same state
    as "no row", so channels keep working exactly as before the vault existed.
    """
    from . import credential_vault  # noqa: PLC0415 - keep import cost off the hot path

    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(
                "select id from public.tenant_channels "
                "where phone_number_id = %s and tenant_id = app.current_tenant_id()",
                (phone_number_id,),
            )
            found = cursor.fetchone()
            if found is None:
                return None
            channel_id = str(found[0])
            row = credential_vault.read_row(cursor, channel_id, "business_token")
    except Exception as error:  # noqa: BLE001
        if getattr(error, "sqlstate", None) == "42883":  # 0054 not applied
            return None
        raise VaultUnreadable("Sending is unavailable right now.", 503) from error
    if row is None:
        return None
    return credential_vault.decrypt(row, channel_id=channel_id, kind="business_token")


def access_token(
    settings: Settings,
    tenant_id: str,
    credentials_ref: str | None,
    phone_number_id: str | None = None,
) -> str:
    expected_ref = f"tenants/{tenant_id}/whatsapp"
    if credentials_ref is None and phone_number_id:
        # A channel recorded by hand (T1096) has no credentials_ref. It may send ONLY with a live
        # vault key for this exact channel of this tenant; a revoked or expired key raises
        # VaultError (409), and "no vault key" stays refused: the environment-variable path is
        # never opened to a channel without a reference.
        vaulted = _vault_business_token(settings, tenant_id, phone_number_id)
        if vaulted is not None:
            return vaulted
    if credentials_ref != expected_ref:
        raise ServiceError("WhatsApp credentials are not configured for this tenant.", 503)
    if phone_number_id:
        vaulted = _vault_business_token(settings, tenant_id, phone_number_id)
        if vaulted is not None:
            return vaulted
    token = os.environ.get(f"WHATSAPP_ACCESS_TOKEN_{tenant_id.replace('-', '_').upper()}", "")
    if not token:
        raise ServiceError("WhatsApp credentials are not configured for this tenant.", 503)
    return token


def _http_error_details(error: urllib.error.HTTPError) -> tuple[str | None, str | None]:
    """Meta's error code and text from an HTTPError body. Never raises, never logs secrets."""
    try:
        raw = error.read()
        parsed = json.loads(raw.decode() or "{}")
    except (ValueError, OSError, UnicodeDecodeError):
        return None, None
    payload = parsed.get("error") if isinstance(parsed, dict) else None
    if not isinstance(payload, dict):
        return None, None
    code = payload.get("code")
    code_text = None if code is None else str(code).strip()[:40] or None
    message = payload.get("message") or payload.get("title")
    if not isinstance(message, str) or not message.strip():
        return code_text, None
    return code_text, message.strip()[:PROVIDER_ERROR_TEXT_MAX].replace("\x00", "")


#: T1063: the action id given to a WhatsApp Flow completion (``nfm_reply``) event, and the
#: largest ``response_json`` kept (a legitimate form reply is far smaller).
FLOW_REPLY_ACTION_ID = "flow_reply"
FLOW_RESPONSE_MAX_CHARS = 4000


def build_flow_payload(
    *,
    recipient: str,
    body: str,
    flow_id: str,
    cta: str,
    screen: str,
    flow_token: str,
    header: str | None = None,
    footer: str | None = None,
) -> dict[str, Any]:
    """A WhatsApp Flow message that opens a published Flow on ``screen`` (static, no endpoint).

    ``flow_token`` is an opaque per-send value; it is never derived from tenant data. Meta's
    limits are applied: a 1024-character body and a 20-character call-to-action.
    """
    if not str(flow_id or "").strip() or not str(screen or "").strip():
        raise ValueError("A Flow message needs a flow id and a first screen.")
    if not str(cta or "").strip() or not str(body or "").strip():
        raise ValueError("A Flow message needs a body and a call-to-action.")
    interactive: dict[str, Any] = {
        "type": "flow",
        "body": {"text": body[:1024]},
        "action": {
            "name": "flow",
            "parameters": {
                "flow_message_version": "3",
                "flow_id": str(flow_id),
                "flow_cta": cta[:20],
                "flow_token": flow_token,
                "mode": "published",
                "flow_action": "navigate",
                "flow_action_payload": {"screen": screen},
            },
        },
    }
    interactive.update(_interactive_header(header, footer))
    return {
        "messaging_product": "whatsapp",
        "to": recipient,
        "type": "interactive",
        "interactive": interactive,
    }


def _interactive_header(header: str | None, footer: str | None,
                        image_url: str | None = None) -> dict[str, Any]:
    envelope: dict[str, Any] = {}
    if image_url:
        # Interactive reply-button messages accept an image header ({"type": "image",
        # "image": {"link": ...}}); it replaces a text header. Lists cannot carry one.
        # https://developers.facebook.com/docs/whatsapp/cloud-api/messages/interactive-reply-buttons-messages
        envelope["header"] = {"type": "image", "image": {"link": image_url}}
    elif header:
        envelope["header"] = {"type": "text", "text": header[:60]}
    if footer:
        envelope["footer"] = {"text": footer[:60]}
    return envelope


def build_button_payload(
    *,
    recipient: str,
    body: str,
    buttons: list[dict[str, str]],
    header: str | None = None,
    footer: str | None = None,
    reply_to_row_id: str | None = None,
    header_image_url: str | None = None,
) -> dict[str, Any]:
    """A native WhatsApp reply-button message with at most three buttons.

    ``header_image_url`` (an https link) puts a picture in the header instead of the text one.

    Meta's limits are enforced here: three buttons, a 20-character title, a 1024-character
    body and a 256-character id. Titles are truncated (display text); ids are never
    truncated, because a shortened id would route to the wrong action -- an oversized id
    is a programming error and raises instead.
    """
    if not 1 <= len(buttons) <= 3:
        raise ValueError("WhatsApp reply-button messages accept between 1 and 3 buttons.")
    actions: list[dict[str, Any]] = []
    for button in buttons:
        action_id = str(button.get("id") or "")
        title = str(button.get("title") or "")
        if not action_id or len(action_id) > ACTION_ID_MAX:
            raise ValueError("A reply-button id must be between 1 and 256 characters.")
        if not title.strip():
            raise ValueError("A reply-button title is required.")
        actions.append(
            {"type": "reply", "reply": {"id": action_id, "title": title[:20]}}
        )
    interactive: dict[str, Any] = {
        "type": "button",
        "body": {"text": body[:1024]},
        "action": {"buttons": actions},
    }
    if header_image_url is not None and not product_images.check_image_url(header_image_url):
        raise ValueError("A header image must be an https link.")
    interactive.update(_interactive_header(header, footer, header_image_url))
    payload: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "to": recipient,
        "type": "interactive",
        "interactive": interactive,
    }
    if reply_to_row_id:
        payload["biz_opaque_callback_data"] = reply_to_row_id
    return payload


def build_list_payload(
    *,
    recipient: str,
    body: str,
    button_text: str,
    sections: list[dict[str, Any]],
    header: str | None = None,
    footer: str | None = None,
    reply_to_row_id: str | None = None,
) -> dict[str, Any]:
    """A native WhatsApp list message: at most 10 rows across at most 10 sections.

    Row titles are 24 characters, descriptions 72, the action button 20. Row ids are
    routing keys and are never truncated; an oversized id raises.
    """
    if not sections:
        raise ValueError("A list message needs at least one section.")
    if len(sections) > 10:
        raise ValueError("WhatsApp list messages accept at most 10 sections.")
    cleaned: list[dict[str, Any]] = []
    total = 0
    for section in sections:
        rows: list[dict[str, Any]] = []
        for row in section.get("rows") or []:
            action_id = str(row.get("id") or "")
            title = str(row.get("title") or "")
            if not action_id or len(action_id) > ACTION_ID_MAX:
                raise ValueError("A list-row id must be between 1 and 256 characters.")
            if not title.strip():
                raise ValueError("A list-row title is required.")
            item: dict[str, Any] = {"id": action_id, "title": title[:24]}
            description = str(row.get("description") or "").strip()
            if description:
                item["description"] = description[:72]
            rows.append(item)
        total += len(rows)
        if rows:
            cleaned.append({"title": str(section.get("title") or "")[:24], "rows": rows})
    if not 1 <= total <= 10:
        raise ValueError("WhatsApp list messages accept between 1 and 10 rows in total.")
    interactive: dict[str, Any] = {
        "type": "list",
        "body": {"text": body[:1024]},
        "action": {"button": button_text[:20], "sections": cleaned},
    }
    interactive.update(_interactive_header(header, footer))
    payload: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "to": recipient,
        "type": "interactive",
        "interactive": interactive,
    }
    if reply_to_row_id:
        payload["biz_opaque_callback_data"] = reply_to_row_id
    return payload


def _open_json(request: urllib.request.Request) -> dict[str, Any]:
    """Perform one provider request, translating failures into WhatsAppSendError."""
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        code, provider_message = _http_error_details(error)
        raise WhatsAppSendError(
            "WhatsApp message delivery failed.",
            502,
            provider_code=code,
            provider_message=provider_message,
            http_status=error.code,
            # A 4xx is a definite rejection. A 5xx or 408 may have been accepted before
            # the failure, so it is ambiguous and must not be retried automatically.
            ambiguous=error.code >= 500 or error.code == 408,
        ) from error
    except (urllib.error.URLError, TimeoutError) as error:
        raise WhatsAppSendError(
            "WhatsApp message delivery failed.",
            502,
            provider_message=type(error).__name__,
            ambiguous=True,
        ) from error
    except OSError as error:
        # Connection reset / broken pipe after the request may have reached Meta.
        raise WhatsAppSendError(
            "WhatsApp message delivery failed.",
            502,
            provider_message=type(error).__name__,
            ambiguous=True,
        ) from error
    except ValueError as error:
        raise WhatsAppSendError(
            "WhatsApp message delivery failed.", 502, ambiguous=True
        ) from error


def require_sendable_channel(settings: Settings, tenant_id: str, phone_number_id: str) -> None:
    """Refuse any outbound call unless the channel AND its tenant are active.

    ``app.resolve_whatsapp_channel`` (0028) returns a row only for an active WhatsApp
    channel of an active tenant, so a suspended, inactive or draft tenant (or a disabled
    channel, or a phone number id that belongs to another tenant) can never send. This is
    the single choke point shared by every outbound shape (text, buttons, list, media,
    document), whichever route or service triggered it.
    """
    try:
        channel = resolve_channel(settings, phone_number_id)
    except Exception as error:  # noqa: BLE001 - fail closed when the database is unreachable
        raise ServiceError("Sending is unavailable right now.", 503) from error
    if channel is None or str(channel["tenant_id"]) != str(tenant_id):
        raise ServiceError(
            "This business's WhatsApp channel is not active, so nothing was sent.", 409
        )
    # WhatsApp coexistence (T1043): Meta reported (account_update) that the Business-app link was
    # removed. Nothing is sent on that number until ACCOUNT_RECONNECTED clears the state.
    try:
        from . import coexistence  # noqa: PLC0415 - avoids an import cycle at module load

        disconnected = coexistence.is_disconnected(settings, tenant_id, phone_number_id)
    except Exception as error:  # noqa: BLE001 - fail closed, like the check above
        raise ServiceError("Sending is unavailable right now.", 503) from error
    if disconnected:
        raise ServiceError(
            "This WhatsApp number was disconnected from the WhatsApp Business app link, so "
            "nothing was sent. Reconnect it on the WhatsApp page.", 409
        )


def _channel_already_verified(
    channel: dict[str, Any] | None, tenant_id: str, phone_number_id: str
) -> bool:
    """True for a channel row ``resolve_channel`` returned earlier in this same request.

    Only the database-unavailable fallback (S1) passes one: that row already proved the
    channel and tenant active, and re-resolving it would need the database that has just
    failed. Every other caller passes nothing and keeps the per-send check.
    """
    if not isinstance(channel, dict):
        return False
    return str(channel.get("tenant_id")) == str(tenant_id) and str(
        channel.get("phone_number_id") or ""
    ) == str(phone_number_id)


def _post_message(
    settings: Settings,
    *,
    phone_number_id: str,
    tenant_id: str,
    credentials_ref: str | None,
    payload: dict[str, Any],
    verified_channel: dict[str, Any] | None = None,
) -> str:
    """POST one message payload to Meta and return the wamid.

    All outbound shapes (text, reply buttons, list, document) share this path so the
    gate, the credential lookup and the provider-error translation cannot drift apart.
    """
    if not settings.whatsapp_send_enabled:
        raise ServiceError("WhatsApp sending is disabled in this environment.", 503)
    already_verified = _channel_already_verified(verified_channel, tenant_id, phone_number_id)
    if not already_verified:
        require_sendable_channel(settings, tenant_id, phone_number_id)
    try:
        token = access_token(settings, tenant_id, credentials_ref, phone_number_id)
    except VaultUnreadable:
        # Only the database-unavailable fallback (S1, ``verified_channel``) may continue
        # without the vault, and only because the database itself could not be read: it then
        # keeps the pre-vault environment path. A revoked or expired vault credential is a
        # VaultError, never caught here, so it is refused on every path.
        if not already_verified:
            raise
        token = access_token(settings, tenant_id, credentials_ref, None)
    outbound = urllib.request.Request(
        f"https://graph.facebook.com/{settings.whatsapp_graph_api_version}/"
        f"{phone_number_id}/messages",
        data=json.dumps(_addressed(payload)).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        response_body = _open_json(outbound)
    except Exception as error:
        if getattr(error, "ambiguous", False):
            # The provider may have delivered it: count it as sent for this request.
            _sent_in_request.set(_sent_in_request.get() + 1)
        raise
    _sent_in_request.set(_sent_in_request.get() + 1)
    messages = response_body.get("messages") if isinstance(response_body, dict) else None
    message_id = messages[0].get("id") if isinstance(messages, list) and messages else None
    if not isinstance(message_id, str):
        raise WhatsAppSendError(
            "WhatsApp returned an invalid message response.", 502, ambiguous=True
        )
    return message_id



_MD_BOLD_RE = re.compile(r"\*\*(?=\S)([^\n]*?\S)\*\*")


def markdown_to_whatsapp(text: str) -> str:
    """AI replies sometimes carry Markdown bold. WhatsApp bold is a single ``*x*``: ``**x**`` becomes
    ``*x*`` and any stray ``**`` is dropped. Nothing else is touched."""
    value = _MD_BOLD_RE.sub(r"*\1*", str(text or ""))
    return value.replace("**", "")


def send_text(
    settings: Settings,
    *,
    phone_number_id: str,
    tenant_id: str,
    credentials_ref: str | None,
    recipient: str,
    text: str,
    reply_to_row_id: str | None = None,
    verified_channel: dict[str, Any] | None = None,
) -> str:
    """Send one free-form text message and return its wamid.

    ``reply_to_row_id`` is omitted by every existing caller, so the request body for a
    plain text reply is byte-for-byte what it was before this parameter existed. When it
    is supplied, Meta echoes it back on the status webhook, which is how an outbound row
    can be reconciled even if this call's response was lost.

    It is deliberately unused today. Meta's status-webhook reference documents the field
    as present only when the message was sent with it, but the request-side schema could
    not be confirmed for this Graph version, and a real send has not been made. See
    docs/OUTBOUND_DELIVERY.md before wiring it up.
    """
    payload: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "to": recipient,
        "type": "text",
        "text": {"body": text[:4096]},
    }
    if reply_to_row_id:
        payload["biz_opaque_callback_data"] = reply_to_row_id
    return _post_message(
        settings,
        phone_number_id=phone_number_id,
        tenant_id=tenant_id,
        credentials_ref=credentials_ref,
        payload=payload,
        verified_channel=verified_channel,
    )


def send_image(
    settings: Settings,
    *,
    phone_number_id: str,
    tenant_id: str,
    credentials_ref: str | None,
    recipient: str,
    image_url: str,
    caption: str,
) -> str:
    """Send one image message (an https link Meta fetches) with a caption; returns the wamid.

    https://developers.facebook.com/docs/whatsapp/cloud-api/messages/image-messages
    """
    if not product_images.check_image_url(image_url):
        raise ValueError("An image must be an https link.")
    return _post_message(
        settings,
        phone_number_id=phone_number_id,
        tenant_id=tenant_id,
        credentials_ref=credentials_ref,
        payload={"messaging_product": "whatsapp", "to": recipient, "type": "image",
                 "image": {"link": image_url, "caption": caption[:1024]}},
    )


def build_template_payload(
    *, recipient: str, name: str, language: str, header_text: str | None, body_text: str,
    values: dict[str, str], header_image_url: str | None = None,
    cards: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """A named-parameter template message (Cloud API ``type: template``).

    ``header_image_url`` adds an image header parameter ({"type": "image", "image": {"link"}});
    ``cards`` (a carousel template's cards, each with ``image_url``, ``body_text`` and
    ``buttons``) adds the ``carousel`` component with one entry per card.

    Checked against Meta's "Media card carousel templates" send guide on 21 Dec 2026 (v27.0):
    each card has an integer ``card_index``, a ``header`` image parameter, a ``body`` only when it
    has variables, and one ``button`` component per quick reply (``sub_type`` quick_reply, string
    ``index``, ``payload`` parameter). A URL button without a variable needs no parameter.
    Difference: the guide shows the card image as ``image.id`` (a media id from the phone
    number's media endpoint); the general Cloud API media object also accepts ``link``, which is
    what is sent here.
    """
    placeholder = re.compile(r"\{\{\s*([a-z][a-z0-9_]*)\s*\}\}")
    components: list[dict[str, Any]] = []
    for kind, text in (("header", header_text), ("body", body_text)):
        names = list(dict.fromkeys(placeholder.findall(text or "")))
        if names:
            components.append({"type": kind, "parameters": [
                {"type": "text", "parameter_name": n, "text": values[n]} for n in names]})
    if header_image_url:
        if not product_images.check_image_url(header_image_url):
            raise ValueError("A header image must be an https link.")
        components.insert(0, {"type": "header", "parameters": [
            {"type": "image", "image": {"link": header_image_url}}]})
    if cards:
        entries = []
        for index, card in enumerate(cards):
            parts: list[dict[str, Any]] = [{"type": "header", "parameters": [
                {"type": "image", "image": {"link": card["image_url"]}}]}]
            card_names = list(dict.fromkeys(placeholder.findall(card.get("body_text") or "")))
            if card_names:
                parts.append({"type": "body", "parameters": [
                    {"type": "text", "parameter_name": n, "text": values[n]} for n in card_names]})
            for button_index, button in enumerate(card.get("buttons") or []):
                if button.get("type") == "URL":
                    continue  # a fixed link has no per-send parameter
                parts.append({"type": "button", "sub_type": "quick_reply", "index": str(button_index),
                              "parameters": [{"type": "payload", "payload": button["payload"]}]})
            entries.append({"card_index": index, "components": parts})
        components.append({"type": "carousel", "cards": entries})
    template: dict[str, Any] = {"name": name, "language": {"code": language}}
    if components:
        template["components"] = components
    return {"messaging_product": "whatsapp", "to": recipient, "type": "template",
            "template": template}


def send_template(
    settings: Settings,
    *,
    phone_number_id: str,
    tenant_id: str,
    credentials_ref: str | None,
    recipient: str,
    template: dict[str, Any],
    values: dict[str, str],
    header_image_url: str | None = None,
) -> str:
    """Send one approved template message and return its wamid (same gate as all sends).

    An image-header template sends ``header_image_url`` or, by default, its example image; a
    carousel sends its cards (their quick-reply payloads are built here from each button's kind).
    A plain template is sent exactly as before.
    """
    image = None
    if str(template.get("header_format") or "").upper() == "IMAGE":
        image = header_image_url or template.get("header_image_url")
    cards = None
    if template.get("template_type") == "carousel":
        from . import message_templates  # noqa: PLC0415 - avoid an import cycle at module load

        cards = []
        for card in message_templates.cards_of(template):
            buttons = []
            for button in card.get("buttons") or []:
                payload = (None if button.get("type") == "URL"
                           else message_templates.card_button_payload(button, card))
                buttons.append({**button, "payload": payload})
            cards.append({**card, "buttons": buttons})
    return _post_message(
        settings,
        phone_number_id=phone_number_id,
        tenant_id=tenant_id,
        credentials_ref=credentials_ref,
        payload=build_template_payload(
            recipient=recipient, name=template["name"], language=template["language"],
            header_text=template.get("header_text"), body_text=template["body_text"],
            values=values, header_image_url=image, cards=cards,
        ),
    )


def send_buttons(
    settings: Settings,
    *,
    phone_number_id: str,
    tenant_id: str,
    credentials_ref: str | None,
    recipient: str,
    body: str,
    buttons: list[dict[str, str]],
    header: str | None = None,
    footer: str | None = None,
    header_image_url: str | None = None,
) -> str:
    """Send a native reply-button message (max 3 buttons) and return its wamid."""
    return _post_message(
        settings,
        phone_number_id=phone_number_id,
        tenant_id=tenant_id,
        credentials_ref=credentials_ref,
        payload=build_button_payload(
            recipient=recipient,
            body=body,
            buttons=buttons,
            header=header,
            footer=footer,
            header_image_url=header_image_url,
        ),
    )


def send_list(
    settings: Settings,
    *,
    phone_number_id: str,
    tenant_id: str,
    credentials_ref: str | None,
    recipient: str,
    body: str,
    button_text: str,
    sections: list[dict[str, Any]],
    header: str | None = None,
    footer: str | None = None,
) -> str:
    """Send a native list message (max 10 rows) and return its wamid."""
    return _post_message(
        settings,
        phone_number_id=phone_number_id,
        tenant_id=tenant_id,
        credentials_ref=credentials_ref,
        payload=build_list_payload(
            recipient=recipient,
            body=body,
            button_text=button_text,
            sections=sections,
            header=header,
            footer=footer,
        ),
    )


# ---------------------------------------------------------------------------------------------
# Catalogue messages and cart orders (T1055). Shapes per Meta's WhatsApp Cloud API "Sell products
# and services" guides (interactive types ``product``, ``product_list``, ``catalog_message``; the
# inbound ``order`` message). Checked against developers.facebook.com on 22 Dec 2026: the
# ``catalog_message`` and ``product_list`` messages (text header required, up to 30 products in
# total) and the order webhook (messages[].type == "order", order.product_items with
# product_retailer_id, quantity, item_price, currency). NOT yet confirmed: the single ``product``
# interactive message page, and the 10-section / 24-character section-title limits (kept
# cautiously). A send failure falls back to today's text messages. Nothing here is sent unless the
# tenant has linked a catalogue and turned sending on.
# ---------------------------------------------------------------------------------------------
MPM_MAX_ITEMS = 30
MPM_MAX_SECTIONS = 10
CATALOG_ID_RE = re.compile(r"^[0-9]{1,32}$")
RETAILER_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,100}$")
ORDER_MAX_LINES = 60


def _commerce_payload(recipient: str, interactive: dict[str, Any],
                      reply_to_row_id: str | None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "messaging_product": "whatsapp", "to": recipient, "type": "interactive",
        "interactive": interactive,
    }
    if reply_to_row_id:
        payload["biz_opaque_callback_data"] = reply_to_row_id
    return payload


def _require_retailer(value: Any) -> str:
    text = str(value or "")
    if not RETAILER_ID_RE.fullmatch(text):
        raise ValueError("A retailer id is not valid.")
    return text


def build_single_product_payload(*, recipient: str, catalog_id: str, retailer_id: str,
                                 body: str | None = None, footer: str | None = None,
                                 reply_to_row_id: str | None = None) -> dict[str, Any]:
    """Single-product message (interactive ``product``)."""
    if not CATALOG_ID_RE.fullmatch(str(catalog_id or "")):
        raise ValueError("The catalogue id is not valid.")
    interactive: dict[str, Any] = {
        "type": "product",
        "action": {"catalog_id": catalog_id, "product_retailer_id": _require_retailer(retailer_id)},
    }
    if body and body.strip():
        interactive["body"] = {"text": body.strip()[:1024]}
    if footer and footer.strip():
        interactive["footer"] = {"text": footer.strip()[:60]}
    return _commerce_payload(recipient, interactive, reply_to_row_id)


def build_multi_product_payload(*, recipient: str, catalog_id: str, header: str, body: str,
                                sections: list[dict[str, Any]], footer: str | None = None,
                                reply_to_row_id: str | None = None) -> dict[str, Any]:
    """Multi-product message (interactive ``product_list``): at most 30 items over at most 10
    sections; a header, a body and a title on every section are required by Meta."""
    if not CATALOG_ID_RE.fullmatch(str(catalog_id or "")):
        raise ValueError("The catalogue id is not valid.")
    if not (header or "").strip() or not (body or "").strip():
        raise ValueError("A multi-product message needs a header and a body.")
    if not sections or len(sections) > MPM_MAX_SECTIONS:
        raise ValueError("A multi-product message takes between 1 and 10 sections.")
    cleaned: list[dict[str, Any]] = []
    total = 0
    for section in sections:
        title = str(section.get("title") or "").strip()
        ids = [_require_retailer(i) for i in section.get("retailer_ids") or []]
        if not title:
            raise ValueError("Every section needs a title.")
        if not ids:
            continue
        total += len(ids)
        cleaned.append({"title": title[:24],
                        "product_items": [{"product_retailer_id": i} for i in ids]})
    if not cleaned or total > MPM_MAX_ITEMS:
        raise ValueError("A multi-product message takes between 1 and 30 products.")
    interactive: dict[str, Any] = {
        "type": "product_list",
        "header": {"type": "text", "text": header.strip()[:60]},
        "body": {"text": body.strip()[:1024]},
        "action": {"catalog_id": catalog_id, "sections": cleaned},
    }
    if footer and footer.strip():
        interactive["footer"] = {"text": footer.strip()[:60]}
    return _commerce_payload(recipient, interactive, reply_to_row_id)


def build_catalog_message_payload(*, recipient: str, body: str,
                                  thumbnail_retailer_id: str | None = None,
                                  footer: str | None = None,
                                  reply_to_row_id: str | None = None) -> dict[str, Any]:
    """Catalogue message (interactive ``catalog_message``): opens the whole catalogue."""
    if not (body or "").strip():
        raise ValueError("A catalogue message needs a body.")
    action: dict[str, Any] = {"name": "catalog_message"}
    if thumbnail_retailer_id:
        action["parameters"] = {"thumbnail_product_retailer_id": _require_retailer(thumbnail_retailer_id)}
    interactive: dict[str, Any] = {"type": "catalog_message", "body": {"text": body.strip()[:1024]},
                                   "action": action}
    if footer and footer.strip():
        interactive["footer"] = {"text": footer.strip()[:60]}
    return _commerce_payload(recipient, interactive, reply_to_row_id)


def _send_commerce(settings: Settings, *, phone_number_id: str, tenant_id: str,
                   credentials_ref: str | None, payload: dict[str, Any]) -> str:
    return _post_message(settings, phone_number_id=phone_number_id, tenant_id=tenant_id,
                         credentials_ref=credentials_ref, payload=payload)


def send_single_product(settings: Settings, *, phone_number_id: str, tenant_id: str,
                        credentials_ref: str | None, **fields: Any) -> str:
    return _send_commerce(settings, phone_number_id=phone_number_id, tenant_id=tenant_id,
                          credentials_ref=credentials_ref,
                          payload=build_single_product_payload(**fields))


def send_multi_product(settings: Settings, *, phone_number_id: str, tenant_id: str,
                       credentials_ref: str | None, **fields: Any) -> str:
    return _send_commerce(settings, phone_number_id=phone_number_id, tenant_id=tenant_id,
                          credentials_ref=credentials_ref,
                          payload=build_multi_product_payload(**fields))


def send_catalog_message(settings: Settings, *, phone_number_id: str, tenant_id: str,
                         credentials_ref: str | None, **fields: Any) -> str:
    return _send_commerce(settings, phone_number_id=phone_number_id, tenant_id=tenant_id,
                          credentials_ref=credentials_ref,
                          payload=build_catalog_message_payload(**fields))


def parse_order_events(payload: Any) -> list[dict[str, Any]]:
    """Every WhatsApp cart order (``messages[].type == "order"``) in a webhook, in order. Never raises.

    Each event: phone_number_id, message_id, customer_key, catalog_id, note and ``items`` (retailer
    id + quantity only). The cart's own prices are deliberately dropped: Samma recomputes every price
    from its catalogue and never trusts what the cart says.
    """
    events: list[dict[str, Any]] = []
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        return events
    for entry in payload.get("entry") or []:
        for change in (entry.get("changes") or []) if isinstance(entry, dict) else []:
            value = change.get("value") if isinstance(change, dict) else None
            if not isinstance(value, dict):
                continue
            metadata = value.get("metadata")
            messages = value.get("messages")
            if not isinstance(metadata, dict) or not isinstance(messages, list):
                continue
            phone_number_id = metadata.get("phone_number_id")
            if not isinstance(phone_number_id, str) or not PHONE_ID_RE.fullmatch(phone_number_id):
                continue
            for message in messages:
                if not isinstance(message, dict) or message.get("type") != "order":
                    continue
                message_id = message.get("id")
                sender = _sender_key(message)
                order = message.get("order")
                if not (isinstance(message_id, str) and MESSAGE_ID_RE.fullmatch(message_id)
                        and sender is not None and isinstance(order, dict)):
                    continue
                catalog_id = str(order.get("catalog_id") or "")
                if not CATALOG_ID_RE.fullmatch(catalog_id):
                    continue
                items: list[dict[str, Any]] = []
                for raw in order.get("product_items") or []:
                    if not isinstance(raw, dict):
                        continue
                    retailer = raw.get("product_retailer_id")
                    try:
                        quantity = int(raw.get("quantity"))
                    except (TypeError, ValueError):
                        quantity = 0
                    items.append({
                        "retailer_id": retailer if isinstance(retailer, str) else "",
                        "quantity": quantity,
                    })
                note = order.get("text")
                # ``from`` / ``wa_id`` may be omitted by Meta: the key above is BSUID aware, and the
                # verified phone <-> BSUID pair is read exactly as for ordinary messages.
                link = _link_evidence(message, value.get("contacts"))
                events.append({
                    "phone_number_id": phone_number_id, "message_id": message_id,
                    "customer_key": sender, "catalog_id": catalog_id,
                    "note": note[:500] if isinstance(note, str) else "",
                    "items": items[:ORDER_MAX_LINES],
                    "profile_name": _profile_name(value.get("contacts"), sender),
                    **({"link": link} if link else {}),
                })
    return events

def send_flow(
    settings: Settings,
    *,
    phone_number_id: str,
    tenant_id: str,
    credentials_ref: str | None,
    recipient: str,
    body: str,
    flow_id: str,
    cta: str,
    screen: str,
    flow_token: str,
    header: str | None = None,
    footer: str | None = None,
) -> str:
    """Send a published WhatsApp Flow message and return its wamid."""
    return _post_message(
        settings,
        phone_number_id=phone_number_id,
        tenant_id=tenant_id,
        credentials_ref=credentials_ref,
        payload=build_flow_payload(
            recipient=recipient,
            body=body,
            flow_id=flow_id,
            cta=cta,
            screen=screen,
            flow_token=flow_token,
            header=header,
            footer=footer,
        ),
    )


def safe_document_filename(value: Any, *, default: str = "quotation.pdf") -> str:
    """A provider-safe filename: no paths, no control characters, bounded length."""
    name = os.path.basename(str(value or "").replace("\\", "/"))
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return name[:100] or default


def _multipart(
    fields: dict[str, str],
    *,
    file_field: str,
    filename: str,
    mime_type: str,
    content: bytes,
) -> tuple[bytes, str]:
    boundary = f"----saaswhatsapp{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode()
        )
    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; '
            f'filename="{filename}"\r\n'
            f"Content-Type: {mime_type}\r\n\r\n"
        ).encode()
        + content
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def upload_media(
    settings: Settings,
    *,
    phone_number_id: str,
    tenant_id: str,
    credentials_ref: str | None,
    filename: str,
    mime_type: str,
    content: bytes,
) -> str:
    """Upload one document to Meta and return its media id.

    The upload is idempotent from our side (a fresh media object each time) but the
    *send* that follows is not, so callers must claim a delivery row before calling
    this and never retry an ambiguous outcome.
    """
    if not settings.whatsapp_send_enabled:
        raise ServiceError("WhatsApp sending is disabled in this environment.", 503)
    if not content:
        raise ServiceError("The document is empty.", 400)
    require_sendable_channel(settings, tenant_id, phone_number_id)
    token = access_token(settings, tenant_id, credentials_ref, phone_number_id)
    body, content_type = _multipart(
        {"messaging_product": "whatsapp", "type": mime_type},
        file_field="file",
        filename=safe_document_filename(filename),
        mime_type=mime_type,
        content=content,
    )
    request = urllib.request.Request(
        f"https://graph.facebook.com/{settings.whatsapp_graph_api_version}/"
        f"{phone_number_id}/media",
        data=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": content_type},
        method="POST",
    )
    response_body = _open_json(request)
    media_id = response_body.get("id") if isinstance(response_body, dict) else None
    if not isinstance(media_id, str) or not media_id:
        raise WhatsAppSendError(
            "WhatsApp returned an invalid media response.", 502, ambiguous=True
        )
    return media_id


def send_document(
    settings: Settings,
    *,
    phone_number_id: str,
    tenant_id: str,
    credentials_ref: str | None,
    recipient: str,
    media_id: str,
    filename: str,
    caption: str | None = None,
) -> str:
    """Send an uploaded document and return its wamid."""
    if not isinstance(media_id, str) or not media_id.strip():
        raise ServiceError("A document media id is required.", 400)
    document: dict[str, Any] = {
        "id": media_id.strip(),
        "filename": safe_document_filename(filename),
    }
    if caption:
        document["caption"] = str(caption)[:1024]
    payload: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "to": recipient,
        "type": "document",
        "document": document,
    }
    return _post_message(
        settings,
        phone_number_id=phone_number_id,
        tenant_id=tenant_id,
        credentials_ref=credentials_ref,
        payload=payload,
    )
