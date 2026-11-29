"""Degraded mode when the database is unavailable after a message was accepted (S1).

When the webhook has already claimed an inbound message and the database then becomes
unavailable, the turn must fail closed: no model call, no tools, no menu, no quotation
or handover logic. The only thing that may reach the customer is one fixed, approved
notice, sent by :func:`send_locked_notice`, which does everything in ONE transaction
holding the conversation row lock (the same discipline as ``outbound_dispatch``):

1. lock the conversation row (``lock_timeout`` 5 s); no row or a timeout -> silence;
2. re-read ``ai_mode`` under the lock; anything but ``ai_active`` -> silence, so a
   staff takeover is never overridden (it either committed first, or waits for us);
3. database ledger: a notice already recorded for this conversation in the last
   ``WINDOW_SECONDS`` -> silence. This is what holds across gunicorn workers,
   restarts and containers (``public.messages``, database clock, no migration);
4. secondary local guard (:func:`claim_notice`), written BEFORE the external send, so a
   successful send whose database record is then lost still blocks a repeat from this
   container for the rest of the window;
5. record the notice row, send while holding the lock, store the wamid, commit.

Any database failure before the send means silence. Delivery is at-most-once per
window in the normal case, NOT exactly-once: if Meta accepts the notice and the
database then loses the row (failed update or commit), another container, or this one
after a restart, could send one more notice inside the window. That case is logged
as ``UNRECORDED OUTBOUND``.

Nothing here logs customer text, phone numbers or connection details: keys are hashed.
"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from saas.tenant_context import tenant_transaction

from . import customers as customer_service

logger = logging.getLogger("platform_admin.playground")

#: Owner-approved wording (decision DP-6, 21 Nov 2026). Never AI-generated.
FALLBACK_TEXT = (
    "We're experiencing a brief technical issue and couldn't process your request. "
    "Please resend your message in a few minutes. We apologise for the inconvenience."
)
WINDOW_SECONDS = 600
STATE_DIR_ENV = "SAAS_DEGRADED_STATE_DIR"
ERROR_CODE = "db_unavailable"
NOTICE_KIND = "db_unavailable_notice"

_memory: dict[str, float] = {}
_memory_lock = threading.Lock()


def short_hash(value: object) -> str:
    """A stable, non-reversible reference for logs (never the raw identifier)."""
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:12]


def _state_dir() -> str:
    return os.environ.get(STATE_DIR_ENV) or os.path.join(
        tempfile.gettempdir(), "saas_db_fallback"
    )


def _key(tenant_id: str, scope: str) -> str:
    return hashlib.sha256(f"{tenant_id}:{scope}".encode("utf-8")).hexdigest()[:40]


def _claim_in_memory(key: str, now: float) -> bool:
    with _memory_lock:
        last = _memory.get(key)
        if last is not None and now - last < WINDOW_SECONDS:
            return False
        _memory[key] = now
        return True


def claim_notice(tenant_id: str, scope: str, *, now: float | None = None) -> bool:
    """True if a notice may be sent now for this conversation; records the claim.

    Claims are atomic across processes (``O_CREAT | O_EXCL``). A stale marker is taken
    over by an atomic rename, so two processes racing for an expired window cannot both
    win. When unsure, the answer is False: a missed notice is safer than a repeated one.
    """
    now = time.time() if now is None else now
    key = _key(tenant_id, scope)
    directory = _state_dir()
    path = os.path.join(directory, key)
    try:
        os.makedirs(directory, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                try:
                    age = now - os.stat(path).st_mtime
                except FileNotFoundError:
                    continue  # removed between the attempts; try to create again
                if age < WINDOW_SECONDS:
                    return False
                stale = f"{path}.{uuid.uuid4().hex}"
                try:
                    os.rename(path, stale)  # only one process can win this rename
                except FileNotFoundError:
                    return False  # another process took the expired window over
                try:
                    os.remove(stale)
                except OSError:
                    pass
                continue
            with os.fdopen(fd, "w") as handle:
                handle.write(str(now))
            os.utime(path, (now, now))
            return True
        return False
    except OSError:
        return _claim_in_memory(key, now)


def reset_for_tests() -> None:
    """Clear the in-process fallback (tests point STATE_DIR_ENV at a temp directory)."""
    with _memory_lock:
        _memory.clear()


@dataclass(frozen=True)
class NoticeOutcome:
    """``kind``: sent | sent_unrecorded | no_conversation | mode_changed |
    rate_limited | already_replied | send_failed."""

    kind: str
    wamid: str | None = None


def _recent_notice_exists(cursor: Any, conversation_id: str) -> bool:
    cursor.execute(
        "select exists ("
        " select 1 from public.messages"
        "  where tenant_id = app.current_tenant_id()"
        "    and conversation_id = %s"
        "    and direction = 'outbound'"
        "    and sender_type = 'system'"
        "    and payload ->> 'kind' = %s"
        "    and received_at > now() - make_interval(secs => %s)"
        "    and delivery_status is distinct from 'failed')",
        (conversation_id, NOTICE_KIND, WINDOW_SECONDS),
    )
    return bool(cursor.fetchone()[0])


def _reply_exists(cursor: Any, channel_id: str, inbound_message_id: str) -> bool:
    """Any outbound row already correlated to this inbound message (an AI or menu
    reply intent, possibly ambiguous) means the notice must not be added."""
    cursor.execute(
        "select exists ("
        " select 1 from public.messages"
        "  where tenant_id = app.current_tenant_id()"
        "    and channel_id = %s"
        "    and direction = 'outbound'"
        "    and reply_to_provider_message_id = %s)",
        (channel_id, inbound_message_id),
    )
    return bool(cursor.fetchone()[0])


def _record_sent(cursor: Any, row_id: Any, wamid: str) -> None:
    cursor.execute(
        "update public.messages set provider_message_id = %s, delivery_status = 'sent' "
        "where id = %s and tenant_id = app.current_tenant_id()",
        (wamid, row_id),
    )


def _record_failed(cursor: Any, row_id: Any, error: BaseException) -> None:
    # An ambiguous provider failure may have delivered the notice: leave it counting
    # against the window. Only a definite failure is marked 'failed'.
    if getattr(error, "ambiguous", False):
        return
    cursor.execute(
        "update public.messages set delivery_status = 'failed', error_code = %s "
        "where id = %s and tenant_id = app.current_tenant_id()",
        (type(error).__name__[:40], row_id),
    )


def send_locked_notice(
    settings: Any,
    *,
    tenant_id: str,
    channel_id: str,
    conversation_id: str,
    inbound_message_id: str,
    scope: str,
    send: Callable[[], str],
) -> NoticeOutcome:
    """Send the approved notice under the conversation row lock, or stay silent.

    Database failures before the send propagate (the caller stays silent). After
    the provider accepted the notice, a database failure returns ``sent_unrecorded``
    with the wamid instead, so the caller never treats a delivered message as unsent.
    """
    accepted: dict[str, str] = {}
    try:
        # tenant_transaction applies lock_timeout (SAAS_STATE_LOCK_TIMEOUT, 5 s)
        # and statement_timeout (15 s) to this transaction.
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(
                "select ai_mode from public.conversations "
                "where id = %s and tenant_id = app.current_tenant_id() for update",
                (conversation_id,),
            )
            row = cursor.fetchone()
            if row is None:
                return NoticeOutcome("no_conversation")
            if row[0] != "ai_active":
                return NoticeOutcome("mode_changed")
            if _reply_exists(cursor, channel_id, inbound_message_id):
                return NoticeOutcome("already_replied")
            if _recent_notice_exists(cursor, conversation_id):
                return NoticeOutcome("rate_limited")
            # Secondary guard, persisted before the external send (see module doc).
            if not claim_notice(tenant_id, scope):
                return NoticeOutcome("rate_limited")
            notice_row = customer_service._insert_message(
                cursor,
                channel_id,
                conversation_id,
                direction="outbound",
                sender_type="system",
                message_type="text",
                body_text=FALLBACK_TEXT,
                payload={"kind": NOTICE_KIND},
                reply_to_provider_message_id=inbound_message_id,
            )
            try:
                wamid = send()
            except Exception as error:  # noqa: BLE001 - recorded, never retried
                _record_failed(cursor, notice_row["id"], error)
                logger.error(
                    "DB UNAVAILABLE: fallback notice send failed error=%s ambiguous=%s",
                    type(error).__name__,
                    bool(getattr(error, "ambiguous", False)),
                )
                return NoticeOutcome("send_failed")
            accepted["wamid"] = wamid
            _record_sent(cursor, notice_row["id"], wamid)
        return NoticeOutcome("sent", wamid)
    except Exception as error:  # noqa: BLE001
        if accepted.get("wamid"):
            logger.error(
                "UNRECORDED OUTBOUND: database-unavailable notice was accepted by the "
                "provider but its record was lost tenant=%s inbound=%s wamid=%s error=%s",
                tenant_id,
                inbound_message_id,
                accepted["wamid"],
                type(error).__name__,
            )
            return NoticeOutcome("sent_unrecorded", accepted["wamid"])
        raise
