"""Restock notifications (0057): "tell me when it is available again", per product.

* ``maybe_offer`` -- after the bot answered a customer who named a product whose every active
  option is out of stock, ask once (two reply buttons). A row ``offered`` is created first so
  the buttons can carry its id; if the question was not delivered the row is cancelled.
* ``handle_tap`` -- Yes: ``subscribed`` with the tap's WhatsApp id as consent evidence.
  No thanks: ``declined`` (not asked again for this product for 30 days). Cancel: ``cancelled``.
  A tap is honoured only for the customer's own row, in the right state.
* ``send_next`` (the pump) -- a ``subscribed`` row whose product is available now is the
  restock event (rows are only created while the product is unavailable). Holds are decided
  BEFORE the claim and leave the row ``subscribed`` with a reason; after the claim the send
  goes through the dispatch boundary with a guard that re-reads the opt-out and the product's
  availability under the conversation lock. Sent once: ``notified`` is final.

Consent (decision RS-CONSENT, design section 3.5): the product-specific tap is the opt-in for
that one notification. It does not need, and does not grant, the general marketing opt-in.
``restock_send_blocker`` is used ONLY here; every other template send keeps
``message_templates.send_blocker``. Any recorded opt-out blocks.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from saas import plans, quotation_intent
from saas.catalogue import CatalogueService
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import automations
from . import broadcasts
from . import quotation_followups
from . import message_templates as templates
from .validation import ServiceError

logger = logging.getLogger(__name__)

KIND = "restock"
PREFIX = "restock.v1."
OFFER_KIND = "restock_offer"
OFFER_VALID_DAYS = 7
DECLINE_QUIET_DAYS = 30
EXPIRE_DAYS = 90
HOLD_MINUTES = 60
STUCK_CLAIM_MINUTES = 10
_BUTTON_RE = re.compile(r"^restock\.v1\.(yes|no|cancel)\.([0-9a-f-]{36})$")
STATUS_LABELS = {"offered": "Awaiting the customer's choice", "subscribed": "Subscribed",
                 "sending": "Notification being sent", "notified": "Notification sent",
                 "declined": "Declined", "cancelled": "Cancelled", "failed": "Notification failed",
                 "unknown": "Outcome unknown", "expired": "Expired"}

_AVAILABLE_SQL = (
    "exists (select 1 from public.products p join public.product_variants v "
    "  on v.product_id = p.id and v.tenant_id = p.tenant_id "
    "  where p.id = {product} and p.tenant_id = app.current_tenant_id() and p.is_active "
    "  and v.is_active and v.availability in ('IN_STOCK', 'MADE_TO_ORDER'))"
)


@dataclass(frozen=True)
class Result:
    subscription_id: str | None
    outcome: str  # idle | sent | held | skipped | cancelled | failed | unknown | waiting
    reason: str | None = None


def offer_text(product: str) -> str:
    return (f"{product} is currently out of stock. Would you like me to notify you here "
            "when it is available again?")


def offer_buttons(subscription_id: str) -> list[dict[str, str]]:
    return [{"id": f"{PREFIX}yes.{subscription_id}", "title": "Yes, notify me"},
            {"id": f"{PREFIX}no.{subscription_id}", "title": "No thanks"}]


def notice_text(first_name: str, product: str, business: str) -> str:
    return (f"Good news, {first_name}: {product} is available again at {business}. "
            "Reply here if you would like to order.")


def parse_button(action_id: Any) -> tuple[str, str] | None:
    match = _BUTTON_RE.match(str(action_id or ""))
    return (match.group(1), match.group(2)) if match else None


# --------------------------------------------------------------------------- offer
def unavailable_product(products: list[dict[str, Any]], text: str) -> dict[str, Any] | None:
    """The first product the text names whose every active option is out of stock."""
    by_name = {str(p.get("name")): p for p in products}
    for item in quotation_intent.match_items(text or "", products).items:
        product = by_name.get(item["product_name"])
        variants = (product or {}).get("variants") or []
        if variants and all(str(v.get("availability") or "").upper() == "OUT_OF_STOCK"
                            for v in variants):
            return product
    return None


def maybe_offer(settings: Settings, tenant_id: str, *, conversation: dict[str, Any] | None,
                customer: dict[str, Any] | None, channel: dict[str, Any], channel_id: str,
                phone_number_id: str, customer_key: str, text: str,
                dispatch: Callable[..., Any], send_buttons: Callable[..., str]) -> str | None:
    """Offer a restock notification after the turn's own reply. Never raises."""
    from . import customers  # noqa: PLC0415

    if not conversation or not customer or not text:
        return None
    if not (settings.messaging_automations_enabled and settings.whatsapp_send_enabled):
        return None  # never promise a notification this server cannot send
    subscription_id: str | None = None
    dispatched = False
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            if not plans.worker_allows_in(cursor, plans.AUTOMATIONS, what="restock offer"):
                return None  # a plan without automations never promises a notification
            if not automations.load(cursor, KIND)["enabled"]:
                return None
        products = CatalogueService(tenant_id, settings.app_database_url).list_active_products()
        product = unavailable_product(products, text)
        if product is None:
            return None
        customer_id, conversation_id = str(customer["id"]), str(conversation["id"])
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            if automations.opted_out(cursor, customer_id):
                return None
            # Offer policy (explicit): never while an alert is open or an offer is pending;
            # not for DECLINE_QUIET_DAYS after the customer said no, cancelled, ignored the
            # offer or let an alert expire. After a successful notification (or an offer that
            # never reached them, or a staff cancellation) a later stock-out may be offered
            # again: offers are only ever made when the customer asks about the product.
            cursor.execute(
                "select exists (select 1 from public.restock_subscriptions "
                "where tenant_id = app.current_tenant_id() and customer_id = %s "
                "and product_id = %s and (status in ('subscribed', 'sending') "
                "  or (status = 'offered' and created_at > now() - make_interval(days => %s)) "
                "  or (updated_at > now() - make_interval(days => %s) and ("
                "        status in ('declined', 'expired') "
                "        or (status = 'cancelled' and coalesce(reason, '') in ('customer', 'expired'))))))",
                (customer_id, product["id"], OFFER_VALID_DAYS + DECLINE_QUIET_DAYS,
                 DECLINE_QUIET_DAYS))
            if cursor.fetchone()[0]:
                return None
            # An unanswered offer older than that quiet period is closed first.
            cursor.execute(
                "update public.restock_subscriptions set status = 'cancelled', reason = 'expired', "
                "updated_at = now() where tenant_id = app.current_tenant_id() and customer_id = %s "
                "and product_id = %s and status = 'offered'", (customer_id, product["id"]))
            cursor.execute(
                "insert into public.restock_subscriptions (tenant_id, customer_id, conversation_id, "
                "channel_id, product_id) values (app.current_tenant_id(), %s, %s, %s, %s) "
                "on conflict (tenant_id, customer_id, product_id) "
                "where status in ('offered', 'subscribed', 'sending') do nothing returning id",
                (customer_id, conversation_id, channel_id, product["id"]))
            created = cursor.fetchone()
            if created is None:
                return None
            subscription_id = str(created[0])
            automations.record_event(cursor, KIND, "offered", subject_id=subscription_id,
                                     detail={"product_id": str(product["id"])})
        body = offer_text(str(product["name"]))
        buttons = offer_buttons(subscription_id)
        row = customers.save_message(
            settings, tenant_id, channel_id, conversation_id, direction="outbound",
            sender_type="assistant", message_type="interactive", body_text=body,
            payload={"kind": OFFER_KIND, "subscription_id": subscription_id, "text": body,
                     "buttons": [b["id"] for b in buttons]})
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute("update public.restock_subscriptions set offer_message_id = %s "
                           "where id = %s and tenant_id = app.current_tenant_id()",
                           (str(row["id"]), subscription_id))
        dispatched = True
        try:
            outcome = dispatch(
                settings, tenant_id=tenant_id, conversation_id=conversation_id,
                message_row_id=str(row["id"]), sender_type="assistant",
                send=lambda: send_buttons(
                    settings, phone_number_id=phone_number_id, tenant_id=tenant_id,
                    credentials_ref=channel.get("credentials_ref"), recipient=customer_key,
                    body=body, buttons=buttons))
            kind = outcome.kind
        except Exception as error:  # noqa: BLE001 - the customer may have it: keep it open
            kind = "sent" if getattr(error, "sent_wamid", None) else "unknown"
        if kind in ("failed", "suppressed"):
            with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
                cursor.execute(
                    "update public.restock_subscriptions set status = 'cancelled', "
                    "reason = 'offer_not_delivered', updated_at = now() where id = %s "
                    "and tenant_id = app.current_tenant_id() and status = 'offered'",
                    (subscription_id,))
                automations.record_event(cursor, KIND, "cancelled", subject_id=subscription_id,
                                         reason="offer_not_delivered", detail={"dispatch": kind})
        return kind
    except Exception as error:  # noqa: BLE001 - optional follow-up, never breaks the turn
        if not automations._schema_missing(error):  # noqa: SLF001
            logger.error("Restock offer not sent tenant=%s error=%s", tenant_id,
                         type(error).__name__)
        if subscription_id is not None and not dispatched:
            _cancel_undelivered_offer(settings, tenant_id, subscription_id, "prepare_failed")
        return None


