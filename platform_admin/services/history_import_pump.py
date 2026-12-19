"""Background importer for WhatsApp chat-history chunks (T1041): a small loop in the web process.

The webhook only stores each chunk in ``public.whatsapp_history_chunks`` and answers 200; this loop
imports them (``coexistence.process_pending``). Same shape as ``broadcast_pump`` and
``automation_pump``: started by the production entry point (``railway_app``), never by
``create_app``; every gunicorn worker may run one, which is safe because a chunk is claimed under
``for update skip locked`` and the import itself is idempotent. Runs only while
WHATSAPP_COEXISTENCE_ENABLED is on.
"""

from __future__ import annotations

import logging
import threading

from ..config import Settings
from . import coexistence

logger = logging.getLogger(__name__)

IDLE_SECONDS = 5.0
ERROR_SECONDS = 30.0

_started: dict[str, threading.Thread] = {}
_lock = threading.Lock()


def run_forever(settings: Settings, stop: threading.Event) -> None:
    logger.info("History import worker started")
    while not stop.is_set():
        try:
            coexistence.process_pending(settings)
            delay = IDLE_SECONDS
        except Exception as error:  # noqa: BLE001 - e.g. database unavailable
            logger.error("History import pass failed error=%s", type(error).__name__)
            delay = ERROR_SECONDS
        stop.wait(delay)


def start(settings: Settings) -> threading.Thread | None:
    """Start the worker once per process, if coexistence is enabled."""
    if not coexistence.enabled():
        return None
    with _lock:
        thread = _started.get("importer")
        if thread is not None and thread.is_alive():
            return thread
        stop = threading.Event()
        thread = threading.Thread(target=run_forever, args=(settings, stop),
                                  name="history-import", daemon=True)
        thread.stop_event = stop  # type: ignore[attr-defined]
        thread.start()
        _started["importer"] = thread
        return thread
