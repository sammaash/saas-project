"""Customer self-service messaging consent over WhatsApp (broadcast phase 1).

Broadcasts and other business-initiated template messages may only go to customers who
opted in (``message_templates.send_blocker``). Until now consent was recorded only by
staff, one customer at a time. This module lets the customer give and withdraw it
themselves, on WhatsApp:

* **STOP** (and a few unambiguous equivalents, or the "Stop promotions" quick-reply button
  Meta adds to marketing templates) records an opt-out of every category. Any recorded
  opt-out already blocks every template, so this takes effect immediately.
* **START** after an opt-out records an opt-in again.
* **The opt-in question.** After the customer confirms an order or receives a quotation,
  the bot asks once, with two reply buttons, whether they would like order updates and
  occasional offers. "Yes" records an opt-in to both categories; "No thanks" records
  nothing (no opt-in means no templates), and the question is not asked again. A typed
  YES / NO counts only while the question is the latest message the business sent.

Rows go into ``public.customer_messaging_consents`` (migration 0055) with
``recorded_by = NULL``, meaning the customer recorded it themselves; ``source`` says how,
with the WhatsApp message id as evidence. No migration is needed: the table's policy is
tenant-scoped and ``recorded_by`` is nullable. Whether the question was already asked is
read from the outbound message row that carried it (``payload.kind = 'consent_prompt'``).

Matching is deliberately exact (whole message, after normalising case, spacing and
surrounding punctuation): "stop" opts out, "stop the delivery to Kilimani" does not.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from typing import Any

from saas.tenant_context import tenant_transaction

from ..config import Settings
from .outbound_dispatch import SUPPRESSED_CODE

logger = logging.getLogger(__name__)

CATEGORIES = ("UTILITY", "MARKETING")

PROMPT_KIND = "consent_prompt"
#: Reply-button ids. Distinct from the menu prefix ("m1."), so the menu never sees them.
BUTTON_YES = "consent.v1.yes"
BUTTON_NO = "consent.v1.no"
BUTTONS = (
    {"id": BUTTON_YES, "title": "Yes, keep me posted"},
    {"id": BUTTON_NO, "title": "No thanks"},
)
#: An opt-in question row counts as asked unless it definitely never reached the customer.
_DELIVERED_OR_UNKNOWN = (
    "not (coalesce(m.delivery_status, '') = 'failed' or coalesce(m.error_code, '') = %s)"
)
#: ...and no consent row for the customer was recorded after it (``answer_prompt`` also
#: requires the question itself to be unanswered).
_UNANSWERED = (
    "not exists (select 1 from public.customer_messaging_consents c "
    "            where c.tenant_id = app.current_tenant_id() and c.customer_id = %s "
    "            and c.recorded_at > m.created_at)"
)
#: A typed YES / NO answers the question only within this many days of it being sent.
PROMPT_ANSWER_DAYS = 7

OPT_OUT_PHRASES = frozenset({
    "stop", "stop all", "stop please", "please stop", "stop it", "stop messages",
    "stop messaging me", "stop sending messages", "stop sending me messages",
    "stop promotions", "stop promotion", "stop offers", "stop updates",
    "unsubscribe", "unsubscribe me", "opt out", "opt me out", "remove me",
    "acha", "sitisha",
})
OPT_IN_AGAIN_PHRASES = frozenset({"start", "unstop", "subscribe", "resubscribe"})
AFFIRM_PHRASES = frozenset({
    "yes", "yes please", "yes keep me posted", "yes thanks", "yes thank you",
    "ndio", "ndiyo", "ndio tafadhali",
})
DECLINE_PHRASES = frozenset({"no", "no thanks", "no thank you", "hapana", "hapana asante"})
#: Titles / payloads of template quick-reply buttons that mean "stop".
OPT_OUT_BUTTONS = frozenset({"stop promotions", "stop", "unsubscribe", "opt out"})

_SPACE = re.compile(r"\s+")


def normalise(text: Any) -> str:
    """Lower-case, single-spaced, without surrounding punctuation, symbols or emoji."""
    if not isinstance(text, str):
        return ""
    value = unicodedata.normalize("NFKC", text).lower().replace("-", " ").replace("_", " ")
    value = _SPACE.sub(" ", value).strip()
    # Strip leading/trailing characters that are not letters or digits ("STOP!!", "yes 👍").
    start, end = 0, len(value)
    while start < end and not value[start].isalnum():
        start += 1
    while end > start and not value[end - 1].isalnum():
        end -= 1
    value = value[start:end]
    # Inner punctuation between words ("yes, please") becomes a space.
    value = "".join(ch if (ch.isalnum() or ch == " ") else " " for ch in value)
    return _SPACE.sub(" ", value).strip()


def classify_text(text: Any) -> str | None:
    """``opt_out`` / ``opt_in_again`` / ``affirm`` / ``decline`` for an exact phrase, else None."""
    value = normalise(text)
    if not value or len(value) > 40:
        return None
    if value in OPT_OUT_PHRASES:
        return "opt_out"
    if value in OPT_IN_AGAIN_PHRASES:
        return "opt_in_again"
    if value in AFFIRM_PHRASES:
        return "affirm"
    if value in DECLINE_PHRASES:
        return "decline"
    return None


def button_action(event: dict[str, Any]) -> str | None:
    """What a tap means for consent: ``affirm`` / ``decline`` / ``opt_out``, or None."""
    action_id = str(event.get("action_id") or "")
    if action_id == BUTTON_YES:
        return "affirm"
    if action_id == BUTTON_NO:
        return "decline"
    if event.get("action_type") == "template_button" and (
        normalise(event.get("action_title")) in OPT_OUT_BUTTONS
        or normalise(action_id) in OPT_OUT_BUTTONS
    ):
        return "opt_out"
    return None


# --------------------------------------------------------------------------- wording
def _who(business_name: Any) -> str:
    name = str(business_name or "").strip()
    return name[:80] if name else "us"


def prompt_text(business_name: Any) -> str:
    return (
        f"Would you like to receive order updates and occasional offers from "
        f"{_who(business_name)} here on WhatsApp? You can reply STOP at any time to stop them."
    )


def opted_out_text(business_name: Any) -> str:
    return (
        f"Done, you're unsubscribed. You won't receive updates or offers from "
        f"{_who(business_name)} on WhatsApp. You can still message us any time, and reply "
        "START if you change your mind."
    )


def opted_in_text(business_name: Any) -> str:
    return (
        f"Thank you! You'll receive order updates and occasional offers from "
        f"{_who(business_name)} here. Reply STOP at any time to stop them."
    )


DECLINED_TEXT = (
    "No problem, we won't send you updates or offers. You can still message us any time."
)


def stale_text(business_name: Any, state: dict[str, str | None]) -> str:
    """Reply to a tap on an old question: nothing changed; say where things stand."""
    if "opted_out" in state.values():
        return (
            f"That question has closed, so nothing was changed. You're unsubscribed from "
            f"updates and offers from {_who(business_name)}. Reply START if you'd like them."
        )
    if "opted_in" in state.values():
        return (
            f"That question has closed, so nothing was changed. You're receiving updates and "
            f"offers from {_who(business_name)}. Reply STOP at any time to stop them."
        )
    return "That question has closed, so nothing was changed. You can still message us any time."


# --------------------------------------------------------------------------- storage
def latest_state(settings: Settings, tenant_id: str, customer_id: str) -> dict[str, str | None]:
    """Latest recorded consent per category (None = nothing recorded)."""
    state: dict[str, str | None] = {category: None for category in CATEGORIES}
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select distinct on (category) category, status "
            "from public.customer_messaging_consents "
            "where customer_id = %s and tenant_id = app.current_tenant_id() "
            "order by category, recorded_at desc, (status = 'opted_out') desc, id",
            (customer_id,),
        )
        for category, status in cursor.fetchall():
            state[str(category)] = str(status)
    return state


def _insert_choice(cursor: Any, customer_id: str, status: str, source: str) -> None:
    for category in CATEGORIES:
        cursor.execute(
            "insert into public.customer_messaging_consents "
            "(tenant_id, customer_id, category, status, source, recorded_by) "
            "values (app.current_tenant_id(), %s, %s, %s, %s, null)",
            (customer_id, category, status, source),
        )


def _clean_source(status: str | None, source: str) -> str:
    if status not in (None, "opted_in", "opted_out"):
        raise ValueError("status must be opted_in or opted_out")
    source = source.strip()[:300]
    if len(source) < 3:
        raise ValueError("source is required")
    return source


def record_self_service(
    settings: Settings, tenant_id: str, customer_id: str, status: str, source: str
) -> None:
    """Record the customer's own choice for every category, in one transaction."""
    if status is None:
        raise ValueError("status must be opted_in or opted_out")
    source = _clean_source(status, source)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        _insert_choice(cursor, customer_id, status, source)