def _cancel_undelivered_offer(settings: Settings, tenant_id: str, subscription_id: str,
                              stage: str) -> None:
    """The question never reached dispatch: close the row so it cannot block later offers."""
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(
                "update public.restock_subscriptions set status = 'cancelled', "
                "reason = 'offer_not_delivered', updated_at = now() where id = %s "
                "and tenant_id = app.current_tenant_id() and status = 'offered'",
                (subscription_id,))
            if cursor.rowcount:
                automations.record_event(cursor, KIND, "cancelled", subject_id=subscription_id,
                                         reason="offer_not_delivered", detail={"dispatch": stage})
    except Exception as error:  # noqa: BLE001 - best effort; the offer expires on its own
        logger.error("Restock offer clean-up failed tenant=%s error=%s", tenant_id,
                     type(error).__name__)


# --------------------------------------------------------------------------- taps
def handle_tap(settings: Settings, tenant_id: str, *, customer_id: str, action: str,
               subscription_id: str, evidence_message_id: str) -> str:
    """Apply the customer's tap. Returns the reply text (nothing changes for a foreign,
    stale or repeated tap)."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select s.status, s.created_at > now() - make_interval(days => %s), p.name "
            "from public.restock_subscriptions s join public.products p "
            "  on p.id = s.product_id and p.tenant_id = s.tenant_id "
            "where s.id = %s and s.tenant_id = app.current_tenant_id() and s.customer_id = %s "
            "for update of s", (OFFER_VALID_DAYS, subscription_id, customer_id))
        found = cursor.fetchone()
        if found is None:
            return "Sorry, that request is no longer available."
        status, fresh, product = found
        if action == "yes" and status == "offered" and fresh:
            if automations.opted_out(cursor, customer_id):
                return ("You're unsubscribed from our messages, so we can't notify you. "
                        "Reply START if you'd like messages from us again.")
            cursor.execute(
                "update public.restock_subscriptions set status = 'subscribed', "
                "consented_at = now(), evidence_message_id = %s, next_check_at = now(), "
                "updated_at = now() where id = %s and tenant_id = app.current_tenant_id()",
                (evidence_message_id[:200], subscription_id))
            automations.record_event(cursor, KIND, "subscribed", subject_id=subscription_id,
                                     detail={"evidence_message_id": evidence_message_id[:200]})
            return (f"Done. We'll message you here when {product} is available again. "
                    "Reply STOP at any time to stop messages from us.")
        # A "No thanks" is honoured even on an old offer: it can only mean fewer messages.
        if action == "no" and status == "offered":
            cursor.execute("update public.restock_subscriptions set status = 'declined', "
                           "updated_at = now() where id = %s and tenant_id = "
                           "app.current_tenant_id()", (subscription_id,))
            automations.record_event(cursor, KIND, "declined", subject_id=subscription_id)
            return "No problem, we won't notify you about it."
        if action == "cancel" and status == "subscribed":
            cursor.execute("update public.restock_subscriptions set status = 'cancelled', "
                           "reason = 'customer', updated_at = now() where id = %s "
                           "and tenant_id = app.current_tenant_id()", (subscription_id,))
            automations.record_event(cursor, KIND, "cancelled", subject_id=subscription_id,
                                     reason="customer")
            return f"Done. We won't notify you about {product}."
        if status in ("subscribed", "sending"):
            return f"You're already on the list for {product}. We'll message you when it's available."
        return "That request has closed, so nothing was changed."


def cancel_button(subscription_id: str) -> list[dict[str, str]]:
    return [{"id": f"{PREFIX}cancel.{subscription_id}", "title": "Cancel this alert"}]


def cancel_by_staff(settings: Settings, tenant_id: str, user_id: str, subscription_id: str) -> None:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "update public.restock_subscriptions set status = 'cancelled', reason = 'staff', "
            "updated_at = now() where id = %s and tenant_id = app.current_tenant_id() "
            "and status in ('offered', 'subscribed') returning id", (subscription_id,))
        if cursor.fetchone() is None:
            raise ServiceError("This alert is not active (it may be sending or finished).", 409)
        automations.record_event(cursor, KIND, "cancelled", subject_id=subscription_id,
                                 reason="staff", actor=user_id)


# --------------------------------------------------------------------------- sending
def restock_send_blocker(template: dict[str, Any], *, channel_id: str, opted_out: bool,
                         subscription: dict[str, Any]) -> str | None:
    """RS-CONSENT: may this restock template go to this subscriber now? (None = yes).

    The product-specific tap is the consent; the general MARKETING opt-in is neither needed
    nor granted. Used ONLY for restock notifications.
    """
    if template.get("status") != "approved" or template.get("meta_status") not in templates.SENDABLE_META:
        return "template_unavailable"
    if str(template.get("channel_id")) != str(channel_id):
        return "template_unavailable"
    if opted_out:
        return "opted_out"
    if subscription.get("status") != "sending" or not subscription.get("consented_at") \
            or not subscription.get("evidence_message_id"):
        return "no_consent"
    if (template.get("meta_category") or template.get("category")) not in ("MARKETING", "UTILITY"):
        return "template_unavailable"
    return None


_COLUMNS = ("id", "customer_id", "conversation_id", "channel_id", "product_id", "status",
            "consented_at", "evidence_message_id", "message_id")
_SELECT = "select " + ", ".join(f"s.{c}" for c in _COLUMNS) + " from public.restock_subscriptions s"


def _fence(claim: datetime | None) -> tuple[str, tuple[Any, ...]]:
    """With a claim: only while that claim still owns the row (see send_next)."""
    if claim is None:
        return "", ()
    return " and status = 'sending' and attempted_at = %s", (claim,)


def _hold(cursor: Any, sub: dict[str, Any], reason: str, *, until: datetime | None = None,
          immediate: bool = False, claim: datetime | None = None) -> None:
    """Back to ``subscribed``; re-checked at ``until``, at once (``immediate``, database
    clock) or after HOLD_MINUTES."""
    fence, args = _fence(claim)
    cursor.execute(
        "update public.restock_subscriptions set status = 'subscribed', blocked_reason = %s, "
        "next_check_at = case when %s then now() "
        "  else coalesce(%s, now() + make_interval(mins => %s)) end, attempted_at = null, "
        "message_id = null, updated_at = now() where id = %s "
        "and tenant_id = app.current_tenant_id()" + fence,
        (reason, immediate, until, HOLD_MINUTES, sub["id"], *args))
    if cursor.rowcount == 0:
        return
    cursor.execute(
        "select 1 from public.automation_events where tenant_id = app.current_tenant_id() "
        "and subject_id = %s and event = 'held' and reason = %s "
        "and created_at > now() - interval '1 day' limit 1", (sub["id"], reason))
    if cursor.fetchone() is None:  # one audit row per hold reason per day, not per pass
        automations.record_event(cursor, KIND, "held", subject_id=str(sub["id"]), reason=reason)


def _finish(cursor: Any, sub: dict[str, Any], status: str, reason: str | None = None,
            detail: dict[str, Any] | None = None, *, claim: datetime | None = None) -> None:
    fence, args = _fence(claim)
    cursor.execute(
        "update public.restock_subscriptions set status = %s, reason = %s, blocked_reason = null, "
        "notified_at = case when %s = 'notified' then now() else notified_at end, "
        "updated_at = now() where id = %s and tenant_id = app.current_tenant_id()" + fence,
        (status, reason, status, sub["id"], *args))
    if cursor.rowcount == 0:
        return
    automations.record_event(cursor, KIND, status, subject_id=str(sub["id"]), reason=reason,
                             detail=detail)


def expire_and_release(cursor: Any) -> None:
    cursor.execute(
        "update public.restock_subscriptions set status = 'expired', reason = 'expired', "
        "updated_at = now() where tenant_id = app.current_tenant_id() and status = 'subscribed' "
        "and consented_at < now() - make_interval(days => %s) returning id", (EXPIRE_DAYS,))
    for (sub_id,) in cursor.fetchall():
        automations.record_event(cursor, KIND, "expired", subject_id=str(sub_id), reason="expired")
    cursor.execute(_SELECT + " where s.tenant_id = app.current_tenant_id() and s.status = 'sending' "
                   "and s.attempted_at < now() - make_interval(mins => %s) for update skip locked",
                   (STUCK_CLAIM_MINUTES,))
    for values in cursor.fetchall():
        sub = dict(zip(_COLUMNS, values, strict=True))
        if sub["message_id"] is None:
            # Never reached dispatch (see quotation_followups.expire_stuck).
            quotation_followups.abandon_orphans(cursor, "restock_notice", "subscription_id",
                                                str(sub["id"]))
            _hold(cursor, sub, "claim_released", immediate=True)
            continue
        cursor.execute("select provider_message_id, delivery_status from public.messages "
                       "where id = %s and tenant_id = app.current_tenant_id()", (sub["message_id"],))
        message = cursor.fetchone()
        if message and message[0]:
            _finish(cursor, sub, "notified")
        elif message and message[1] == "failed":
            _finish(cursor, sub, "failed", "not_delivered")
        else:
            _finish(cursor, sub, "unknown")


def _guard_reason(cursor: Any, sub: dict[str, Any], template_id: str | None, *,
                  message_id: str, claim: datetime) -> str | None:
    """Under the dispatch lock: re-read what can change between the claim and the send."""
    cursor.execute("select status from public.restock_subscriptions where id = %s "
                   "and tenant_id = app.current_tenant_id() for update", (sub["id"],))
    current = cursor.fetchone()
    if current is None or current[0] != "sending":
        return "cancelled"
    # Locked for the rest of the dispatch; a released-and-reclaimed row is not ours any more.
    if not quotation_followups.owns_claim(cursor, "restock_subscriptions", str(sub["id"]),
                                          message_id, claim):
        return quotation_followups.CLAIM_LOST
    if not automations.load(cursor, KIND)["enabled"]:
        return "automation_off"
    if automations.opted_out(cursor, str(sub["customer_id"])):
        return "opted_out"
    cursor.execute("select " + _AVAILABLE_SQL.format(product="%s"), (sub["product_id"],))
    if not cursor.fetchone()[0]:
        return "product_unavailable"
    if template_id is None and not automations.window_open(cursor, str(sub["customer_id"]),
                                                           str(sub["channel_id"])):
        # A free-form notice is only allowed inside the 24-hour window: if it closed since
        # the claim, hold and let the next pass use the assigned template instead.
        return "window_closed"
    if template_id:
        cursor.execute("select status, meta_status from public.whatsapp_templates where id = %s "
                       "and tenant_id = app.current_tenant_id()", (template_id,))
        found = cursor.fetchone()
        if found is None or found[0] != "approved" or found[1] not in templates.SENDABLE_META:
            return "template_unavailable"
    return None


def send_next(settings: Settings, tenant_id: str, *, send_text: Callable[..., str],
              send_template: Callable[..., str], dispatch: Callable[..., Any],
              now: datetime | None = None) -> Result:
    """Handle at most ONE restock notification for this tenant."""
    from . import customers  # noqa: PLC0415
    from . import quotation_followups  # noqa: PLC0415

    zone = broadcasts.tenant_zone(settings, tenant_id)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        # ``now`` is injectable for tests only; production always uses the database clock.
        now = now or quotation_followups.db_now(cursor)
        expire_and_release(cursor)
        cursor.execute(_SELECT + " where s.tenant_id = app.current_tenant_id() "
                       "and s.status = 'subscribed' and s.next_check_at <= now() and "
                       + _AVAILABLE_SQL.format(product="s.product_id")
                       + " order by s.consented_at, s.id limit 1 for update of s skip locked")
        values = cursor.fetchone()
        if values is None:
            return Result(None, "idle")
        sub = dict(zip(_COLUMNS, values, strict=True))
        sub_id = str(sub["id"])
        if not plans.worker_allows_in(cursor, plans.AUTOMATIONS, what="restock notification"):
            # Settled, not deferred: the status check has no 'skipped', so the row is closed as
            # 'cancelled' with the plan reason and a 'skipped' audit event. An upgrade later
            # never revives it into a send.
            _finish(cursor, sub, "cancelled", plans.SKIP_REASON)
            automations.record_event(cursor, KIND, "skipped", subject_id=sub_id,
                                     reason=plans.SKIP_REASON)
            return Result(sub_id, "skipped", plans.SKIP_REASON)
        automation = automations.load(cursor, KIND)
        if not automation["enabled"]:
            _hold(cursor, sub, "automation_off")
            return Result(sub_id, "held", "automation_off")
        if automations.opted_out(cursor, str(sub["customer_id"])):
            _finish(cursor, sub, "cancelled", "opted_out")
            return Result(sub_id, "cancelled", "opted_out")
        conversation_id = quotation_followups._target_conversation(  # noqa: SLF001
            cursor, {"step": 2, "customer_id": sub["customer_id"], "channel_id": sub["channel_id"],
                     "conversation_id": sub["conversation_id"]})
        cursor.execute("select ai_mode from public.conversations where id = %s "
                       "and tenant_id = app.current_tenant_id()", (conversation_id,))
        mode = cursor.fetchone()
        if mode is None or mode[0] != "ai_active":
            _hold(cursor, sub, "staff_handling")
            return Result(sub_id, "held", "staff_handling")
        if broadcasts.in_quiet_hours(now, zone):
            wake = quotation_followups._next_morning(settings, tenant_id, now)  # noqa: SLF001
            _hold(cursor, sub, "quiet_hours", until=wake)
            return Result(sub_id, "held", "quiet_hours")
        in_window = automations.window_open(cursor, str(sub["customer_id"]), str(sub["channel_id"]))
        template = None
        if not in_window:
            template, reason = automations.assigned_template(settings, tenant_id, automation,
                                                             str(sub["channel_id"]))
            if template is not None:
                reason = restock_send_blocker(
                    template, channel_id=str(sub["channel_id"]), opted_out=False,
                    subscription={**sub, "status": "sending"})
            if reason is not None:
                _hold(cursor, sub, reason)
                held = reason
            else:
                held = None
        else:
            held = None
        if held is None:
            # attempted_at is the claim's fencing token (see quotation_followups.send_next).
            cursor.execute("update public.restock_subscriptions set status = 'sending', "
                           "attempted_at = now(), blocked_reason = null, updated_at = now() "
                           "where id = %s and tenant_id = app.current_tenant_id() "
                           "returning attempted_at", (sub_id,))
            claim = cursor.fetchone()[0]
            sub["status"] = "sending"
            cursor.execute("select p.name, cu.name, cu.wa_id from public.products p join "
                           "public.customers cu on cu.id = %s and cu.tenant_id = p.tenant_id "
                           "where p.id = %s and p.tenant_id = app.current_tenant_id()",
                           (sub["customer_id"], sub["product_id"]))
            product_name, customer_name, wa_id = cursor.fetchone()
            cursor.execute("select phone_number_id, credentials_ref from public.tenant_channels "
                           "where id = %s and tenant_id = app.current_tenant_id()",
                           (sub["channel_id"],))
            channel = cursor.fetchone()
    if held is not None:
        if held == "template_unavailable":
            automations.flag_attention(
                settings, tenant_id, KIND, "Restock notifications are waiting: the 24-hour window "
                "has closed and no approved restock template is assigned.")
        return Result(sub_id, "held", held)

    name = automations.first_name(customer_name)
    business = automations.business_name(settings, tenant_id)
    try:
        if not wa_id or channel is None:
            raise ServiceError("no_number", 409)
        if template is None:
            body, message_type, extra = notice_text(name, product_name, business), "text", {}
            values: dict[str, str] = {}
        else:
            values = {"customer_name": name, "product_name": str(product_name),
                      "business_name": business}
            needed = set(templates.placeholders(template.get("header_text"))
                         + templates.placeholders(template["body_text"]))
            values = {k: v for k, v in values.items() if k in needed}
            preview = templates.render_preview(template, values)
            body = "\n".join(p for p in (preview["header"], preview["body"], preview["footer"]) if p)
            message_type = "template"
            extra = {"template": {"id": str(template["id"]), "name": template["name"],
                                  "language": template["language"], "values": values}}
        message = customers.save_message(
            settings, tenant_id, str(sub["channel_id"]), conversation_id, direction="outbound",
            sender_type="assistant", message_type=message_type, body_text=body,
            payload={"kind": "restock_notice", "subscription_id": sub_id,
                     "consent_basis": f"restock_subscription:{sub_id}",
                     "evidence_message_id": sub["evidence_message_id"], **extra})
        message_id = str(message["id"])
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute("update public.restock_subscriptions set message_id = %s where id = %s "
                           "and tenant_id = app.current_tenant_id() and status = 'sending' "
                           "and message_id is null and attempted_at = %s",
                           (message_id, sub_id, claim))
            linked = cursor.rowcount == 1
            if not linked:
                quotation_followups.abandon_message(cursor, message_id)
        if not linked:
            return Result(sub_id, "stopped", quotation_followups.CLAIM_LOST)
    except Exception as error:  # noqa: BLE001 - nothing was sent
        logger.error("Restock notification preparation failed tenant=%s id=%s error=%s",
                     tenant_id, sub_id, type(error).__name__)
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            _finish(cursor, sub, "failed", "no_number" if str(error) == "no_number"
                    else "prepare_failed", claim=claim)
        return Result(sub_id, "failed", "prepare_failed")

    phone_number_id, credentials_ref = channel
    if template is None:
        def send() -> str:
            return send_text(settings, phone_number_id=str(phone_number_id), tenant_id=tenant_id,
                             credentials_ref=credentials_ref, recipient=wa_id, text=body)
    else:
        def send() -> str:
            return send_template(settings, phone_number_id=str(phone_number_id),
                                 tenant_id=tenant_id, credentials_ref=credentials_ref,
                                 recipient=wa_id, template=template, values=values)
    template_id = str(template["id"]) if template is not None else None
    try:
        outcome = dispatch(settings, tenant_id=tenant_id, conversation_id=conversation_id,
                           message_row_id=message_id, sender_type="assistant", send=send,
                           guard=lambda cursor: _guard_reason(cursor, sub, template_id,
                                                              message_id=message_id, claim=claim))
    except Exception as error:  # noqa: BLE001
        wamid = getattr(error, "sent_wamid", None)
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            if isinstance(error, ServiceError) and error.status == 409 and not wamid:
                cursor.execute("update public.messages set error_code = 'automation_retry' "
                               "where id = %s and tenant_id = app.current_tenant_id() "
                               "and provider_message_id is null", (message_id,))
                _hold(cursor, sub, "busy", immediate=True, claim=claim)
                return Result(sub_id, "waiting", "busy")
            _finish(cursor, sub, "notified" if wamid else "unknown",
                    detail={"message_id": message_id}, claim=claim)
        return Result(sub_id, "sent" if wamid else "unknown")
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        detail = {"message_id": message_id, "template_id": template_id,
                  "consent_basis": f"restock_subscription:{sub_id}",
                  "evidence_message_id": sub["evidence_message_id"]}
        if outcome.kind == "sent":
            _finish(cursor, sub, "notified", detail=detail, claim=claim)
            return Result(sub_id, "sent")
        if outcome.kind in ("blocked", "suppressed"):
            reason = "staff_handling" if outcome.kind == "suppressed" else (
                outcome.error_message or "blocked")
            if reason == quotation_followups.CLAIM_LOST:
                return Result(sub_id, "stopped", reason)        # another worker owns it now
            if reason == "cancelled":
                return Result(sub_id, "cancelled", "cancelled")  # cancelled meanwhile: leave it
            if reason == "opted_out":
                _finish(cursor, sub, "cancelled", "opted_out", claim=claim)
                return Result(sub_id, "cancelled", "opted_out")
            if reason in ("product_unavailable", "window_closed"):
                # Re-evaluated on the next pass (a template may be used once the window closed).
                _hold(cursor, sub, reason, immediate=True, claim=claim)
            else:
                _hold(cursor, sub, reason, claim=claim)
            return Result(sub_id, "held", reason)
        if outcome.kind == "failed":
            _finish(cursor, sub, "failed", "not_delivered",
                    {**detail, "error_code": outcome.error_code}, claim=claim)
            return Result(sub_id, "failed", outcome.error_code)
        _finish(cursor, sub, "unknown", detail=detail, claim=claim)
        return Result(sub_id, "unknown")
