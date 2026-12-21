"""Hot lead alert (T1057): tell the business's handover contact when a lead turns Hot.

The leads worker (``saas.lead_qualification``) only QUEUES an alert, as a marker on the lead's profile.
This module sends it, inside the web process (the only process that holds the WhatsApp credentials),
from a small pump started by the production entry point like ``automation_pump``.

* Goes to ``handover.staff_target`` (the human handover number, else the escalation WhatsApp number),
  through the same channel lookup as handover alerts and the same 24-hour rule (T1071): text while the
  staff phone's window is open, the approved ``staff_alert`` template outside it (``staff_alerts``). A
  send that fails is recorded as ``failed`` with the reason and never retried (one alert per Hot
  transition, at most once).
* One short message with a "Take over" reply button (``hot_lead_takeover`` handles the tap). If the
  interactive send is definitely rejected the same text goes as plain text; an ambiguous failure is
  recorded as ``unknown`` and never resent.
* Never contains the customer's full phone number (masked like the inbox) or any message text, only the
  extracted facts and the plain-word reasons. Never sends anything to the lead.
* Re-checks right before sending: the setting is still on, the plan allows it, the lead is still Hot and
  not Lost/Won/STOP/handled by a person.
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from saas import lead_qualification as lq
from saas import plans
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import chat_view, handover, hot_lead_takeover, staff_alerts, starter_templates
from . import tenants as tenant_service
from . import whatsapp as whatsapp_service

logger = logging.getLogger("platform_admin.lead_alerts")

IDLE_SECONDS = 60.0
BUSY_SECONDS = 10.0
ERROR_SECONDS = 120.0
NAME_MAX = 40
NEED_MAX = 60

_started: dict[str, threading.Thread] = {}
_lock = threading.Lock()
_LONG_DIGITS = re.compile(r"\d[\d\s\-().+]{5,}\d")


@dataclass(frozen=True)
class Result:
    subject_id: str | None
    outcome: str  # idle | sent | skipped | failed | unknown | error
    reason: str | None = None


# ---------------------------------------------------------------------------------------- wording
_REASON_WORDS = (
    (re.compile(r"^asked about the price"), "asked the price"),
    (re.compile(r"^named a product or service"), "named what they want"),
    (re.compile(r"^needed_by today"), "needs it today"),
    (re.compile(r"^needed_by"), "needs it this week"),
    (re.compile(r"^gave a quantity or budget"), "gave a quantity or budget"),
    (re.compile(r"^location is inside"), "is in your delivery area"),
    (re.compile(r"^quotation sent"), "has your quotation"),
    (re.compile(r"^replied within 1 hour"), "replied quickly"),
)


def plain_reasons(reasons: Any, limit: int = 3) -> list[str]:
    """The stored rule reasons in plain words, at most ``limit`` (the first ones, which carry the points)."""
    words: list[str] = []
    for reason in reasons if isinstance(reasons, (list, tuple)) else []:
        for pattern, text in _REASON_WORDS:
            if pattern.match(str(reason)):
                if text not in words:
                    words.append(text)
                break
    return words[:limit]


def _clean(value: Any, limit: int) -> str:
    text = "".join(ch if ch.isprintable() else " " for ch in str(value or ""))
    text = _LONG_DIGITS.sub(lambda m: _mask_digits(m.group(0)), text)
    return re.sub(r"\s+", " ", text).strip()[:limit]


def _mask_digits(run: str) -> str:
    digits = re.sub(r"\D", "", run)
    return f"{digits[:4]}****{digits[-3:]}" if len(digits) > 8 else "****"


def alert_text(name: Any, wa_id: Any, reasons: Any, need: Any, link: str | None) -> str:
    """``Hot lead: <name> - <reasons> - interested in: <need>. Open: <link>``. The name falls back to the
    masked number; a number typed as a name is masked too."""
    shown = _clean(chat_view.display_name(name, wa_id), NAME_MAX) or "Customer"
    parts = [f"Hot lead: {shown}"]
    words = plain_reasons(reasons)
    if words:
        parts.append("; ".join(words))
    wanted = _clean(need, NEED_MAX)
    if wanted:
        parts.append(f"interested in: {wanted}")
    text = " - ".join(parts)
    if link:
        text += f". Open: {link}"
    return text[:900]


def inbox_link(settings: Settings, tenant_id: str, conversation_id: str | None) -> str | None:
    base = str(getattr(settings, "public_url", None) or "").rstrip("/")
    if not base or not conversation_id:
        return None
    return f"{base}/t/{tenant_id}/inbox/{conversation_id}"


# ---------------------------------------------------------------------------------------- sending
def send_next(settings: Settings, tenant_id: str, *,
              send_buttons: Callable[..., str] | None = None,
              send_text: Callable[..., str] | None = None) -> Result:
    """Send at most one queued alert for this tenant. Never raises for a business reason."""
    url = settings.app_database_url
    if not lq.globally_enabled():
        return Result(None, "idle")
    try:
        if not plans.plan_allows(tenant_id, plans.LEAD_QUALIFICATION, url):
            _cancel_queued(tenant_id, url, "plan_not_included")
            return Result(None, "idle", "plan")
    except Exception as error:  # noqa: BLE001 - fail closed
        logger.warning("Hot lead alert plan check failed tenant=%s error=%s", tenant_id,
                       type(error).__name__)
        return Result(None, "error", type(error).__name__)
    with tenant_transaction(tenant_id, url) as cursor:
        if not lq.table_available(cursor):
            return Result(None, "idle", "table")
        tenant = lq.read_tenant_context(cursor)
        if not (tenant.alerts_on and tenant.switch_on):
            # Cancel, don't defer: an alert queued while enabled must never go out after a re-enable.
            lq.cancel_queued_alerts(cursor, "setting_off")
            return Result(None, "idle", "setting_off")
        claim = lq.claim_next_alert(cursor)
    if claim is None:
        return Result(None, "idle")
    customer_id = str(claim["customer_id"])

    def settle(status: str, reason: str | None = None) -> None:
        with tenant_transaction(tenant_id, url) as cur:
            lq.settle_alert(cur, customer_id, status, reason=reason)

    try:
        with tenant_transaction(tenant_id, url) as cursor:
            blocker = lq.alert_blocker_now(cursor, customer_id)
            cursor.execute("select name, wa_id from public.customers where tenant_id = "
                           "app.current_tenant_id() and id = %s", (customer_id,))
            customer = cursor.fetchone()
            cursor.execute("select facts from public.lead_profiles where tenant_id = "
                           "app.current_tenant_id() and customer_id = %s", (customer_id,))
            profile = cursor.fetchone()
        if blocker or customer is None:
            settle(lq.ALERT_SKIPPED, blocker or "no_customer")
            return Result(customer_id, "skipped", blocker or "no_customer")
        document = tenant_service.get_profile(settings, tenant_id)["settings"]
        target = handover.staff_target(document)
        if target is None:
            settle(lq.ALERT_SKIPPED, "no_staff_contact")
            return Result(customer_id, "skipped", "no_staff_contact")
        channel = handover._active_channel(settings, tenant_id)
        if channel is None:
            settle(lq.ALERT_FAILED, "no active WhatsApp channel")
            return Result(customer_id, "failed", "no_channel")
        facts = profile[0] if profile and isinstance(profile[0], dict) else {}
        need = ((facts.get("need") or {}).get("value")) if isinstance(facts.get("need"), dict) else None
        conversation_id = claim.get("conversation_id")
        text = alert_text(customer[0], customer[1], claim.get("reasons"), need,
                          inbox_link(settings, tenant_id, conversation_id))
        phone_number_id = str(channel["phone_number_id"])
        buttons = ([{"id": hot_lead_takeover.button_id(conversation_id),
                     "title": hot_lead_takeover.BUTTON_TITLE}] if conversation_id else None)
        error = None
        sent = False
        # Same rule as handover alerts: free-form text (and the Take over button) reaches the staff
        # phone only while its 24-hour window is open. Outside it the approved staff alert template
        # is sent instead (no button: the link/inbox is the next step); with no approved template yet
        # the alert is still tried as before and recorded as possibly undelivered.
        window = staff_alerts.staff_window_open(settings, tenant_id, channel, target)
        template = starter_templates.staff_alert_template(settings, tenant_id) if window is not True else None
        if template is None:
            starter_templates.ensure_staff_alert_in_background(settings, tenant_id)
        if window is False and template is not None:
            result = staff_alerts.send_alert(
                settings, tenant_id=tenant_id, channel=channel, phone_number_id=phone_number_id,
                target=target, text=text, send_text=send_text, window=window,
                values=staff_alerts.template_values(
                    customer[0], customer[1],
                    "hot lead: " + ("; ".join(plain_reasons(claim.get("reasons"))) or "ready to buy")))
            if result.error is None:
                settle(lq.ALERT_SENT, "sent with the staff alert template")
                return Result(customer_id, "sent")
            settle(lq.ALERT_FAILED, result.error)
            logger.error("Hot lead alert failed tenant=%s reason=%s", tenant_id, result.error)
            return Result(customer_id, "failed", result.error)
        if buttons:
            try:
                (send_buttons or whatsapp_service.send_buttons)(
                    settings, phone_number_id=phone_number_id, tenant_id=tenant_id,
                    credentials_ref=channel.get("credentials_ref"), recipient=target, body=text,
                    buttons=buttons)
                sent = True
            except whatsapp_service.WhatsAppSendError as failure:
                if failure.ambiguous:
                    settle(lq.ALERT_UNKNOWN, "ambiguous send")
                    return Result(customer_id, "unknown", "ambiguous")
            except Exception:  # noqa: BLE001 - fall back to the plain text send below
                pass
        if not sent:
            error = handover._notify(settings, channel=channel, phone_number_id=phone_number_id,
                                     tenant_id=tenant_id, target=target, text=text) if send_text is None \
                else _custom_text(send_text, settings, channel, phone_number_id, tenant_id, target, text)
        if error is None:
            settle(lq.ALERT_SENT, staff_alerts.NO_TEMPLATE_NOTE[:190] if window is False else None)
            return Result(customer_id, "sent")
        settle(lq.ALERT_FAILED, error)
        logger.error("Hot lead alert failed tenant=%s reason=%s", tenant_id, error)
        return Result(customer_id, "failed", error)
    except Exception as error:  # noqa: BLE001 - never leave a claim open, never resend
        logger.error("Hot lead alert errored tenant=%s error=%s", tenant_id, type(error).__name__)
        try:
            settle(lq.ALERT_UNKNOWN, type(error).__name__)
        except Exception:  # noqa: BLE001
            pass
        return Result(customer_id, "error", type(error).__name__)


def _cancel_queued(tenant_id: str, url: str, reason: str) -> None:
    try:
        with tenant_transaction(tenant_id, url) as cursor:
            if lq.table_available(cursor):
                lq.cancel_queued_alerts(cursor, reason)
    except Exception as error:  # noqa: BLE001 - the age limit still expires them
        logger.warning("Hot lead alert cancel failed tenant=%s error=%s", tenant_id, type(error).__name__)


def _custom_text(send_text, settings, channel, phone_number_id, tenant_id, target, text) -> str | None:
    try:
        send_text(settings, phone_number_id=phone_number_id, tenant_id=tenant_id,
                  credentials_ref=channel.get("credentials_ref"), recipient=target, text=text)
        return None
    except Exception as error:  # noqa: BLE001
        return f"{type(error).__name__}: {getattr(error, 'message', None) or error}"[:500]


# ---------------------------------------------------------------------------------------- the pump
def enabled(settings: Settings) -> bool:
    return bool(lq.globally_enabled() and settings.whatsapp_send_enabled)


def tenants_with_alerts(settings: Settings) -> list[str]:
    """Active tenant ids (the one allowed cross-tenant read, the worker's own helper)."""
    from saas.db import connect  # noqa: PLC0415

    conn = connect(settings.app_database_url)
    try:
        with conn.cursor() as cursor:
            cursor.execute("select * from app.active_dispatch_tenants()")
            rows = [str(r[0]) for r in cursor.fetchall() if r[0] is not None]
        conn.commit()
        return rows
    finally:
        conn.close()


def run_once(settings: Settings, **senders: Any) -> list[Result]:
    results: list[Result] = []
    for tenant_id in tenants_with_alerts(settings):
        try:
            results.append(send_next(settings, tenant_id, **senders))
        except Exception as error:  # noqa: BLE001 - one tenant never stops the others
            logger.error("Hot lead alert pass failed tenant=%s error=%s", tenant_id,
                         type(error).__name__)
            results.append(Result(None, "error", type(error).__name__))
    return results


def next_delay(results: list[Result]) -> float:
    outcomes = {r.outcome for r in results}
    if "error" in outcomes:
        return ERROR_SECONDS
    if outcomes - {"idle"}:
        return BUSY_SECONDS
    return IDLE_SECONDS


def run_forever(settings: Settings, stop: threading.Event) -> None:
    logger.warning("Hot lead alert sender started")
    while not stop.is_set():
        try:
            delay = next_delay(run_once(settings))
        except Exception as error:  # noqa: BLE001 - e.g. database unavailable
            logger.error("Hot lead alert pass failed error=%s", type(error).__name__)
            delay = ERROR_SECONDS
        stop.wait(delay)


def start(settings: Settings) -> threading.Thread | None:
    """Start the sender once per process, if enabled. Every gunicorn worker may start one: an alert is
    claimed under the profile row lock before it is sent, so it can never go out twice."""
    if not enabled(settings):
        return None
    with _lock:
        thread = _started.get("sender")
        if thread is not None and thread.is_alive():
            return thread
        stop = threading.Event()
        thread = threading.Thread(target=run_forever, args=(settings, stop), name="lead-alert-sender",
                                  daemon=True)
        thread.stop_event = stop  # type: ignore[attr-defined]
        thread.start()
        _started["sender"] = thread
        return thread
