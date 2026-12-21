"""Sending an alert to a business's OWN staff phone (T1071): text inside the window, template outside.

Handover alerts and hot lead alerts are addressed to the business's staff contact, which is an
ordinary WhatsApp number. Meta delivers free-form text to it only while that number has messaged the
business number in the last 24 hours. Outside that window Meta still ACCEPTS the send and the failure
only arrives later, as a status webhook, so an unanswered alert looked exactly like a delivered one.

* ``staff_window_open``: has the staff phone written to the business number within the window (minus
  the same safety margin the customer automations use)? Read from the inbound webhook log.
* ``send_alert``: window open -> the alert as text; window closed -> the approved ``staff_alert``
  utility template (``starter_templates``); window closed and no approved template yet -> still tried
  as text, with an honest note that delivery may fail. The template is created and submitted to Meta
  behind the scenes the first time an alert is sent for a tenant that has a staff contact.
* The WhatsApp message id of the send is returned, so the caller can keep it on the request and a later
  failed delivery status can find it (``saas.handover.mark_alert_undelivered``).

Nothing here creates a message to a customer. Every query is tenant scoped.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Callable

from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import chat_view
from . import starter_templates
from . import validation as v
from . import whatsapp as whatsapp_service

logger = logging.getLogger("platform_admin.staff_alerts")

#: Same safety margin the customer automations keep: a text is only trusted while this much of the
#: window is left, so a send that Meta processes a little late is not lost.
WINDOW_MARGIN_MINUTES = 30

NO_TEMPLATE_NOTE = (
    "The staff phone has not messaged this number in the last 24 hours and the standard staff alert "
    "template is not approved yet, so this alert was sent as plain text and WhatsApp may not deliver "
    "it. Reply to any Samma message from the staff phone to reopen the window."
)

_PARAM_MAX = 120
_UNSET: Any = object()


@dataclass(frozen=True)
class AlertSend:
    """Outcome of one staff alert send. ``error`` is None when Meta accepted it."""

    error: str | None
    message_id: str | None = None
    via: str = "text"          # "text" | "template"
    note: str | None = None    # an honest caveat to show next to a successful send


def error_label(error: Exception) -> str:
    """The stored failure text. A stable class label, so text staff already recognise never changes."""
    message = getattr(error, "message", None) or str(error)
    name = "ServiceError" if isinstance(error, v.ServiceError) else type(error).__name__
    return f"{name}: {message}"[:500]


def _tail(value: Any, count: int = 9) -> str:
    return re.sub(r"\D", "", str(value or ""))[-count:]


def staff_window_open(settings: Settings, tenant_id: str, channel: dict[str, Any] | None,
                      target: str) -> bool | None:
    """True/False: is the staff phone's 24-hour window open? None when it cannot be read.

    The window is the staff number's latest message to the business (any inbound webhook event whose
    sender matches on the last nine digits), on the sending channel when its id is known.
    """
    tail = _tail(target)
    if len(tail) < 9:
        return None
    channel_id = (channel or {}).get("channel_id") or (channel or {}).get("id")
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            sql = ("select now() < max(received_at) + interval '24 hours' - make_interval(mins => %s) "
                   "from public.whatsapp_webhook_events where tenant_id = app.current_tenant_id() "
                   "and right(regexp_replace(customer_key, '[^0-9]', '', 'g'), 9) = %s")
            params: list[Any] = [WINDOW_MARGIN_MINUTES, tail]
            if channel_id:
                sql += " and channel_id = %s"
                params.append(str(channel_id))
            cursor.execute(sql, params)
            row = cursor.fetchone()
        return bool(row[0]) if row else False
    except Exception as error:  # noqa: BLE001 - unknown window: try text, as before
        logger.warning("staff window unreadable tenant=%s error=%s", tenant_id, type(error).__name__)
        return None


def _param(value: Any, fallback: str) -> str:
    """One template parameter: single line, no runs of spaces (Meta rejects both), bounded."""
    text = re.sub(r"\s+", " ", "".join(ch if ch.isprintable() else " " for ch in str(value or ""))).strip()
    return text[:_PARAM_MAX] or fallback


def template_values(customer_name: Any, wa_id: Any, reason: Any) -> dict[str, str]:
    """``{customer_name, reason}`` for the staff alert template. A number is masked like the inbox."""
    shown = chat_view.display_name(customer_name, wa_id)
    return {"customer_name": _param(shown, "a customer"), "reason": _param(reason, "they need the team")}


def send_alert(
    settings: Settings,
    *,
    tenant_id: str,
    channel: dict[str, Any],
    phone_number_id: str,
    target: str,
    text: str,
    values: dict[str, str],
    send_text: Callable[..., Any] | None = None,
    window: Any = _UNSET,
) -> AlertSend:
    """Send one alert to the staff phone: text in the window, the approved template outside it.

    ``window`` is the caller's own ``staff_window_open`` answer when it already asked."""
    if window is _UNSET:
        window = staff_window_open(settings, tenant_id, channel, target)
    template = None
    if window is not True:
        template = starter_templates.staff_alert_template(settings, tenant_id, channel)
    if template is None:
        starter_templates.ensure_staff_alert_in_background(settings, tenant_id, channel)

    if window is False and template is not None:
        try:
            message_id = whatsapp_service.send_template(
                settings, phone_number_id=phone_number_id, tenant_id=tenant_id,
                credentials_ref=channel.get("credentials_ref"), recipient=target,
                template=template, values=values)
            return AlertSend(None, message_id if isinstance(message_id, str) else None, "template")
        except Exception as error:  # noqa: BLE001 - recorded, not swallowed
            return AlertSend(error_label(error), None, "template")

    try:
        sender = send_text or whatsapp_service.send_text
        message_id = sender(
            settings, phone_number_id=phone_number_id, tenant_id=tenant_id,
            credentials_ref=channel.get("credentials_ref"), recipient=target, text=text)
    except Exception as error:  # noqa: BLE001
        return AlertSend(error_label(error), None, "text")
    note = NO_TEMPLATE_NOTE if window is False else None
    return AlertSend(None, message_id if isinstance(message_id, str) else None, "text", note)
