"""The broadcast sender: a paced background loop inside the web process.

Runs only when BROADCAST_SENDER_ENABLED=1 and WHATSAPP_SEND_ENABLED=1, started by the
production entry point (``railway_app``), never by ``create_app`` (tests and local tools).
It lives in the web process because only the web process holds the WhatsApp sending
credentials; no credential is copied anywhere.

Every gunicorn worker starts one loop. That is safe: each message is claimed under the
broadcast's row lock, where the per-minute pace and the rolling 24-hour limit are counted,
so two loops can never exceed them or claim the same customer. A loop that dies with its
process leaves at most one claim behind, which is marked "unknown" (never resent) after
``broadcasts.STUCK_CLAIM_MINUTES``.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable

from ..config import Settings
from . import broadcasts, outbound_dispatch
from . import whatsapp as whatsapp_service

logger = logging.getLogger(__name__)

IDLE_SECONDS = 30.0
WAIT_SECONDS = 10.0
ERROR_SECONDS = 60.0

_started: dict[str, threading.Thread] = {}
_lock = threading.Lock()


def enabled(settings: Settings) -> bool:
    return bool(settings.broadcast_sender_enabled and settings.whatsapp_send_enabled)


def run_once(settings: Settings, *, send_template: Callable[..., str] | None = None,
             dispatch: Callable[..., Any] | None = None) -> list[broadcasts.SendResult]:
    """One pass: at most one message per due tenant. Returns what happened."""
    results = []
    for tenant_id in broadcasts.due_tenants(settings):
        try:
            results.append(broadcasts.send_next(
                settings, tenant_id,
                send_template=send_template or whatsapp_service.send_template,
                dispatch=dispatch or outbound_dispatch.dispatch_reply))
        except Exception as error:  # noqa: BLE001 - one tenant never stops the others
            logger.error("Broadcast send pass failed tenant=%s error=%s", tenant_id,
                         type(error).__name__)
            results.append(broadcasts.SendResult(None, "error", type(error).__name__))
    return results


def next_delay(settings: Settings, results: list[broadcasts.SendResult]) -> float:
    outcomes = {r.outcome for r in results}
    if outcomes & {"sent", "failed", "unknown", "skipped", "completed"}:
        return 60.0 / broadcasts.pacing(settings).per_minute
    if "error" in outcomes:
        return ERROR_SECONDS
    if "waiting" in outcomes:
        return WAIT_SECONDS
    return IDLE_SECONDS


def run_forever(settings: Settings, stop: threading.Event) -> None:
    logger.info("Broadcast sender started per_minute=%s daily_limit=%s",
                settings.broadcast_send_per_minute, settings.broadcast_daily_limit)
    while not stop.is_set():
        try:
            delay = next_delay(settings, run_once(settings))
        except Exception as error:  # noqa: BLE001 - e.g. database unavailable
            logger.error("Broadcast sender pass failed error=%s", type(error).__name__)
            delay = ERROR_SECONDS
        stop.wait(delay)


def start(settings: Settings) -> threading.Thread | None:
    """Start the sender once per process, if enabled."""
    if not enabled(settings):
        return None
    with _lock:
        thread = _started.get("sender")
        if thread is not None and thread.is_alive():
            return thread
        stop = threading.Event()
        thread = threading.Thread(target=run_forever, args=(settings, stop),
                                  name="broadcast-sender", daemon=True)
        thread.stop_event = stop  # type: ignore[attr-defined]
        thread.start()
        _started["sender"] = thread
        return thread
