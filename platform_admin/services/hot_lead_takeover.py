"""The "Take over" button on a Hot lead alert (T1057), as the staff member's tap arrives.

Deliberately tiny and free of any lead-scoring code, so the WhatsApp reply path can use it without
importing lead qualification (a test guards that). The alert itself is built and sent by
``lead_alerts`` (worker/pump side); this module only knows the button id and what a tap does.

A tap is honoured only when the sender is one of the tenant's OWN configured staff numbers (the same
numbers the handover alert goes to, compared on their last nine digits like
``handover.reply_hands_off_to_staff``), and the conversation belongs to the tenant. Anything else is
ignored without a reply. The effect is the inbox's "Take over" (``ai_mode`` -> ``human``), with the audit
metadata ``{"source": "hot_lead_alert", "note": "taken over from hot lead alert"}``.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from ..config import Settings
from . import conversation_control, handover
from .validation import ServiceError

logger = logging.getLogger("platform_admin.hot_lead_takeover")

ACTION_PREFIX = "hotlead.takeover."
_BUTTON_RE = re.compile(r"^hotlead\.takeover\.([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")
BUTTON_TITLE = "Take over"
AUDIT_NOTE = "taken over from hot lead alert"
DONE_TEXT = ("Done: the AI is paused on {name}. Reply to the customer from the inbox or your "
             "WhatsApp app.")


def button_id(conversation_id: str) -> str:
    return ACTION_PREFIX + str(uuid.UUID(str(conversation_id)))


def parse_button(action_id: Any) -> str | None:
    """The conversation id a Take over button names, or None for any other id."""
    match = _BUTTON_RE.match(str(action_id or ""))
    return match.group(1) if match else None


def is_staff_sender(settings_document: dict[str, Any] | None, sender: Any) -> bool:
    """True only for one of the tenant's own configured staff numbers."""
    tail = handover._tail(sender)
    if len(tail) < 9:
        return False
    return any(handover._tail(number) == tail for number in handover.staff_numbers(settings_document))


def take_over(settings: Settings, *, tenant_id: str, conversation_id: str) -> str | None:
    """Pause the AI on the conversation. Returns the customer's display name for the reply, or None when
    the conversation is not this tenant's (or cannot be taken over)."""
    from saas.tenant_context import tenant_transaction  # noqa: PLC0415

    from . import chat_view  # noqa: PLC0415

    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select cu.name, cu.wa_id from public.conversations c join public.customers cu "
            "on cu.id = c.customer_id and cu.tenant_id = c.tenant_id "
            "where c.tenant_id = app.current_tenant_id() and c.id = %s", (conversation_id,))
        row = cursor.fetchone()
    if row is None:
        return None
    try:
        conversation_control.set_mode(
            settings, actor_user_id=None, tenant_id=tenant_id, conversation_id=conversation_id,
            new_mode="human", metadata={"source": "hot_lead_alert", "note": AUDIT_NOTE})
    except ServiceError as error:
        if error.status != 409:
            raise
        # Already paused or being handled by a person: the goal of the tap is met.
    return chat_view.display_name(row[0], row[1])
