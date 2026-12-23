"""Application half of the per-channel credential vault (migration 0040, 0054).

The database stores only AES-256-GCM ciphertext; the key lives in the server environment
and never reaches PostgreSQL (docs/CHANNEL_CREDENTIALS.md).

* ``CHANNEL_CREDENTIAL_KEYS``: JSON object ``{"<key_ref>": "<base64 32-byte key>"}``.
* ``CHANNEL_CREDENTIAL_ACTIVE_KEY_REF``: which key new writes use; optional with one key.

Every ciphertext is bound to its channel and kind through GCM associated data, so a row
copied onto another channel or relabelled as another kind fails to decrypt instead of
yielding a usable token.

Nothing in this module logs, returns or formats a plaintext secret except
:func:`decrypt`, whose only callers hand the value straight to an HTTP Authorization
header or to Meta's register call.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from .validation import ServiceError

ALGORITHM = "aes-256-gcm"
KINDS = ("business_token", "system_user_token", "registration_pin", "catalogue_token")
_KEY_REF_OK = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-")


class VaultError(ServiceError):
    """A vault problem the caller must not paper over (never falls back to the env)."""


@dataclass(frozen=True)
class Sealed:
    ciphertext: bytes
    nonce: bytes
    key_ref: str
    fingerprint: str


def _valid_key_ref(value: str) -> bool:
    return 1 <= len(value) <= 64 and all(ch in _KEY_REF_OK for ch in value)


def keyring(environ: Mapping[str, str] | None = None) -> tuple[dict[str, bytes], str]:
    """Parse the keyring. Raises VaultError when it is absent or malformed."""
    env = os.environ if environ is None else environ
    raw = (env.get("CHANNEL_CREDENTIAL_KEYS") or "").strip()
    if not raw:
        raise VaultError("The credential keyring is not configured on this server.", 503)
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise VaultError("The credential keyring is not valid JSON.", 503) from None
    if not isinstance(parsed, dict) or not parsed:
        raise VaultError("The credential keyring must be a non-empty JSON object.", 503)
    keys: dict[str, bytes] = {}
    for ref, encoded in parsed.items():
        if not isinstance(ref, str) or not _valid_key_ref(ref) or not isinstance(encoded, str):
            raise VaultError("The credential keyring has an invalid entry.", 503)
        try:
            key = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise VaultError("A credential key is not valid base64.", 503) from None
        if len(key) != 32:
            raise VaultError("Every credential key must be exactly 32 bytes.", 503)
        keys[ref] = key
    active = (env.get("CHANNEL_CREDENTIAL_ACTIVE_KEY_REF") or "").strip()
    if not active:
        if len(keys) != 1:
            raise VaultError(
                "CHANNEL_CREDENTIAL_ACTIVE_KEY_REF is required when several keys are configured.",
                503,
            )
        active = next(iter(keys))
    if active not in keys:
        raise VaultError("CHANNEL_CREDENTIAL_ACTIVE_KEY_REF names an unknown key.", 503)
    return keys, active


def is_configured(environ: Mapping[str, str] | None = None) -> bool:
    try:
        keyring(environ)
    except VaultError:
        return False
    return True


def _aad(channel_id: str, kind: str) -> bytes:
    return f"saas-channel-credential:v1:{channel_id}:{kind}".encode()


def fingerprint(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def encrypt(secret: str, *, channel_id: str, kind: str,
            environ: Mapping[str, str] | None = None) -> Sealed:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: PLC0415

    if kind not in KINDS:
        raise VaultError("Unsupported credential kind.", 500)
    if not isinstance(secret, str) or not secret:
        raise VaultError("Refusing to store an empty credential.", 500)
    keys, active = keyring(environ)
    nonce = secrets.token_bytes(12)
    ciphertext = AESGCM(keys[active]).encrypt(nonce, secret.encode(), _aad(channel_id, kind))
    return Sealed(ciphertext, nonce, active, fingerprint(secret))


def decrypt(row: Mapping[str, Any], *, channel_id: str, kind: str,
            environ: Mapping[str, str] | None = None,
            now: datetime | None = None) -> str:
    """Return the plaintext of a LIVE row; refuse revoked, expired or undecryptable ones."""
    from cryptography.exceptions import InvalidTag  # noqa: PLC0415
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: PLC0415

    if row.get("revoked_at") is not None:
        raise VaultError("This WhatsApp connection's credential was revoked. Reconnect WhatsApp.", 409)
    expires_at = row.get("expires_at")
    current = now or datetime.now(timezone.utc)
    if isinstance(expires_at, datetime) and expires_at <= current:
        raise VaultError("This WhatsApp connection's credential has expired. Reconnect WhatsApp.", 409)
    if row.get("algorithm") != ALGORITHM:
        raise VaultError("Unsupported credential algorithm.", 500)
    keys, _active = keyring(environ)
    key = keys.get(str(row.get("key_ref") or ""))
    if key is None:
        raise VaultError("The key for this credential is not configured on this server.", 503)
    try:
        plain = AESGCM(key).decrypt(
            bytes(row["nonce"]), bytes(row["ciphertext"]), _aad(channel_id, kind)
        )
    except (InvalidTag, KeyError, TypeError, ValueError):
        raise VaultError("A stored credential could not be decrypted.", 500) from None
    return plain.decode()


CREDENTIAL_COLUMNS = ("ciphertext", "nonce", "algorithm", "key_ref", "expires_at", "revoked_at")


def read_row(cursor: Any, channel_id: str, kind: str) -> dict[str, Any] | None:
    """The tenant-scoped, kind-specific accessor (0054). Caller supplies tenant context."""
    cursor.execute(
        "select ciphertext, nonce, algorithm, key_ref, expires_at, revoked_at "
        "from app.channel_credential_of_kind(%s, %s)",
        (channel_id, kind),
    )
    row = cursor.fetchone()
    return dict(zip(CREDENTIAL_COLUMNS, row, strict=True)) if row else None


def new_registration_pin() -> str:
    """A random 6-digit two-step verification PIN (never all one digit)."""
    while True:
        pin = f"{secrets.randbelow(1_000_000):06d}"
        if len(set(pin)) > 1:
            return pin
