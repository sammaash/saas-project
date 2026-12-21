"""The messaging-automations sender: a background loop inside the web process (0057).

Same shape as ``broadcast_pump``: started by the production entry point (``railway_app``)
only when MESSAGING_AUTOMATIONS_ENABLED=1 and WHATSAPP_SEND_ENABLED=1, never by
``create_app`` (tests and local tools). It lives in the web process because only the web
process holds the WhatsApp sending credentials. Every send goes through
``outbound_dispatch.dispatch_reply`` and the existing WhatsApp send functions.

Every gunicorn worker starts one loop. That is safe: each step / subscription is claimed with
``for update skip locked`` before it is sent, so two loops can never send the same one.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any, Callable

from ..config import Settings
from . import booking_reminders, booking_staff_alerts, outbound_dispatch
from . import quotation_followups, restock, stockout
from . import whatsapp as whatsapp_service

logger = logging.getLogger(__name__)

BUSY_SECONDS = 15.0
IDLE_SECONDS = 60.0
ERROR_SECONDS = 120.0

_started: dict[str, threading.Thread] = {}
_lock = threading.Lock()


def enabled(settings: Settings) -> bool:
    return bool(settings.messaging_automations_enabled and settings.whatsapp_send_enabled)


def due_tenants(settings: Settings) -> list[str]:
    """Tenant ids with work due (0057 definer function; tenant ids only)."""
    from saas.db import connect  # noqa: PLC0415

    conn = connect(settings.app_database_url)
    try:
        with conn.cursor() as cursor:
            cursor.execute("select * from app.automation_due_tenants()")
            rows = [str(r[0]) for r in cursor.fetchall() if r[0] is not None]
        conn.commit()
        return rows
    finally:
        conn.close()


def stockout_due_tenants(settings: Settings) -> list[str]:
    """Tenant ids with an unsettled out-of-stock evening summary (0076); none before 0076."""
    from saas.db import connect  # noqa: PLC0415

    conn = connect(settings.app_database_url)
    try:
        with conn.cursor() as cursor:
            cursor.execute("select * from app.stockout_due_tenants()")
            rows = [str(r[0]) for r in cursor.fetchall() if r[0] is not None]
        conn.commit()
        return rows
    except Exception as error:  # noqa: BLE001 - 0076 not applied (or a hiccup): nothing due
        conn.rollback()
        if getattr(error, "sqlstate", None) not in ("42P01", "42883", "42703"):
            logger.error("Out-of-stock due-tenant read failed error=%s", type(error).__name__)
        return []
    finally:
        conn.close()


@dataclass(frozen=True)
class PassError:
    """A module's pass failed for one tenant (the pump's own result, not a module's)."""
    subject_id: None
    outcome: str
    reason: str | None = None


def run_once(settings: Settings, *, send_text: Callable[..., str] | None = None,
             send_template: Callable[..., str] | None = None,
             send_buttons: Callable[..., str] | None = None,
             dispatch: Callable[..., Any] | None = None) -> list[Any]:
    """One pass per due tenant: at most one follow-up, one restock notification and a bounded
    batch of booking messages (``booking_reminders.BATCH``)."""
    kwargs = {"send_text": send_text or whatsapp_service.send_text,
              "send_template": send_template or whatsapp_service.send_template,
              "dispatch": dispatch or outbound_dispatch.dispatch_reply}
    buttons = send_buttons or whatsapp_service.send_buttons
    results: list[Any] = []
    tenants = due_tenants(settings)
    tenants += [t for t in stockout_due_tenants(settings) if t not in tenants]
    for tenant_id in tenants:
        for module in (quotation_followups, restock, stockout, booking_reminders,
                       booking_staff_alerts):
            try:
                if module is booking_reminders:
                    results.extend(booking_reminders.send_batch(settings, tenant_id,
                                                                send_buttons=buttons, **kwargs))
                elif module is booking_staff_alerts:
                    results.extend(booking_staff_alerts.send_batch(
                        settings, tenant_id, send_template=kwargs["send_template"]))
                else:
                    results.append(module.send_next(settings, tenant_id, **kwargs))
            except Exception as error:  # noqa: BLE001 - one tenant never stops the others
                logger.error("Automation pass failed tenant=%s module=%s error=%s", tenant_id,
                             module.__name__.rsplit(".", 1)[-1], type(error).__name__)
                results.append(PassError(None, "error", type(error).__name__))
    return results


def next_delay(results: list[Any]) -> float:
    outcomes = {r.outcome for r in results}
    if "error" in outcomes:
        return ERROR_SECONDS
    if outcomes - {"idle", "held", "waiting"}:
        return BUSY_SECONDS
    return IDLE_SECONDS


def run_forever(settings: Settings, stop: threading.Event) -> None:
    logger.warning("Messaging automations sender started")
    while not stop.is_set():
        try:
            delay = next_delay(run_once(settings))
        except Exception as error:  # noqa: BLE001 - e.g. database unavailable
            logger.error("Automation sender pass failed error=%s", type(error).__name__)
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
                                  name="automation-sender", daemon=True)
        thread.stop_event = stop  # type: ignore[attr-defined]
        thread.start()
        _started["sender"] = thread
        return thread