def answer_prompt(
    settings: Settings,
    tenant_id: str,
    customer_id: str,
    conversation_id: str,
    *,
    answer: str,
    status: str | None,
    source: str,
    context_id: str | None = None,
    typed: bool = False,
) -> bool:
    """Answer an open opt-in question, atomically; False when there is none to answer.

    The question is closed (``payload.answer`` set) and the choice recorded in ONE
    transaction, and the UPDATE is the check: two answers racing for the same question
    serialise on its row and the second finds it already answered. So a "No thanks" closes
    the question even though it records no consent row, and a late, duplicated or crossing
    tap can never override it, a newer STOP/START, or any other later choice.

    * A tap (``typed=False``) must name the question through WhatsApp's ``context.id``.
    * A typed YES / NO answers only the latest outbound message here, and only if that is
      a question sent within ``PROMPT_ANSWER_DAYS``.
    Either way the question must have reached the customer (or have an unknown outcome),
    and no consent may have been recorded since it was asked.
    """
    if answer not in ("yes", "no"):
        raise ValueError("answer must be yes or no")
    source = _clean_source(status, source)
    if typed:
        target = (
            "m.id = (select id from public.messages "
            "        where conversation_id = %s and tenant_id = app.current_tenant_id() "
            "        and direction = 'outbound' order by created_at desc, id desc limit 1) "
            "and m.created_at > now() - make_interval(days => %s)"
        )
        target_params: tuple[Any, ...] = (conversation_id, PROMPT_ANSWER_DAYS)
    else:
        if not context_id:
            return False
        target = (
            "m.conversation_id = %s and m.direction = 'outbound' "
            "and m.provider_message_id = %s"
        )
        target_params = (conversation_id, context_id)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "update public.messages m "
            "set payload = m.payload || jsonb_build_object('answer', %s::text, "
            "                                              'answered_at', now()::text) "
            f"where m.tenant_id = app.current_tenant_id() and {target} "
            "and m.payload ->> 'kind' = %s and coalesce(m.payload ->> 'answer', '') = '' "
            f"and {_DELIVERED_OR_UNKNOWN} and {_UNANSWERED} "
            "returning m.id",
            (answer, *target_params, PROMPT_KIND, SUPPRESSED_CODE, customer_id),
        )
        if cursor.fetchone() is None:
            return False
        if status:
            _insert_choice(cursor, customer_id, status, source)
    return True


def should_ask(settings: Settings, tenant_id: str, customer_id: str, conversation_id: str) -> bool:
    """Ask only customers with no recorded choice who were never asked in this conversation."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select exists (select 1 from public.customer_messaging_consents "
            "               where customer_id = %s and tenant_id = app.current_tenant_id()) "
            "    or exists (select 1 from public.messages "
            "               where conversation_id = %s and tenant_id = app.current_tenant_id() "
            "               and direction = 'outbound' and payload ->> 'kind' = %s "
            f"               and {_DELIVERED_OR_UNKNOWN.replace('m.', '')})",
            (customer_id, conversation_id, PROMPT_KIND, SUPPRESSED_CODE),
        )
        row = cursor.fetchone()
    return not (row and row[0])


def turn_completed_purchase(response: Any) -> bool:
    """The AI turn confirmed an order or issued a quotation."""
    if isinstance(getattr(response, "quotation", None), dict):
        return True
    for entry in getattr(response, "tool_results", ()) or ():
        if isinstance(entry, dict) and entry.get("tool") == "confirm_order" and entry.get("ok"):
            return True
    return False
