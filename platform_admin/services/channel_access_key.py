"""Save the WhatsApp access key for a channel that a platform administrator added by hand (T1096).

A number on the business that owns our Meta app cannot use Embedded Signup, so it is recorded
by hand (``channels.connect_channel``). Nothing then stored a business token for it, and
``channel_activation.evaluate`` refuses a channel without one. This module is that missing step.

Order of work (every step before the last one stores nothing):

1. the channel belongs to the tenant in the URL (404 otherwise) and is pending or disabled;
2. the last 4 digits of the recorded business number are confirmed;
3. the credential vault has a configured key (never a plain-text fallback);
4. the submitted key is used for two READ-ONLY Meta calls: the number's status and the app
   subscription of the recorded WhatsApp account. Meta refusing the key, or the key not seeing
   this number, stops here;
5. the key is encrypted (``credential_vault.encrypt``) and stored through
   ``app.platform_store_credential`` (0040), which is platform-admin only, derives the tenant
   from the channel, revokes the previous key of the kind and writes its own audit row.

Where the key passes (and nowhere else): the submitted form field -> this module's ``access_key``
argument -> the ``Authorization`` header of the two Meta reads (``meta_graph.transport``) ->
``credential_vault.encrypt`` -> the ciphertext sent to the database. It is never put in a flash
message, an exception message, a log line, an audit row, a URL or a rendered page; Meta's own
error text is never repeated to the user (only fixed sentences chosen from Meta's error code).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any

from saas import platform
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import channel_activation, credential_vault, meta_graph
from . import validation as v

KIND = "business_token"
SAVABLE_FROM = channel_activation.ACTIVATABLE_FROM  # pending / disabled
# What a Meta access token looks like; anything else is refused without being echoed.
_KEY_SHAPE = re.compile(r"[A-Za-z0-9_\-.|~+/=]{10,4096}")
# Meta error codes meaning "this credential itself is not accepted".
_REFUSED_CODES = frozenset({190, 102, 463, 467})
_PAYMENT_ERROR_CODE = channel_activation.PAYMENT_ERROR_CODE  # Meta answered; billing only

_log = logging.getLogger("platform_admin.channel_access_key")


def _clean_key(value: Any) -> str:
    key = value.strip() if isinstance(value, str) else ""
    if not key:
        raise v.ServiceError("Paste the access key.", 400)
    if not _KEY_SHAPE.fullmatch(key):
        # Say nothing about the content: it must not be echoed back in any form.
        raise v.ServiceError("That does not look like a Meta access key. Copy it again, whole, "
                             "with no spaces. Nothing was saved.", 400)
    return key


def _read_meta(call: Any, what: str) -> Any:
    """Run one read-only Meta call; turn any failure into a fixed, key-free sentence."""
    try:
        return call()
    except meta_graph.MetaGraphError as error:
        if error.meta_code == _PAYMENT_ERROR_CODE:
            return None  # Meta accepted the key and answered; only billing is unresolved
        if error.ambiguous or error.meta_code is None:
            raise v.ServiceError("Meta could not be reached in time, so the key was not checked. "
                                 "Nothing was saved. Try again in a minute.", 504) from None
        if error.meta_code in _REFUSED_CODES:
            raise v.ServiceError("Meta refused this access key (it is wrong, expired or revoked). "
                                 "Nothing was saved.", 400) from None
        raise v.ServiceError(f"This access key cannot see {what} at Meta, so it cannot be used "
                             "for this number. Nothing was saved.", 400) from None
    except v.ServiceError:
        raise
    except Exception:  # noqa: BLE001 - never let a library message (which may quote a URL) out
        _log.warning("meta read for an access key failed unexpectedly")
        raise v.ServiceError("Meta could not be checked, so the key was not saved.", 502) from None


def _verify_with_meta(settings: Settings, key: str, channel: dict[str, Any]) -> None:
    version = settings.whatsapp_graph_api_version
    details = _read_meta(
        lambda: meta_graph.phone_number_status(version, key, channel["phone_number_id"]),
        "this WhatsApp number")
    if isinstance(details, dict):
        returned_id = str(details.get("id") or "")
        if returned_id and returned_id != str(channel["phone_number_id"]):
            raise v.ServiceError("Meta answered for a different phone number than the one recorded "
                                 "here. Nothing was saved.", 400)
        shown = channel_activation.last4(details.get("display_phone_number"))
        if shown and shown != channel_activation.last4(channel["display_phone_number"]):
            raise v.ServiceError("Meta reports a different business number than the one recorded "
                                 "here. Nothing was saved.", 400)
    _read_meta(
        lambda: meta_graph.subscribed_apps(version, key, channel["waba_id"]),
        "the recorded WhatsApp account")


def save_access_key(settings: Settings, admin_id: str, tenant_id: str, channel_id: str,
                    access_key: Any, confirm_last4: Any) -> None:
    """Verify the key against Meta (read-only) and store it encrypted. Raises ServiceError."""
    channel_id = v.uuid_value(channel_id, "Channel")
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        channel = channel_activation._channel_row(cursor, channel_id)  # noqa: SLF001
    if channel is None:
        raise v.ServiceError("Channel not found.", 404)
    if channel["status"] not in SAVABLE_FROM:
        raise v.ServiceError(f"The channel is {channel['status']}. An access key can only be saved "
                             "for a pending or disabled channel.", 409)
    expected = channel_activation.last4(channel["display_phone_number"])
    if len(expected) != 4:
        raise v.ServiceError("No business number is recorded for this channel; record it first.", 409)
    if (confirm_last4 if isinstance(confirm_last4, str) else "").strip() != expected:
        raise v.ServiceError("The last 4 digits do not match this channel's business number.", 400)
    key = _clean_key(access_key)
    try:
        credential_vault.keyring()
    except credential_vault.VaultError:
        raise v.ServiceError("This server has no credential encryption key configured, so an access "
                             "key cannot be stored safely. Nothing was saved.", 503) from None
    if not channel["waba_id"]:
        raise v.ServiceError("Record the WhatsApp account (WABA) ID on this channel first; the key "
                             "is checked against it.", 409)

    _verify_with_meta(settings, key, channel)

    try:
        sealed = credential_vault.encrypt(key, channel_id=channel_id, kind=KIND)
        with platform.platform_transaction(admin_id, settings.platform_database_url) as cursor:
            cursor.execute(
                "select app.platform_store_credential(%s, %s, %s, %s, %s, %s, %s, null)",
                (channel_id, KIND, sealed.ciphertext, sealed.nonce, credential_vault.ALGORITHM,
                 sealed.key_ref, sealed.fingerprint),
            )
    except v.ServiceError:
        raise
    except Exception as error:  # noqa: BLE001
        friendly = v.translate_db_error(error)
        if friendly is not None:
            raise friendly from None
        _log.warning("storing a channel access key failed (%s)", type(error).__name__)
        raise v.ServiceError("The key could not be saved. Nothing was changed.", 500) from None


def key_status(settings: Settings, tenant_id: str, channel_id: str) -> dict[str, Any]:
    """What the page may show about a channel's key: never the key, only state and date.

    ``{"vault_configured": bool, "state": "none"|"saved"|"revoked"|"expired", "saved_on": date|None}``
    """
    state, saved_on = "none", None
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            row = credential_vault.read_row(cursor, channel_id, KIND)
            if row is not None:
                expires_at = row["expires_at"]
                if row["revoked_at"] is not None:
                    state = "revoked"
                elif expires_at is not None and expires_at <= datetime.now(timezone.utc):
                    state = "expired"
                else:
                    state = "saved"
                cursor.execute(
                    "select max(created_at) from public.audit_log "
                    "where tenant_id = app.current_tenant_id() and action = 'credential.stored' "
                    "and entity_type = 'channel_credential' and metadata->>'channel_id' = %s "
                    "and metadata->>'kind' = %s",
                    (channel_id, KIND),
                )
                found = cursor.fetchone()
                saved_on = found[0].date() if found and found[0] else None
    except Exception:  # noqa: BLE001 - the page must still render; state is just unknown
        state, saved_on = "none", None
    return {"vault_configured": credential_vault.is_configured(), "state": state,
            "saved_on": saved_on}
