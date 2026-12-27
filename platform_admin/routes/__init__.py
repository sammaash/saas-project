"""HTTP routes. No SQL and no business rules here: routes call services."""

from __future__ import annotations

import dataclasses
import logging
import io
from typing import Any, Callable
import re
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import (
    Blueprint,
    Flask,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    Response,
    render_template,
    request,
    send_file,
    session,
    url_for,
)

from .. import csrf
from saas import handover as handover_store
from saas import usage
from ..auth import AuthError
from ..authz import admin_required, clear_admin_session, context
from ..services import catalogue as catalogue_service
from ..services import operational_alerts as operational_alerts_service
from ..services import catalogue_import as catalogue_import_service
from ..services import bot_config as bot_config_service
from ..services import bookings as bookings_admin_service
from ..services import channels as channel_service
from ..services import channel_access_key as access_key_service
from ..services import channel_activation as activation_service
from ..services import customers as customer_service
from ..services import coexistence as coexistence_service
from ..services import feedback as feedback_service
from ..services import identity as identity_service
from ..services import conversation_control
from ..services import quotation_followups
from ..services import restock as restock_service
from ..services import hot_lead_takeover
from ..services import response_times as response_times_service
from ..services import booking_reminders as booking_reminders_service
from ..services import automations as automations_service
from ..services import starter_templates as starter_service
from ..services import message_templates as message_templates_service
from ..services import degraded as degraded_service
from ..services import handover as handover_service
from ..services import human_request as human_request_service
from ..services import members as members_service
from ..services import menu as menu_service
from ..services import message_templates as message_templates_service
from ..services import messaging_consent
from ..services import menu_simulator as menu_simulator_service
from ..services import outbound_dispatch
from ..services import playground as playground_service
from ..services import booking_flow as booking_flow_service
from ..services import quotation_flow
from ..services import catalogue_ask as catalogue_ask_service
from ..services import menu_quote
from ..services import quote_order as quote_order_service
from ..services import whatsapp_catalogue as whatsapp_catalogue_service
from ..services import quotations as quotation_service
from ..services import audit_export as audit_export_service
from ..services import tenant_config
from ..services import tenants as tenant_service
from ..services import ai_photos
from ..services import product_images
from ..services import whatsapp as whatsapp_service
from ..services.validation import ServiceError
from saas import db_errors
from saas import paging
from saas import output_safety
from saas import quotation_intent
from saas.bot import BotResponseEngine, ConversationTurn, TenantBotContextLoader
from saas import quotations as saas_quotations

auth_bp = Blueprint("auth", __name__)
admin_bp = Blueprint("admin", __name__)
whatsapp_bp = Blueprint("whatsapp", __name__)

GENERIC_LOGIN_ERROR = "Invalid email or password."
logger = logging.getLogger("platform_admin.playground")


def _send_ai_reply(settings, *, channel: dict, phone_number_id: str, tenant_id: str,
                   recipient: str, text: str, image_url: str | None = None,
                   menu_button: bool = False, staff_button: bool = False,
                   product_card: dict | None = None) -> str:
    """The AI's reply as text (with the T1052 Menu button when ``menu_button``), or as a picture
    with the reply as its caption when a grounded product photo applies. A picture Meta definitely refuses falls back to the same text in the
    same turn; an ambiguous outcome is raised, never resent. Logs name only the image's host."""
    text = whatsapp_service.markdown_to_whatsapp(text)  # the one place AI text leaves for WhatsApp
    common = dict(phone_number_id=phone_number_id, tenant_id=tenant_id,
                  credentials_ref=channel.get("credentials_ref"), recipient=recipient)
    if product_card and not staff_button:
        # T1055: a WhatsApp single-product card (the reply is its body) for a grounded product of a
        # linked, synced catalogue. A definite refusal falls through to the photo / text below in
        # the same turn; an ambiguous outcome is raised, never resent.
        try:
            return whatsapp_catalogue_service.send_catalogue_reply(
                settings, tenant_id, {**channel, "phone_number_id": phone_number_id}, recipient,
                kind="spm", link=product_card["link"], retailer=product_card["retailer"], body=text)
        except whatsapp_service.WhatsAppSendError as error:
            if error.ambiguous:
                raise
            logger.warning("AI product card refused; sending text tenant=%s code=%s", tenant_id,
                           error.provider_code or error.http_status)
        except (ServiceError, ValueError) as error:
            logger.warning("AI product card unavailable; sending text tenant=%s error=%s",
                           tenant_id, type(error).__name__)
    if image_url and not staff_button:  # a T1056 staff offer needs its button, so no photo
        try:
            return whatsapp_service.send_image(settings, image_url=image_url, caption=text, **common)
        except whatsapp_service.WhatsAppSendError as error:
            if error.ambiguous:
                raise
            logger.warning("AI product photo refused; sending text tenant=%s host=%s code=%s",
                           tenant_id, product_images.url_host(image_url),
                           error.provider_code or error.http_status)
        except (ServiceError, ValueError) as error:
            logger.warning("AI product photo unavailable; sending text tenant=%s host=%s error=%s",
                           tenant_id, product_images.url_host(image_url), type(error).__name__)
    return _send_ai_text(settings, channel=channel, phone_number_id=phone_number_id,
                         tenant_id=tenant_id, recipient=recipient, text=text,
                         menu_button=menu_button, staff_button=staff_button)


def _send_menu_image(settings, channel: dict, phone_number_id: str, tenant_id: str,
                     recipient: str, reply: "menu_service.MenuReply", body: str):
    """Send a button reply with the product photo in its header.

    Returns the send result, or ``None`` when the picture was definitely refused so the caller
    falls back in the same turn. An ambiguous outcome (timeout, 5xx) is never retried: the
    message may already be delivered. Logs name only the image's host, never the link.
    """
    host = product_images.url_host(reply.image_url)
    try:
        wamid = whatsapp_service.send_buttons(
            settings,
            phone_number_id=phone_number_id,
            tenant_id=tenant_id,
            credentials_ref=channel.get("credentials_ref"),
            recipient=recipient,
            body=body,
            buttons=list(reply.buttons),
            header=reply.header,
            footer=reply.footer,
            header_image_url=reply.image_url,
        )
        return menu_service.MenuSendResult("sent", wamid=wamid)
    except whatsapp_service.WhatsAppSendError as error:
        if error.ambiguous:
            logger.warning("Ambiguous product-photo send; not resending tenant=%s code=%s",
                           tenant_id, error.provider_code or error.http_status)
            return menu_service.MenuSendResult(
                "uncertain", error_code=error.provider_code or "ambiguous_send",
                error_message=(error.provider_message or "WhatsApp outcome unknown")[:500])
        logger.warning("Product photo refused; sending without it tenant=%s host=%s code=%s",
                       tenant_id, host, error.provider_code or error.http_status)
    except (ServiceError, ValueError) as error:
        logger.warning("Product photo unavailable; sending without it tenant=%s host=%s error=%s",
                       tenant_id, host, type(error).__name__)
    except Exception as error:  # noqa: BLE001 - outcome unknown; never resend
        logger.exception("Unexpected product-photo send failure tenant=%s host=%s", tenant_id, host)
        return menu_service.MenuSendResult("uncertain", error_code="menu_send_exception",
                                           error_message=type(error).__name__)
    return None


def _send_menu_reply(
    settings,
    channel: dict,
    phone_number_id: str,
    tenant_id: str,
    recipient: str,
    reply: "menu_service.MenuReply",
) -> "menu_service.MenuSendResult":
    """Try the native shape, then fall back to text only when it is safe.

    A definite rejection (4xx, builder error, sending disabled) means Meta did not accept
    the interactive message, so a text fallback cannot duplicate it. A timeout, reset,
    5xx or malformed response is *ambiguous*: the message may already be delivered, so no
    fallback is attempted and the caller must record an uncertain outcome.
    """
    if reply.kind == "flow" and reply.flow:
        return _send_flow_reply(settings, channel, phone_number_id, tenant_id, recipient, reply)
    for part in reply.parts:
        # T1063: extra text messages (every FAQ at once, or an FAQ answer) go first, in order;
        # the reply itself is always the last message. A failed part stops the sequence.
        sent = _send_text_result(settings, channel, phone_number_id, tenant_id, recipient, part)
        if sent.outcome != "sent":
            return sent
    body = reply.body or reply.text
    if reply.kind == "buttons" and reply.image_url and len(body) <= 1024:
        with_image = _send_menu_image(settings, channel, phone_number_id, tenant_id, recipient,
                                      reply, body)
        if with_image is not None:
            return with_image
        # Meta (or our builder) refused the picture: carry on exactly as before photos
        # existed, in the same turn (the same buttons without the image, then text).
        reply = dataclasses.replace(reply, image_url=None)
    interactive = reply.kind in ("list", "buttons", "mpm", "spm") and len(body) <= 1024
    if interactive:
        try:
            if reply.kind in ("mpm", "spm"):
                # T1055: a WhatsApp catalogue message. Any definite rejection falls through to the
                # text reply below (the same fallback the list shape has); an ambiguous outcome
                # is never resent.
                commerce = reply.commerce
                if not commerce:
                    raise ValueError("Catalogue message without its details.")
                wamid = whatsapp_catalogue_service.send_catalogue_reply(
                    settings, tenant_id, {**channel, "phone_number_id": phone_number_id}, recipient,
                    kind=reply.kind, link=commerce["link"], header=commerce.get("header", ""),
                    body=commerce.get("body", ""), sections=commerce.get("sections"),
                    retailer=commerce.get("retailer"), footer=reply.footer)
            elif reply.kind == "list":
                wamid = whatsapp_service.send_list(
                    settings,
                    phone_number_id=phone_number_id,
                    tenant_id=tenant_id,
                    credentials_ref=channel.get("credentials_ref"),
                    recipient=recipient,
                    body=body,
                    button_text=reply.button_text,
                    sections=list(reply.sections),
                    header=reply.header,
                    footer=reply.footer,
                )
            else:
                wamid = whatsapp_service.send_buttons(
                    settings,
                    phone_number_id=phone_number_id,
                    tenant_id=tenant_id,
                    credentials_ref=channel.get("credentials_ref"),
                    recipient=recipient,
                    body=body,
                    buttons=list(reply.buttons),
                    header=reply.header,
                    footer=reply.footer,
                )
            return menu_service.MenuSendResult("sent", wamid=wamid)
        except whatsapp_service.WhatsAppSendError as error:
            if error.ambiguous:
                logger.warning(
                    "Ambiguous interactive send; not resending tenant=%s kind=%s code=%s",
                    tenant_id,
                    reply.kind,
                    error.provider_code or error.http_status,
                )
                return menu_service.MenuSendResult(
                    "uncertain",
                    error_code=error.provider_code or "ambiguous_send",
                    error_message=(error.provider_message or "WhatsApp outcome unknown")[:500],
                )
            logger.warning(
                "Interactive send rejected; using text tenant=%s kind=%s code=%s",
                tenant_id,
                reply.kind,
                error.provider_code or error.http_status,
            )
        except (ServiceError, ValueError) as error:
            logger.warning(
                "Interactive send unavailable; using text tenant=%s kind=%s error=%s",
                tenant_id,
                reply.kind,
                type(error).__name__,
            )
        except Exception as error:  # noqa: BLE001 - outcome is unknown; never resend
            logger.exception(
                "Unexpected interactive send failure tenant=%s kind=%s",
                tenant_id,
                reply.kind,
            )
            return menu_service.MenuSendResult(
                "uncertain",
                error_code="menu_send_exception",
                error_message=type(error).__name__,
            )
    return _send_text_result(
        settings, channel, phone_number_id, tenant_id, recipient, reply.text
    )


def _send_text_result(
    settings, channel: dict, phone_number_id: str, tenant_id: str, recipient: str, text: str
) -> "menu_service.MenuSendResult":
    """Send one plain-text message and classify the outcome (sent / failed / uncertain)."""
    try:
        wamid = whatsapp_service.send_text(
            settings,
            phone_number_id=phone_number_id,
            tenant_id=tenant_id,
            credentials_ref=channel.get("credentials_ref"),
            recipient=recipient,
            text=text,
        )
        return menu_service.MenuSendResult("sent", wamid=wamid)
    except whatsapp_service.WhatsAppSendError as error:
        return menu_service.MenuSendResult(
            "uncertain" if error.ambiguous else "failed",
            error_code=error.provider_code
            or ("ambiguous_send" if error.ambiguous else "menu_delivery_failed"),
            error_message=(error.provider_message or type(error).__name__)[:500],
        )
    except ServiceError as error:
        return menu_service.MenuSendResult(
            "failed",
            error_code=type(error).__name__,
            error_message=str(getattr(error, "message", error))[:500],
        )
    except ValueError as error:
        return menu_service.MenuSendResult(
            "failed", error_code="invalid_text", error_message=str(error)[:500]
        )
    except Exception as error:  # noqa: BLE001 - outcome is unknown; never resend
        logger.exception("Unexpected text send failure tenant=%s", tenant_id)
        return menu_service.MenuSendResult(
            "uncertain",
            error_code="menu_send_exception",
            error_message=type(error).__name__,
        )


def _send_flow_reply(
    settings, channel: dict, phone_number_id: str, tenant_id: str, recipient: str,
    reply: "menu_service.MenuReply",
) -> "menu_service.MenuSendResult":
    """Send a WhatsApp Flow message; a definite failure falls back to the text menu (T1063).

    The fallback is logged, never shown to the customer as an error. An ambiguous outcome (the
    message may already be delivered) is never followed by a second message.
    """
    try:
        wamid = whatsapp_service.send_flow(
            settings,
            phone_number_id=phone_number_id,
            tenant_id=tenant_id,
            credentials_ref=channel.get("credentials_ref"),
            recipient=recipient,
            body=reply.body or reply.text,
            flow_id=str(reply.flow["flow_id"]),
            cta=reply.button_text,
            screen=str(reply.flow["screen"]),
            flow_token=secrets.token_urlsafe(16),
        )
        return menu_service.MenuSendResult("sent", wamid=wamid)
    except whatsapp_service.WhatsAppSendError as error:
        if error.ambiguous:
            logger.warning("Ambiguous Flow send; not resending tenant=%s code=%s", tenant_id,
                           error.provider_code or error.http_status)
            return menu_service.MenuSendResult(
                "uncertain", error_code=error.provider_code or "ambiguous_send",
                error_message=(error.provider_message or "WhatsApp outcome unknown")[:500])
        logger.warning("Flow send rejected; using the text menu tenant=%s code=%s", tenant_id,
                       error.provider_code or error.http_status)
    except (ServiceError, ValueError) as error:
        logger.warning("Flow send unavailable; using the text menu tenant=%s error=%s",
                       tenant_id, type(error).__name__)
    except Exception as error:  # noqa: BLE001 - outcome is unknown; never resend
        logger.exception("Unexpected Flow send failure tenant=%s", tenant_id)
        return menu_service.MenuSendResult(
            "uncertain", error_code="menu_send_exception", error_message=type(error).__name__)
    if reply.fallback is None:
        return menu_service.MenuSendResult(
            "failed", error_code="flow_send_failed", error_message="Flow could not be sent")
    sent = _send_menu_reply(settings, channel, phone_number_id, tenant_id, recipient,
                            reply.fallback)
    return dataclasses.replace(sent, fallback_reply=reply.fallback)


def _record_menu_outbound(
    settings,
    tenant_id: str,
    channel_id: str,
    conversation_id: str | None,
    inbound_message_id: str,
    reply: "menu_service.MenuReply",
    message_key: str | None = None,
    reply_to: str | None = None,
    extra_payload: dict | None = None,
) -> tuple[dict | None, str]:
    """Record the outbound intent before sending, reusing the existing message service.

    Returns ``(row, state)`` where state is one of:
    ``new`` (safe to send), ``already_sent`` (do not send), ``ambiguous`` (do not send),
    ``unavailable`` (could not record; send anyway, without delivery correlation).

    ``reply_to`` replaces the inbound id as the correlation key for a SECOND outbound message
    to the same inbound message (the first-contact menu), which the one-reply-per-inbound
    unique index would otherwise refuse; the same key also makes that message idempotent.
    """
    if not conversation_id:
        return None, "unavailable"
    message_type = "interactive" if reply.kind in ("list", "buttons", "flow", "mpm", "spm") else "text"
    if reply_to:
        inbound_message_id = reply_to
    common = {
        "direction": "outbound",
        "sender_type": "assistant",
        "message_type": message_type,
        "body_text": reply.full_text,
        "payload": ({"menu": {"kind": reply.kind}} if not message_key
                    else {"menu": {"kind": reply.kind}, "message_key": message_key}),
    }
    if extra_payload:
        common["payload"] = {**common["payload"], **extra_payload}
    try:
        try:
            row = customer_service.save_message(
                settings,
                tenant_id,
                channel_id,
                conversation_id,
                reply_to_provider_message_id=inbound_message_id,
                **common,
            )
        except customer_service.SchemaOutOfDateError:
            # 0035 is not applied: keep the outbound row and receipts, lose only the
            # inbound-reply correlation and the at-most-one-reply backstop.
            logger.warning(
                "0035 not applied; recording menu reply without correlation tenant=%s",
                tenant_id,
            )
            row = customer_service.save_message(
                settings, tenant_id, channel_id, conversation_id, **common
            )
        return row, "new"
    except customer_service.DuplicateReplyError:
        try:
            existing = customer_service.find_outbound_reply(
                settings, tenant_id, channel_id, inbound_message_id
            )
        except Exception as error:  # noqa: BLE001 - do not resend on unknown state
            logger.error(
                "Duplicate menu reply lookup failed tenant=%s error=%s",
                tenant_id,
                type(error).__name__,
            )
            return None, "ambiguous"
        if existing and existing.get("provider_message_id"):
            return existing, "already_sent"
        return existing, "ambiguous"
    except Exception as error:  # noqa: BLE001 - never block a menu reply on bookkeeping
        logger.error(
            "Menu outbound intent failed tenant=%s error=%s",
            tenant_id,
            type(error).__name__,
        )
        return None, "unavailable"


def _dispatch_menu_reply(
    settings,
    *,
    channel: dict,
    phone_number_id: str,
    tenant_id: str,
    conversation: dict | None,
    customer_key: str,
    menu_reply: "menu_service.MenuReply",
    outbox_row: dict | None,
    inbound_message_id: str,
):
    """Send one recorded menu reply through the dispatch boundary.

    The provider call runs inside the conversation lock after the AI-mode
    recheck (see ``outbound_dispatch``). Suppressed replies are recorded and
    acknowledged without sending; outcomes are reported exactly as observed.
    """

    fallback_sent: list = []

    def _send() -> str:
        result = _send_menu_reply(
            settings, channel, phone_number_id, tenant_id, customer_key, menu_reply
        )
        if result.fallback_reply is not None:
            fallback_sent.append(result.fallback_reply)
        if result.outcome == "sent" and result.wamid:
            return result.wamid
        raise outbound_dispatch.SendFailed(
            result.error_code
            or ("ambiguous_send" if result.outcome == "uncertain" else "menu_delivery_failed"),
            (
                result.error_message
                or (
                    "WhatsApp outcome unknown"
                    if result.outcome == "uncertain"
                    else "Menu delivery failed"
                )
            )[:500],
            ambiguous=result.outcome == "uncertain",
        )

    outcome = outbound_dispatch.dispatch_reply(
        settings,
        tenant_id=tenant_id,
        conversation_id=str(conversation["id"]) if conversation else None,
        message_row_id=str(outbox_row["id"]) if (outbox_row or {}).get("id") else None,
        sender_type="assistant",
        send=_send,
        notice=bool(getattr(menu_reply, "notice", False)),
    )
    if fallback_sent and (outbox_row or {}).get("id"):
        # T1063: the Flow was refused and the text menu went instead; make the history say so.
        try:
            customer_service.record_menu_fallback(
                settings, tenant_id, str(outbox_row["id"]),
                kind=fallback_sent[-1].kind, body_text=fallback_sent[-1].full_text)
        except Exception as error:  # noqa: BLE001 - history detail only; the send is done
            logger.warning("Could not record Flow fallback tenant=%s error=%s", tenant_id,
                           type(error).__name__)
    if outcome.kind == "suppressed":
        whatsapp_service.update_event(
            settings, tenant_id, inbound_message_id, "failed", "ai_reply_suppressed"
        )
        return jsonify(ok=True, menu=True, suppressed=True)
    if outcome.kind == "sent":
        whatsapp_service.update_event(
            settings,
            tenant_id,
            inbound_message_id,
            "processed",
            response_message_id=outcome.wamid,
        )
        return jsonify(ok=True, menu=True, delivery="sent")
    whatsapp_service.update_event(
        settings,
        tenant_id,
        inbound_message_id,
        "failed",
        "menu_delivery_uncertain" if outcome.kind == "unknown" else (outcome.error_code or "menu_delivery_failed"),
    )
    return jsonify(ok=True, menu=True, delivery="uncertain" if outcome.kind == "unknown" else "failed")


CART_ORDER_FAILED_TEXT = (
    "Sorry, we couldn't process your cart just now. Nothing was charged. Please reply STAFF and "
    "a person from our team will help you."
)


def _cart_order_turn(settings, cart: dict) -> bool:
    """One WhatsApp cart order (T1055). True when it belonged to a linked catalogue (handled now or
    already handled), False to let the delivery be ignored as before.

    Idempotent on the WhatsApp message id: the event claim stops a redelivery, and the quotation /
    order carry the same id as their own idempotency key. Prices are recomputed from Samma's
    catalogue in ``whatsapp_catalogue.process_cart_order``; the cart's prices are never read.
    """
    channel = whatsapp_service.resolve_channel(settings, cart["phone_number_id"])
    if channel is None:
        return False
    tenant_id = str(channel["tenant_id"])
    channel_id = str(channel["channel_id"])
    if whatsapp_catalogue_service.cart_link_for(settings, tenant_id, channel_id, cart["catalog_id"]) is None:
        return False
    if not whatsapp_service.claim_event(settings, tenant_id, channel_id, cart["message_id"],
                                        cart["customer_key"]):
        return True  # a redelivery: already handled
    customer = customer_service.get_or_create_customer(
        settings, tenant_id, channel_id, cart["customer_key"], **_identity_args(cart))
    # The stored message keeps the key Meta sent; the order and the reply use the customer's
    # canonical key (the phone once known), exactly as every other webhook message does.
    cart = _canonical_event(cart, customer)
    conversation = customer_service.get_or_create_conversation(
        settings, tenant_id, customer["id"], channel_id)
    count = sum(i.get("quantity") or 0 for i in cart["items"] if isinstance(i.get("quantity"), int))
    customer_service.save_message(
        settings, tenant_id, channel_id, str(conversation["id"]), direction="inbound",
        sender_type="customer", provider_message_id=cart["message_id"], message_type="interactive",
        body_text=f"{whatsapp_catalogue_service.ORDER_NOTE_TITLE}: {count} item(s)"
                  + (f" - {cart['note']}" if cart.get("note") else ""),
        payload={"cart_order": {"catalog_id": cart["catalog_id"], "lines": len(cart["items"])}})
    document = menu_service.load_document(settings, tenant_id) or {}
    try:
        result = whatsapp_catalogue_service.process_cart_order(
            settings, tenant_id, message_id=cart["message_id"], customer_wa_id=cart["customer_key"],
            customer_name=(customer or {}).get("name") or cart.get("profile_name"),
            items=cart["items"],
            quotations_on=saas_quotations.quotations_enabled(document.get("configuration")))
        text = result["text"]
    except Exception as error:  # noqa: BLE001 - the customer still gets an honest answer
        logger.error("Cart order processing failed tenant=%s type=%s", tenant_id, type(error).__name__)
        text = CART_ORDER_FAILED_TEXT
    reply = menu_service._text(text)
    outbox_row, outbox_state = _record_menu_outbound(
        settings, tenant_id, channel_id, str(conversation["id"]), cart["message_id"], reply)
    if outbox_state in ("already_sent", "ambiguous"):
        return True
    _dispatch_menu_reply(
        settings, channel=channel, phone_number_id=cart["phone_number_id"], tenant_id=tenant_id,
        conversation=conversation, customer_key=cart["customer_key"], menu_reply=reply,
        outbox_row=outbox_row, inbound_message_id=cart["message_id"])
    return True


QUOTATION_FAILED_TEXT = (
    "I'm sorry — I couldn't create the quotation just now. Nothing was charged and no "
    "order was placed. Please try again, or reply STAFF and our team will help."
)
QUOTATION_PDF_FAILED_TEXT = (
    "I couldn't send the quotation PDF just now. Please try again shortly, or reply "
    "STAFF and our team will send it to you."
)


def _deliver_quotation_pdf(
    settings,
    *,
    tenant_id: str,
    channel: dict,
    channel_id: str | None,
    conversation: dict | None,
    customer_key: str,
    quotation: dict,
    inbound_message_id: str,
    caption: str | None = None,
    pdf: bytes | None = None,
    idempotency_key: str | None = None,
    sender_type: str = "assistant",
    phone_number_id: str | None = None,
) -> dict:
    """Send a persisted quotation as a WhatsApp document.

    The delivery row is claimed **before** anything is uploaded or sent. A replay
    therefore finds the existing row: a ``sent`` or ``uncertain`` attempt is never
    repeated, and only a definite ``failed`` attempt is retried.

    The document is the stored PDF (migration 0044), rendered from the quotation
    snapshot once; a document message row is recorded before the send so the inbox
    shows it and Meta's delivered/read/failed receipts reach it. ``sent`` is recorded
    only with the WhatsApp message id. With sending disabled nothing is uploaded and the
    attempt is recorded as ``failed / sending_disabled`` (shown as "Not sent").
    """
    quotation_id = str(quotation.get("id"))
    try:
        claim = saas_quotations.begin_delivery(
            settings,
            tenant_id,
            quotation_id=quotation_id,
            conversation_id=str(conversation["id"]) if conversation else None,
            channel_id=channel_id,
            customer_wa_id=customer_key,
            idempotency_key=idempotency_key
            or saas_quotations.delivery_key(quotation_id, inbound_message_id),
        )
    except Exception as error:  # noqa: BLE001 - never fail the webhook on bookkeeping
        logger.error(
            "Quotation delivery claim failed tenant=%s error=%s",
            tenant_id,
            type(error).__name__,
        )
        return {"outcome": "unavailable"}
    if not claim.get("should_send"):
        return {"outcome": "already", "status": claim.get("status")}

    delivery_id = str(claim["row"]["id"])
    filename = f"{quotation.get('quotation_number') or 'quotation'}.pdf"
    # The webhook's resolved channel carries no phone number id (the inbound event
    # does); a tenant_channels row (portal resend) carries it as a column.
    phone_id = phone_number_id or (channel or {}).get("phone_number_id")
    if not phone_id:
        saas_quotations.finish_delivery(
            settings,
            tenant_id,
            delivery_id,
            status="failed",
            error_code="channel_unavailable",
            error_message="No WhatsApp phone number id for this channel.",
        )
        return {"outcome": "failed", "error": "channel_unavailable"}
    if pdf is None:
        try:
            # Built from the persisted quotation and its saved line snapshots only, and
            # stored once: a later download returns exactly these bytes.
            pdf = quotation_service.store_pdf(settings, tenant_id, quotation)
        except Exception as error:  # noqa: BLE001
            logger.error(
                "Quotation PDF rendering failed tenant=%s error=%s",
                tenant_id,
                type(error).__name__,
            )
            saas_quotations.finish_delivery(
                settings,
                tenant_id,
                delivery_id,
                status="failed",
                error_code="pdf_render_failed",
                error_message=f"PDF rendering failed ({type(error).__name__})",
            )
            return {"outcome": "failed", "error": "pdf_render_failed"}

    if not settings.whatsapp_send_enabled:
        saas_quotations.finish_delivery(
            settings,
            tenant_id,
            delivery_id,
            status="failed",
            error_code="sending_disabled",
            error_message="WhatsApp sending is disabled in this environment.",
        )
        return {"outcome": "failed", "error": "sending_disabled"}

    media_id = None
    try:
        media_id = whatsapp_service.upload_media(
            settings,
            phone_number_id=phone_id,
            tenant_id=tenant_id,
            credentials_ref=channel.get("credentials_ref"),
            filename=filename,
            mime_type="application/pdf",
            content=pdf,
        )
    except whatsapp_service.WhatsAppSendError as error:
        status = "uncertain" if error.ambiguous else "failed"
        saas_quotations.finish_delivery(
            settings,
            tenant_id,
            delivery_id,
            status=status,
            media_id=media_id,
            error_code=error.provider_code
            or ("ambiguous_send" if error.ambiguous else "document_rejected"),
            error_message=(error.provider_message or type(error).__name__)[:500],
        )
        logger.warning(
            "Quotation media upload %s tenant=%s code=%s",
            status,
            tenant_id,
            error.provider_code or error.http_status,
        )
        return {"outcome": status}
    except Exception as error:  # noqa: BLE001 - the outcome is unknown; never resend
        saas_quotations.finish_delivery(
            settings,
            tenant_id,
            delivery_id,
            status="uncertain",
            media_id=media_id,
            error_code="document_send_exception",
            error_message=type(error).__name__,
        )
        logger.exception("Quotation media upload failed tenant=%s", tenant_id)
        return {"outcome": "uncertain"}

    document_payload = {
        "document": {"filename": filename, "media_id": media_id},
        "quotation_id": quotation_id,
        "quotation_number": quotation.get("quotation_number"),
    }
    document_row = None
    if conversation:
        try:
            document_row = customer_service.save_message(
                settings,
                tenant_id,
                channel_id,
                str(conversation["id"]),
                direction="outbound",
                sender_type=sender_type,
                message_type="document",
                body_text=filename,
                payload=document_payload,
            )
        except Exception as error:  # noqa: BLE001 - recorded after the send instead
            logger.error(
                "Quotation document intent not recorded tenant=%s error=%s",
                tenant_id,
                type(error).__name__,
            )

    def _send_document() -> str:
        try:
            return whatsapp_service.send_document(
                settings,
                phone_number_id=phone_id,
                tenant_id=tenant_id,
                credentials_ref=channel.get("credentials_ref"),
                recipient=customer_key,
                media_id=media_id,
                filename=filename,
                caption=caption,
            )
        except whatsapp_service.WhatsAppSendError as error:
            raise outbound_dispatch.SendFailed(
                error.provider_code
                or ("ambiguous_send" if error.ambiguous else "document_rejected"),
                (error.provider_message or type(error).__name__)[:500],
                ambiguous=error.ambiguous,
            ) from error
        except Exception as error:  # noqa: BLE001 - outcome unknown; never resend
            raise outbound_dispatch.SendFailed(
                "document_send_exception", type(error).__name__, ambiguous=True
            ) from error

    # The document send is a customer-facing send: it runs through the dispatch
    # boundary (conversation lock + AI-mode recheck) like every other. A staff resend
    # (sender_type="staff") is allowed while the AI is paused, like a staff reply.
    try:
        outcome = outbound_dispatch.dispatch_reply(
            settings,
            tenant_id=tenant_id,
            conversation_id=str(conversation["id"]) if conversation else None,
            message_row_id=str(document_row["id"]) if (document_row or {}).get("id") else None,
            sender_type=sender_type,
            send=_send_document,
        )
    except Exception as error:  # noqa: BLE001
        wamid = getattr(error, "sent_wamid", None)
        if not wamid:
            # Raised before the provider call (busy conversation, lost connection): the
            # send callback converts every provider failure into an outcome, so no
            # document reached WhatsApp. A definite, retryable failure.
            saas_quotations.finish_delivery(
                settings,
                tenant_id,
                delivery_id,
                status="failed",
                media_id=media_id,
                error_code="document_dispatch_error",
                error_message=type(error).__name__,
            )
            logger.error(
                "Quotation document dispatch failed tenant=%s error=%s",
                tenant_id,
                type(error).__name__,
            )
            return {"outcome": "failed", "error": "document_dispatch_error"}
        # WhatsApp accepted it; only our record failed. Record the wamid on the ledger.
        saas_quotations.finish_delivery(
            settings,
            tenant_id,
            delivery_id,
            status="sent",
            media_id=media_id,
            provider_message_id=wamid,
        )
        return {"outcome": "sent", "wamid": wamid, "media_id": media_id, "recorded": False}
    if outcome.kind == "suppressed":
        saas_quotations.finish_delivery(
            settings,
            tenant_id,
            delivery_id,
            status="failed",
            media_id=media_id,
            error_code="ai_reply_suppressed",
            error_message="Suppressed: automation is paused for this conversation",
        )
        return {"outcome": "suppressed"}
    if outcome.kind != "sent":
        status = "uncertain" if outcome.kind == "unknown" else "failed"
        saas_quotations.finish_delivery(
            settings,
            tenant_id,
            delivery_id,
            status=status,
            media_id=media_id,
            error_code=(outcome.error_code or "")[:40] or None,
            error_message=(outcome.error_message or "")[:500] or None,
        )
        logger.warning(
            "Quotation document send %s tenant=%s code=%s",
            status,
            tenant_id,
            outcome.error_code,
        )
        return {"outcome": status}
    wamid = outcome.wamid

    try:
        saas_quotations.finish_delivery(
            settings,
            tenant_id,
            delivery_id,
            status="sent",
            media_id=media_id,
            provider_message_id=wamid,
        )
    except Exception as error:  # noqa: BLE001 - the document already reached Meta
        logger.error(
            "UNRECORDED OUTBOUND: quotation document delivery persistence failed "
            "tenant=%s delivery=%s wamid=%s error=%s",
            tenant_id,
            delivery_id,
            wamid,
            type(error).__name__,
        )
    if conversation and document_row is None:
        try:
            customer_service.save_message(
                settings,
                tenant_id,
                channel_id,
                str(conversation["id"]),
                direction="outbound",
                sender_type=sender_type,
                provider_message_id=wamid,
                message_type="document",
                body_text=filename,
                payload=document_payload,
                delivery_status="sent",
            )
        except Exception as error:  # noqa: BLE001 - the document already reached Meta
            logger.error(
                "Quotation document history failed tenant=%s wamid=%s error=%s",
                tenant_id,
                wamid,
                type(error).__name__,
            )
    return {"outcome": "sent", "wamid": wamid, "media_id": media_id}


@whatsapp_bp.get("/webhooks/whatsapp")
def whatsapp_verify():
    settings = context().settings
    if (
        request.args.get("hub.mode") != "subscribe"
        or request.args.get("hub.verify_token") != settings.whatsapp_verify_token
        or not settings.whatsapp_verify_token
    ):
        return "Forbidden", 403
    challenge = request.args.get("hub.challenge")
    return challenge if challenge else ("Bad Request", 400)


def _identity_args(event: dict) -> dict:
    """Extra ``get_or_create_customer`` arguments: the verified phone <-> BSUID pair, if any.

    The pair exists only when Meta's structured webhook fields carried both identifiers for this
    sender (``whatsapp.parse_event``). Without one the call is exactly the pre-link call.
    """
    link = event.get("link")
    if not isinstance(link, dict):
        return {}
    return {"link": {**link, "message_id": event.get("message_id")}}


def _canonical_event(event: dict, customer: Any) -> dict:
    """``event`` with ``customer_key`` set to the resolved customer's canonical key.

    A username message from a customer already linked to a phone arrives as a BSUID but belongs
    to the phone's customer; every later step (menu, orders, quotations, replies) uses the
    customer's own key so they find that customer's records and reply to the phone.
    """
    key = customer.get("wa_id") if isinstance(customer, dict) else None
    if not isinstance(key, str) or not key or key == event.get("customer_key"):
        return event
    return {**event, "customer_key": key}


def _touch_conversation(settings, tenant_id: str, conversation: dict | None) -> None:
    if not conversation:
        return
    try:
        customer_service.update_conversation_activity(
            settings, tenant_id, str(conversation["id"])
        )
    except Exception as error:  # noqa: BLE001 - non-fatal
        db_errors.note(error, "touch")
        logger.error(
            "Conversation activity refresh failed tenant=%s error=%s",
            tenant_id,
            type(error).__name__,
        )


def _automation_state(settings, tenant_id: str, conversation: dict | None):
    """``(ai_mode, needs_attention)`` for the gate; ``("unavailable", False)`` on error.

    No conversation row (persistence failed) keeps the pre-existing behaviour: the
    dispatch boundary has nothing to lock either, so ``("ai_active", False)``.
    """
    if not conversation:
        return "ai_active", False
    try:
        state = conversation_control.get_state(settings, tenant_id, str(conversation["id"]))
    except Exception as error:  # noqa: BLE001 - fail closed below
        db_errors.note(error, "mode_read")
        logger.error(
            "Conversation state read failed tenant=%s error=%s",
            tenant_id,
            type(error).__name__,
        )
        return "unavailable", False
    return state if state is not None else ("unavailable", False)


def _skip_automation(
    settings,
    *,
    tenant_id: str,
    conversation: dict | None,
    message_id: str,
    mode: str,
    human_asked: bool,
):
    """AI is not active here: no model call, no tools, no menu, no automated reply.

    The inbound message is already stored. A fresh request for a person still raises
    the orange alert so staff notice it; nothing is sent to the customer.
    """
    if conversation and human_asked:
        try:
            conversation_control.request_human(
                settings,
                tenant_id=tenant_id,
                conversation_id=str(conversation["id"]),
                source="customer_message",
            )
        except Exception as error:  # noqa: BLE001 - the skip itself must still happen
            logger.error(
                "Human request flag failed tenant=%s error=%s", tenant_id, type(error).__name__
            )
    if conversation and mode != "unavailable":
        try:
            conversation_control.record_generation_skipped(
                settings,
                tenant_id=tenant_id,
                conversation_id=str(conversation["id"]),
                mode=mode,
                message_id=message_id,
            )
        except Exception as error:  # noqa: BLE001 - audit gap is logged, not fatal
            logger.error(
                "Suppression audit failed tenant=%s error=%s", tenant_id, type(error).__name__
            )
    whatsapp_service.update_event(
        settings,
        tenant_id,
        message_id,
        "failed",
        "ai_reply_suppressed" if mode != "unavailable" else "ai_state_unavailable",
    )
    return jsonify(ok=True, suppressed=True, stage="before_generation")


def _handle_human_request(
    settings,
    *,
    tenant_id: str,
    channel: dict,
    channel_id: str,
    phone_number_id: str,
    conversation: dict,
    customer: dict | None,
    customer_key: str,
    message_id: str,
    source: str = "customer_message",
    requested_product: str | None = None,
    acknowledgement: "str | Callable[[bool], str] | None" = None,
    ack_kind: str = "human_request_ack",
    reason: str | None = None,
    details: dict | None = None,
):
    """The customer asked for a person while AI was active.

    Also used for discount / special-pricing requests (``source="discount_request"``):
    those are human-handled too, so the AI is paused for this conversation exactly the
    same way and staff take over the negotiation.

    Order matters: pause + orange alert FIRST (under the dispatch lock), so no AI
    reply already in flight for this customer can start sending afterwards. Then the
    durable handover record and staff notification, then one platform-worded
    acknowledgement sent as a ``notice`` (the only automated send allowed while paused).
    """
    conversation_id = str(conversation["id"])
    try:
        conversation_control.request_human(
            settings,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            source=source,
        )
    except Exception as error:  # noqa: BLE001 - the dispatch recheck still guards sends
        logger.error(
            "Human request flag failed tenant=%s error=%s", tenant_id, type(error).__name__
        )
    notified = False
    try:
        document = menu_service.load_document(settings, tenant_id) or {}
        # A reason (Bookings 4b-1: "booking_request") is passed only when given, so every existing
        # caller makes exactly the call it always made.
        extra = {} if reason is None else {"reason": reason, "details": details}
        notified, _text = handover_service.request_staff_assistance(
            settings,
            tenant_id=tenant_id,
            channel=channel,
            phone_number_id=phone_number_id,
            customer_key=customer_key,
            customer=customer,
            conversation=conversation,
            message_id=message_id,
            settings_document=document,
            business_name=str(document.get("business_name") or "our team"),
            source=source,
            requested_product=requested_product,
            **extra,
        )
    except Exception as error:  # noqa: BLE001 - the inbox alert is already raised
        logger.error(
            "Staff notification for human request failed tenant=%s error=%s",
            tenant_id,
            type(error).__name__,
        )
    if callable(acknowledgement):
        # The wording follows what really happened: staff notified, or not.
        text = acknowledgement(bool(notified))
    else:
        text = acknowledgement or human_request_service.ACKNOWLEDGEMENT
    try:
        outbox_row = customer_service.save_message(
            settings,
            tenant_id,
            channel_id,
            conversation_id,
            direction="outbound",
            sender_type="system",
            message_type="text",
            body_text=text,
            payload={"text": text, "kind": ack_kind},
            reply_to_provider_message_id=message_id,
        )
    except customer_service.DuplicateReplyError:
        existing = customer_service.find_outbound_reply(
            settings, tenant_id, channel_id, message_id
        )
        already_sent = (existing or {}).get("provider_message_id")
        if already_sent:
            whatsapp_service.update_event(
                settings, tenant_id, message_id, "processed",
                response_message_id=str(already_sent),
            )
            return jsonify(ok=True, human_requested=True, duplicate_reply=True)
        whatsapp_service.update_event(
            settings, tenant_id, message_id, "failed", "ambiguous_send"
        )
        return jsonify(ok=True, human_requested=True, ambiguous=True)
    except Exception as error:  # noqa: BLE001 - still acknowledge, as the AI path does
        # The intent row could not be written. Duplicate sends stay impossible (the
        # inbound id is already claimed, so a redelivery is dropped), and the send below
        # is still gated and locked. The row is written after the send instead.
        logger.error(
            "Human-request acknowledgement intent not recorded tenant=%s message_id=%s "
            "error=%s",
            tenant_id,
            message_id,
            type(error).__name__,
        )
        outbox_row = None
    _touch_conversation(settings, tenant_id, conversation)
    try:
        outcome = outbound_dispatch.dispatch_reply(
            settings,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            message_row_id=str(outbox_row["id"]) if (outbox_row or {}).get("id") else None,
            sender_type="system",
            notice=True,
            send=lambda: whatsapp_service.send_text(
                settings,
                phone_number_id=phone_number_id,
                tenant_id=tenant_id,
                credentials_ref=channel.get("credentials_ref"),
                recipient=customer_key,
                text=text,
            ),
        )
    except Exception as error:  # noqa: BLE001
        wamid = getattr(error, "sent_wamid", None)
        if not wamid:
            raise
        # Sent, but the row could not be finalised (already logged by the boundary).
        # Keep the wamid on the event for reconciliation; a redelivery is dropped by
        # the claim, so this can never produce a second acknowledgement.
        whatsapp_service.update_event(
            settings, tenant_id, message_id, "failed", "ack_sent_unrecorded",
            response_message_id=wamid,
        )
        return jsonify(ok=True, human_requested=True, delivery="sent", recorded=False)
    if outcome.kind == "sent":
        recorded = outbox_row is not None
        if not recorded:
            # Post-send persistence, exactly like the AI path's pre-0035 fallback.
            try:
                customer_service.save_message(
                    settings,
                    tenant_id,
                    channel_id,
                    conversation_id,
                    direction="outbound",
                    sender_type="system",
                    provider_message_id=outcome.wamid,
                    message_type="text",
                    body_text=text,
                    payload={"text": text, "kind": ack_kind},
                    delivery_status="sent",
                )
                recorded = True
            except Exception as error:  # noqa: BLE001 - reported below, never hidden
                logger.error(
                    "UNRECORDED OUTBOUND: human-request acknowledgement was sent but its "
                    "message row could not be saved tenant=%s inbound=%s wamid=%s error=%s",
                    tenant_id,
                    message_id,
                    outcome.wamid,
                    type(error).__name__,
                )
        # The wamid is kept on the webhook event either way: that is the reconciliation
        # key for an acknowledgement whose message row is missing.
        whatsapp_service.update_event(
            settings,
            tenant_id,
            message_id,
            "processed",
            None if recorded else "ack_sent_unrecorded",
            response_message_id=outcome.wamid,
        )
        return jsonify(ok=True, human_requested=True, delivery="sent", recorded=recorded)
    whatsapp_service.update_event(
        settings,
        tenant_id,
        message_id,
        "failed",
        "ambiguous_send" if outcome.kind == "unknown" else (outcome.error_code or "send_failed"),
    )
    return jsonify(
        ok=True,
        human_requested=True,
        delivery="uncertain" if outcome.kind == "unknown" else "failed",
    )


PLAN_LIMIT_PAUSE_TEXT = "Thanks for your message. The team will reply shortly."
PLAN_LIMIT_REASON = "ai_paused_plan_limit"


def _plan_pause_state(settings, tenant_id: str):
    """The one place the webhook asks whether the plan has paused this tenant's AI (T1048)."""
    return usage.ai_paused(tenant_id, settings.app_database_url)


def _plan_limit_pause_turn(
    settings,
    *,
    tenant_id: str,
    channel: dict,
    channel_id: str,
    phone_number_id: str,
    conversation: dict | None,
    customer_key: str,
    message_id: str,
):
    """T1048: the model step for a tenant whose AI is paused by its plan limit.

    Returns None when the AI may answer (always, with PLAN_ENFORCEMENT off or if the counters
    cannot be read: ``usage.ai_paused`` fails open). Otherwise NO model call happens: the inbound
    message is already stored, the conversation is flagged for the team (``plan_limit``; its
    ``ai_mode`` is left alone so the AI resumes by itself), and the first time in the period the
    customer gets one polite platform-worded message through the normal dispatch boundary. That
    message is not an AI reply and is never metered. Small overshoot from concurrent messages
    near the threshold is accepted (no locking on the hot path).
    """
    state = _plan_pause_state(settings, tenant_id)
    if not state.paused:
        return None

    def done(**extra):
        whatsapp_service.update_event(settings, tenant_id, message_id, "processed",
                                      PLAN_LIMIT_REASON, **extra.pop("_kw", {}))
        return jsonify(ok=True, ai_paused=True, reason=PLAN_LIMIT_REASON, **extra)

    if conversation is None:
        return done()
    conversation_id = str(conversation["id"])
    try:
        conversation_control.flag_plan_limit(
            settings, tenant_id=tenant_id, conversation_id=conversation_id)
    except Exception as error:  # noqa: BLE001 - the pause itself must still hold
        logger.error("Plan-limit flag failed tenant=%s error=%s", tenant_id,
                     type(error).__name__)
    try:
        already = customer_service.plan_limit_pause_sent(
            settings, tenant_id, conversation_id, str(state.period))
    except Exception as error:  # noqa: BLE001 - when unsure, stay silent (never double-send)
        logger.error("Plan-limit pause lookup failed tenant=%s error=%s", tenant_id,
                     type(error).__name__)
        already = True
    if already:
        return done(message_sent=False)
    text = PLAN_LIMIT_PAUSE_TEXT
    payload = {"text": text, "kind": "plan_limit_pause", "period": state.period}
    try:
        outbox_row = customer_service.save_message(
            settings, tenant_id, channel_id, conversation_id,
            direction="outbound", sender_type="system", message_type="text", body_text=text,
            payload=payload, reply_to_provider_message_id=message_id)
    except customer_service.DuplicateReplyError:
        return done(message_sent=False)
    except Exception as error:  # noqa: BLE001 - no intent row: do not send what we cannot record
        logger.error("Plan-limit pause message not recorded tenant=%s error=%s", tenant_id,
                     type(error).__name__)
        return done(message_sent=False)
    outcome = outbound_dispatch.dispatch_reply(
        settings,
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        message_row_id=str(outbox_row["id"]) if (outbox_row or {}).get("id") else None,
        sender_type="system",
        send=lambda: whatsapp_service.send_text(
            settings,
            phone_number_id=phone_number_id,
            tenant_id=tenant_id,
            credentials_ref=channel.get("credentials_ref"),
            recipient=customer_key,
            text=text,
        ),
    )
    if outcome.kind in ("failed", "unknown"):
        # The inbound event is still PROCESSED (never failed: no webhook retry). The delivery
        # problem is already recorded on the outbound message by the dispatch boundary.
        logger.warning("Plan-limit pause message not delivered tenant=%s outcome=%s", tenant_id,
                       outcome.kind)
        return done(message_sent=False,
                    delivery="uncertain" if outcome.kind == "unknown" else "failed")
    return done(message_sent=outcome.kind == "sent", _kw={"response_message_id": outcome.wamid})


DISCOUNT_ACKNOWLEDGEMENT = (
    "Thanks for asking. Pricing changes are handled by our team, so I've passed your "
    "request to them. A member of our team will reply here as soon as they can."
)
DELIVERY_LOCATION_QUESTION = (
    "Delivery charges are calculated separately based on the delivery location. Where "
    "would you like your order delivered? Please send the area or estate name."
)
STAFF_HANDOVER_FAILED_TEXT = (
    "Sorry, I couldn't pass your request to our team automatically. Please reply "
    "\"talk to a person\" and a member of our team will take over."
)
_LOCATION_RE = re.compile(
    r"\b(?:to|in|at|around|near)\s+([A-Za-z][A-Za-z'\- ]{1,40}?)"
    r"\s*(?=[?.!,]|$|\s+(?:please|pls|today|tomorrow|area|estate)\b)",
    re.I,
)
_NOT_A_PLACE = re.compile(r"^(?:my|our|your|me|us|the|a|an|this|that|there|here|you)\b", re.I)


def _delivery_location(text: str) -> str | None:
    match = _LOCATION_RE.search(text or "")
    if not match:
        return None
    place = match.group(1).strip(" '-")
    if not place or _NOT_A_PLACE.match(place):
        return None
    return place[:80]


def _send_platform_text(
    settings,
    *,
    tenant_id: str,
    channel: dict,
    channel_id: str,
    phone_number_id: str,
    conversation: dict,
    customer_key: str,
    message_id: str,
    text: str,
    kind: str,
) -> dict:
    """Send one platform-worded reply to this inbound message (intent row first).

    Same guarantees as the AI path: the reply row is unique per inbound message, the
    send runs inside the dispatch boundary (Stage 2 pause recheck), and a reply whose
    outcome is unknown is never resent. Returns ``{"state", "wamid"}``.
    """
    conversation_id = str(conversation["id"])
    payload = {"text": text, "kind": kind}
    try:
        outbox_row = customer_service.save_message(
            settings,
            tenant_id,
            channel_id,
            conversation_id,
            direction="outbound",
            sender_type="assistant",
            message_type="text",
            body_text=text,
            payload=payload,
            reply_to_provider_message_id=message_id,
        )
    except customer_service.DuplicateReplyError:
        existing = customer_service.find_outbound_reply(
            settings, tenant_id, channel_id, message_id
        )
        already = (existing or {}).get("provider_message_id")
        return {"state": "duplicate" if already else "ambiguous", "wamid": already}
    except Exception as error:  # noqa: BLE001 - recorded after the send instead
        logger.error(
            "Platform reply intent not recorded tenant=%s message_id=%s error=%s",
            tenant_id,
            message_id,
            type(error).__name__,
        )
        outbox_row = None
    try:
        outcome = outbound_dispatch.dispatch_reply(
            settings,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            message_row_id=str(outbox_row["id"]) if (outbox_row or {}).get("id") else None,
            sender_type="assistant",
            send=lambda: whatsapp_service.send_text(
                settings,
                phone_number_id=phone_number_id,
                tenant_id=tenant_id,
                credentials_ref=channel.get("credentials_ref"),
                recipient=customer_key,
                text=text,
            ),
        )
    except Exception as error:  # noqa: BLE001
        wamid = getattr(error, "sent_wamid", None)
        if not wamid:
            logger.error(
                "Platform reply dispatch failed tenant=%s error=%s",
                tenant_id,
                type(error).__name__,
            )
            return {"state": "failed", "wamid": None, "error_code": "dispatch_error"}
        return {"state": "sent_unrecorded", "wamid": wamid}
    if outcome.kind == "sent" and outbox_row is None:
        try:
            customer_service.save_message(
                settings,
                tenant_id,
                channel_id,
                conversation_id,
                direction="outbound",
                sender_type="assistant",
                provider_message_id=outcome.wamid,
                message_type="text",
                body_text=text,
                payload=payload,
                delivery_status="sent",
            )
        except Exception as error:  # noqa: BLE001
            logger.error(
                "UNRECORDED OUTBOUND: platform reply was sent but its message row could "
                "not be saved tenant=%s inbound=%s wamid=%s error=%s",
                tenant_id,
                message_id,
                outcome.wamid,
                type(error).__name__,
            )
            return {"state": "sent_unrecorded", "wamid": outcome.wamid}
    return {
        "state": outcome.kind,
        "wamid": outcome.wamid,
        "error_code": outcome.error_code,
    }


def _record_platform_turn(
    settings, *, tenant_id: str, customer_key: str, message_id: str, customer_text: str,
    reply_text: str, sent: dict,
) -> None:
    """Keep the AI's short history in step, and close the webhook event truthfully."""
    try:
        history = whatsapp_service.conversation_history(settings, tenant_id, customer_key)
        history.extend(
            [
                {"role": "user", "text": customer_text[:1000]},
                {"role": "assistant", "text": reply_text[:1000]},
            ]
        )
        whatsapp_service.save_conversation(settings, tenant_id, customer_key, history)
    except Exception as error:  # noqa: BLE001 - history is context only
        logger.error(
            "Conversation history save failed tenant=%s error=%s",
            tenant_id,
            type(error).__name__,
        )
    state = sent.get("state")
    if state in ("sent", "duplicate"):
        whatsapp_service.update_event(
            settings, tenant_id, message_id, "processed",
            response_message_id=sent.get("wamid"),
        )
    elif state == "sent_unrecorded":
        whatsapp_service.update_event(
            settings, tenant_id, message_id, "failed", "reply_sent_unrecorded",
            response_message_id=sent.get("wamid"),
        )
    elif state == "suppressed":
        whatsapp_service.update_event(
            settings, tenant_id, message_id, "failed", "ai_reply_suppressed"
        )
    else:
        whatsapp_service.update_event(
            settings,
            tenant_id,
            message_id,
            "failed",
            "ambiguous_send"
            if state in ("unknown", "ambiguous")
            else str(sent.get("error_code") or "send_failed")[:40],
        )


def _staff_handover(
    settings, *, tenant_id: str, channel: dict, phone_number_id: str, customer_key: str,
    customer: dict | None, conversation: dict, message_id: str, source: str,
    request: str, reason: str, details: dict,
) -> bool:
    """A product handover (quotation or delivery). The AI is NOT paused for these."""
    try:
        document = menu_service.load_document(settings, tenant_id) or {}
        handover_service.request_staff_assistance(
            settings,
            tenant_id=tenant_id,
            channel=channel,
            phone_number_id=phone_number_id,
            customer_key=customer_key,
            customer=customer,
            conversation=conversation,
            message_id=message_id,
            settings_document=document,
            business_name=str(document.get("business_name") or "our team"),
            source=source,
            requested_product=request[:200],
            reason=reason,
            details=details,
        )
        return True
    except Exception as error:  # noqa: BLE001 - reply honestly instead
        logger.error(
            "Staff handover failed tenant=%s source=%s error=%s",
            tenant_id,
            source,
            type(error).__name__,
        )
        return False


def _send_quotation_step(
    settings, step, *, text: str, configuration: dict, common: dict, tenant_id: str,
    channel: dict, channel_id: str | None, phone_number_id: str, conversation: dict,
    customer: dict | None, customer_key: str, message_id: str,
):
    """Send what a quotation step decided (T1095: shared by chat text and Flow completions).

    The reply, the PDF through the delivery ledger, the follow-ups and the staff handover are
    exactly what a typed request does; only the customer's inbound text differs.
    """
    if step.kind == "single_order":
        return _send_single_order_turn(
            settings, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
            phone_number_id=phone_number_id, conversation=conversation, customer=customer,
            customer_key=customer_key, message_id=message_id)
    reply = step.text
    if step.kind == "staff":
        if not _staff_handover(
            settings, tenant_id=tenant_id, channel=channel,
            phone_number_id=phone_number_id, customer_key=customer_key,
            customer=customer, conversation=conversation, message_id=message_id,
            source="quotation_flow", request=step.request or text[:150],
            reason=step.reason or "custom_order", details=step.details,
        ):
            reply = STAFF_HANDOVER_FAILED_TEXT
    if step.kind == "quotation" and step.quotation:
        # Optional feedback line (T1035), off unless the owner switched it on.
        reply = feedback_service.with_prompt_line(reply, configuration)
    sent = _send_platform_text(settings, text=reply, kind=f"quotation_{step.kind}",
                               **common)
    delivery = None
    if step.kind == "quotation" and step.quotation:
        try:
            delivery = _deliver_quotation_pdf(
                settings,
                tenant_id=tenant_id,
                channel=channel,
                channel_id=channel_id,
                conversation=conversation,
                customer_key=customer_key,
                quotation=step.quotation,
                inbound_message_id=message_id,
                pdf=step.pdf,
                caption=f"Quotation {step.quotation.get('quotation_number')}",
                phone_number_id=phone_number_id,
            )
        except Exception as error:  # noqa: BLE001 - recorded on the ledger
            logger.error(
                "Quotation document delivery failed tenant=%s error=%s",
                tenant_id,
                type(error).__name__,
            )
            delivery = {"outcome": "failed"}
    _record_platform_turn(
        settings, tenant_id=tenant_id, customer_key=customer_key,
        message_id=message_id, customer_text=text, reply_text=reply, sent=sent,
    )
    if step.kind == "quotation" and step.quotation and sent.get("state") == "sent":
        _schedule_followups(settings, tenant_id, quotation=step.quotation,
                            delivery=delivery, conversation=conversation,
                            customer=customer, channel_id=channel_id)
        # T1099: with "Place order" on, the buttons come right after the PDF and the consent
        # question waits until an order is placed; if they could not be sent it is asked as today.
        offered = False
        if ((delivery or {}).get("outcome") == "sent"
                and saas_quotations.place_order_enabled(configuration)):
            offered = _send_quote_order_offer(
                settings, quotation=step.quotation, tenant_id=tenant_id, channel=channel,
                channel_id=channel_id, phone_number_id=phone_number_id,
                conversation=conversation, customer_key=customer_key,
                message_id=message_id) == "sent"
        if not offered:
            _maybe_ask_consent(
                settings, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
                phone_number_id=phone_number_id, conversation=conversation,
                customer=customer, customer_key=customer_key,
            )
    elif step.kind == "staff" and sent.get("state") == "sent":
        restock_service.maybe_offer(
            settings, tenant_id, conversation=conversation, customer=customer,
            channel=channel, channel_id=channel_id, phone_number_id=phone_number_id,
            customer_key=customer_key, text=text,
            dispatch=outbound_dispatch.dispatch_reply,
            send_buttons=whatsapp_service.send_buttons,
        )
    return jsonify(
        ok=True,
        quotation_step=step.kind,
        quotation_number=(step.quotation or {}).get("quotation_number"),
        reply=sent.get("state"),
        document=(delivery or {}).get("outcome"),
    )


def _send_single_order_turn(
    settings, *, tenant_id: str, channel: dict, channel_id: str, phone_number_id: str,
    conversation: dict, customer: dict | None, customer_key: str, message_id: str,
):
    """T1103: a Find my part request whose last missing detail was just answered: the price, the
    total and Place order / Talk to staff / Main menu. No quotation is issued and no PDF is sent."""
    from ..services import single_order as single_order_service  # noqa: PLC0415

    document = menu_service.load_document(settings, tenant_id) or {}
    ctx = menu_service.MenuContext(
        settings=settings, tenant_id=tenant_id, wa_id=customer_key, document=document,
        channel=channel, phone_number_id=phone_number_id, customer=customer,
        conversation=conversation, message_id=message_id)
    reply = None
    if single_order_service.mode(ctx):
        try:
            reply = single_order_service.list_reply(ctx, allow_ask=True)
        except Exception as error:  # noqa: BLE001 - the customer still gets an honest answer
            logger.error("Find my part reply failed tenant=%s error=%s", tenant_id,
                         type(error).__name__)
    if reply is None:
        reply = menu_service.MenuReply(
            text="Thanks, I've noted your part. Our team can help with the price and your "
                 "order: tap Talk to staff, or reply \"quotation\" for a quotation.",
            kind="buttons", header="Your order",
            buttons=[{"id": menu_service.make_action("staff"), "title": "Talk to staff"},
                     {"id": menu_service.make_action("main"), "title": "Main menu"}])
    return _send_menu_reply_turn(
        settings, reply, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
        phone_number_id=phone_number_id, conversation=conversation, customer=customer,
        customer_key=customer_key, message_id=message_id)


def _send_second_menu_message(
    settings, reply, *, key: str, tenant_id: str, channel: dict, channel_id: str,
    phone_number_id: str, conversation: dict, customer_key: str, message_id: str,
) -> str:
    """Send ``reply`` as a SECOND message for this inbound message (keyed ``<id>:<key>``, so a retry
    can never send it twice), through the same dispatch boundary as every customer reply. Returns
    the outcome kind (``sent`` ...) or ``already_sent`` / ``ambiguous``; never raises."""
    try:
        outbox_row, outbox_state = _record_menu_outbound(
            settings, tenant_id, channel_id, str(conversation["id"]), message_id, reply,
            reply_to=f"{message_id}:{key}")
        if outbox_state in ("already_sent", "ambiguous"):
            return outbox_state

        def _send() -> str:
            result = _send_menu_reply(
                settings, channel, phone_number_id, tenant_id, customer_key, reply)
            if result.outcome == "sent" and result.wamid:
                return result.wamid
            raise outbound_dispatch.SendFailed(
                result.error_code or ("ambiguous_send" if result.outcome == "uncertain"
                                      else "menu_delivery_failed"),
                (result.error_message or "Menu delivery failed")[:500],
                ambiguous=result.outcome == "uncertain")

        outcome = outbound_dispatch.dispatch_reply(
            settings, tenant_id=tenant_id, conversation_id=str(conversation["id"]),
            message_row_id=str(outbox_row["id"]) if (outbox_row or {}).get("id") else None,
            sender_type="assistant", send=_send)
        return outcome.kind
    except Exception as error:  # noqa: BLE001 - a follow-up message, never breaks the turn
        logger.error("Second menu message %s not sent tenant=%s error=%s", key, tenant_id,
                     type(error).__name__)
        return "failed"


def _send_quote_order_offer(settings, *, quotation: dict, tenant_id: str, channel: dict,
                            channel_id: str, phone_number_id: str, conversation: dict,
                            customer_key: str, message_id: str) -> str:
    """T1099: ONE message after the quotation PDF: Place order / Change list / Talk to staff."""
    return _send_second_menu_message(
        settings, quote_order_service.offer_reply(quotation), key="quote_order",
        tenant_id=tenant_id, channel=channel, channel_id=channel_id,
        phone_number_id=phone_number_id, conversation=conversation,
        customer_key=customer_key, message_id=message_id)


def _quote_order_text_turn(
    settings, *, tenant_id: str, channel: dict, channel_id: str, phone_number_id: str,
    conversation: dict, customer: dict | None, customer_key: str, message_id: str, text: str,
):
    """T1099: the typed words "place order" / "nataka kuorder" after a quotation, and the typed
    delivery place that follows "Delivery". None = not ours (the message goes on as today); the switch
    off, quotations off, sending off or a paused chat never get here with a different result."""
    conversation_id = str(conversation["id"])
    if not quote_order_service.is_place_order_text(text):
        try:  # only a customer who was asked for the place is read further
            row = saas_quotations.load_brief(settings, tenant_id, conversation_id)
        except Exception:  # noqa: BLE001 - quotations may be unbuilt here
            return None
        if not ((row or {}).get("brief") or {}).get(quote_order_service.PENDING_KEY):
            return None
    try:
        document = menu_service.load_document(settings, tenant_id) or {}
    except Exception as error:  # noqa: BLE001 - fall through as today
        logger.error("Order settings read failed tenant=%s error=%s", tenant_id,
                     type(error).__name__)
        return None
    if not saas_quotations.place_order_enabled(document.get("configuration")):
        return None
    ctx = menu_service.MenuContext(
        settings=settings, tenant_id=tenant_id, wa_id=customer_key, document=document,
        channel=channel, phone_number_id=phone_number_id, customer=customer,
        conversation=conversation, message_id=message_id)
    reply = quote_order_service.handle_text(ctx, text)
    if reply is None:
        return None
    return _send_menu_reply_turn(
        settings, reply, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
        phone_number_id=phone_number_id, conversation=conversation, customer=customer,
        customer_key=customer_key, message_id=message_id)


def _send_menu_reply_turn(
    settings, reply, *, tenant_id: str, channel: dict, channel_id: str, phone_number_id: str,
    conversation: dict, customer: dict | None, customer_key: str, message_id: str,
):
    """Send a menu-style reply as THE reply to this inbound message, then ask the consent question
    if the reply confirmed an order (T1099: after the order, never before)."""
    outbox_row, outbox_state = _record_menu_outbound(
        settings, tenant_id, channel_id, str(conversation["id"]), message_id, reply)
    if outbox_state == "already_sent":
        whatsapp_service.update_event(
            settings, tenant_id, message_id, "processed",
            response_message_id=(outbox_row or {}).get("provider_message_id"))
        return jsonify(ok=True, menu=True, duplicate_reply=True)
    if outbox_state == "ambiguous":
        whatsapp_service.update_event(settings, tenant_id, message_id, "failed", "ambiguous_send")
        return jsonify(ok=True, ambiguous=True)
    response = _dispatch_menu_reply(
        settings, channel=channel, phone_number_id=phone_number_id, tenant_id=tenant_id,
        conversation=conversation, customer_key=customer_key, menu_reply=reply,
        outbox_row=outbox_row, inbound_message_id=message_id)
    if getattr(reply, "consent_due", False):
        _maybe_ask_consent(
            settings, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
            phone_number_id=phone_number_id, conversation=conversation, customer=customer,
            customer_key=customer_key)
    return response


def _flow_quotation_turn(
    settings, reply, *, tenant_id: str, channel: dict, channel_id: str, phone_number_id: str,
    conversation: dict, customer: dict | None, customer_key: str, message_id: str,
    document: dict, profile_name: str | None = None,
):
    """T1095: a Flow "Get my quotation" whose item is saved in the open request.

    Continues through ``quotation_flow.run``, the one path that prices from the live catalogue
    and issues the PDF; the webhook claim already makes a repeated delivery a no-op, and the
    quotation and its delivery are keyed by this message id as well. The Flow's own text is
    never read here.
    """
    configuration = (document or {}).get("configuration") or {}
    conversation_id = str(conversation["id"])
    step = quotation_flow.run(
        settings, tenant_id=tenant_id, conversation_id=conversation_id,
        customer_key=customer_key,
        customer_name=(customer or {}).get("name") or profile_name,
        message_id=message_id, text="", provider=None,
        brief=quotation_flow.has_active_request(settings, tenant_id, conversation_id),
        flow_request=True,
    )
    if step is None:
        step = quotation_flow.FlowStep(
            "ask",
            "Thanks, I've noted your request. Tell me anything you'd like to add or change "
            "and I'll prepare your quotation. The price comes from our saved catalogue.")
    if step.kind in ("ask", "menu") and getattr(reply, "quote_lead", ""):
        step = dataclasses.replace(step, text=f"{reply.quote_lead} {step.text}")
    common = dict(
        tenant_id=tenant_id, channel=channel, channel_id=channel_id,
        phone_number_id=phone_number_id, conversation=conversation,
        customer_key=customer_key, message_id=message_id,
    )
    if step.kind == "menu":
        # An item the customer tapped earlier (T1094) still needs its quantity: ask with the
        # same quantity list as after a tap (plain text when the tenant's menu is off).
        handled = _quotation_menu_turn(
            settings, step=step, document=document, **common, customer=customer,
            conversation_id=conversation_id)
        if handled is not None:
            return handled
    return _send_quotation_step(
        settings, step, text="Flow completed: quote_request", configuration=configuration,
        common=common, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
        phone_number_id=phone_number_id, conversation=conversation, customer=customer,
        customer_key=customer_key, message_id=message_id)


def _quotation_menu_turn(
    settings, *, step, document: dict, tenant_id: str, channel: dict, channel_id: str,
    phone_number_id: str, conversation: dict, customer: dict | None, customer_key: str,
    message_id: str, conversation_id: str,
):
    """Send a ``quotation_flow`` "menu" step (T1094) the way a menu tap reply is sent. None when
    the tenant's menu is off or the screen cannot be built: the caller then sends ``step.text``."""
    if not menu_service.is_enabled(document):
        return None
    try:
        ctx = menu_service.MenuContext(
            settings=settings, tenant_id=tenant_id, wa_id=customer_key, document=document,
            channel=channel, phone_number_id=phone_number_id, customer=customer,
            conversation=conversation, message_id=message_id)
        reply = menu_quote.render_for_flow(ctx, step.details)
    except Exception as error:  # noqa: BLE001 - the plain text still answers
        logger.error("Quotation menu screen failed tenant=%s error=%s", tenant_id,
                     type(error).__name__)
        return None
    if reply is None:
        return None
    outbox_row, outbox_state = _record_menu_outbound(
        settings, tenant_id, channel_id, conversation_id, message_id, reply)
    if outbox_state == "already_sent":
        whatsapp_service.update_event(
            settings, tenant_id, message_id, "processed",
            response_message_id=(outbox_row or {}).get("provider_message_id"))
        return jsonify(ok=True, menu=True, duplicate_reply=True)
    if outbox_state == "ambiguous":
        whatsapp_service.update_event(settings, tenant_id, message_id, "failed", "ambiguous_send")
        return jsonify(ok=True, ambiguous=True)
    return _dispatch_menu_reply(
        settings, channel=channel, phone_number_id=phone_number_id, tenant_id=tenant_id,
        conversation=conversation, customer_key=customer_key, menu_reply=reply,
        outbox_row=outbox_row, inbound_message_id=message_id)


def _catalogue_ask_context(
    settings, *, tenant_id: str, channel: dict, phone_number_id: str, conversation: dict,
    customer: dict | None, customer_key: str, message_id: str,
):
    return menu_service.MenuContext(
        settings=settings, tenant_id=tenant_id, wa_id=customer_key, document={},
        channel=channel, phone_number_id=phone_number_id, customer=customer,
        conversation=conversation, message_id=message_id)


def _catalogue_ask_load(settings, tenant_id: str):
    return lambda: menu_service.load_document(settings, tenant_id) or {}


def _catalogue_ask_turn(
    settings, *, tenant_id: str, channel: dict, channel_id: str, phone_number_id: str,
    conversation: dict, customer: dict | None, customer_key: str, message_id: str, text: str,
):
    """T1093: continue an open catalogue question before the model runs. None = not ours, carry on.

    * the number of a choice from our numbered list (a tenant without the WhatsApp menu): exactly as
      a tap would;
    * a typed follow-up that continues the request we asked about and still does not settle it (or a
      year nothing covers): one deterministic handover with everything known, or the year answer, so
      the outcome never depends on the model calling the handover tool a second time.

    A first-time product request is decided by ``_catalogue_gate`` only when the AI is about to record
    a product handover, so a message the AI can answer is never touched; a follow-up that settles the
    request, and a new unrelated request, pass to the AI.
    """
    followup = not catalogue_ask_service.is_number_reply(text)
    if followup and not catalogue_ask_service.eligible(text):
        return None
    conversation_id = str(conversation["id"])
    try:
        menu_ctx = _catalogue_ask_context(
            settings, tenant_id=tenant_id, channel=channel, phone_number_id=phone_number_id,
            conversation=conversation, customer=customer, customer_key=customer_key,
            message_id=message_id)
        result = catalogue_ask_service.plan(
            menu_ctx, text, message_id=message_id, conversation_id=conversation_id,
            load_document=_catalogue_ask_load(settings, tenant_id), followup_only=followup)
    except Exception:  # noqa: BLE001 - a failure here must never block the normal path
        logger.exception("Catalogue ask failed tenant=%s", tenant_id)
        return None
    if result.action in ("pass", "answer"):
        return None  # "answer": the AI replies with the one matching option, no handover
    return _deliver_catalogue_plan(
        settings, result, menu_ctx, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
        phone_number_id=phone_number_id, conversation=conversation, customer=customer,
        customer_key=customer_key, message_id=message_id, text=text)


def _catalogue_gate(
    settings, *, tenant_id: str, channel: dict, phone_number_id: str, conversation: dict | None,
    customer: dict | None, customer_key: str, message_id: str, text: str, holder: dict,
):
    """The ``catalogue_gate`` the AI turn gets (T1093): called when the AI is about to record a product
    handover (unlisted_product / unavailable_variant). If the customer's own words fit the catalogue
    but a detail is missing, the plan is kept in ``holder`` and True stops the handover; the webhook
    then sends the list. If they fit exactly one option, ``{"answer": ...}`` stops it and the model
    answers with that option. False records the handover exactly as before."""
    if conversation is None or not customer_key:
        return None

    def gate(_arguments: dict) -> bool:
        if "plan" in holder:
            return True
        menu_ctx = _catalogue_ask_context(
            settings, tenant_id=tenant_id, channel=channel, phone_number_id=phone_number_id,
            conversation=conversation, customer=customer, customer_key=customer_key,
            message_id=message_id)
        result = catalogue_ask_service.plan(
            menu_ctx, text, message_id=message_id, conversation_id=str(conversation["id"]),
            load_document=_catalogue_ask_load(settings, tenant_id))
        if result.action in ("reply", "handover", "duplicate"):
            holder["plan"] = result
            holder["ctx"] = menu_ctx
            return True
        if result.action == "answer":
            return {"answer": result.answer}
        return False

    return gate


def _deliver_catalogue_plan(
    settings, result, menu_ctx, *, tenant_id: str, channel: dict, channel_id: str,
    phone_number_id: str, conversation: dict, customer: dict | None, customer_key: str,
    message_id: str, text: str,
):
    """Send what ``catalogue_ask.plan`` decided: a list or question (recorded first, through the same
    outbox and dispatch boundary as every menu reply), a continuation of a tap, or one handover."""
    conversation_id = str(conversation["id"])
    document = menu_ctx.document
    menu_on = menu_service.is_enabled(document)
    reply, marker = result.reply, result.marker
    if result.action == "duplicate":
        return jsonify(ok=True, catalogue_ask=True, duplicate_reply=True)
    if result.action == "choose":
        try:
            reply, marker = _catalogue_ask_choice(menu_ctx, result, menu_on=menu_on)
        except Exception:  # noqa: BLE001 - a failure here must never block the normal path
            logger.exception("Catalogue ask choice failed tenant=%s", tenant_id)
            return None
        if reply is None:
            return None
    common = dict(
        tenant_id=tenant_id, channel=channel, channel_id=channel_id,
        phone_number_id=phone_number_id, conversation=conversation,
        customer_key=customer_key, message_id=message_id,
    )
    if result.action == "handover":
        handover = result.handover or {}
        team = str(document.get("business_name") or "").strip()
        team = f"the {team} team" if team else "our team"
        try:
            notified, _ = handover_service.request_staff_assistance(
                settings, tenant_id=tenant_id, channel=channel,
                phone_number_id=phone_number_id, customer_key=customer_key, customer=customer,
                conversation=conversation, message_id=message_id, settings_document=document,
                business_name=team, source="catalogue_ask",
                requested_product=str(handover.get("request") or text)[:200],
                reason=str(handover.get("reason") or "unavailable_variant"),
                details=handover.get("details") or {})
        except Exception:  # noqa: BLE001 - say so honestly rather than claim the team was told
            logger.exception("Catalogue ask handover failed tenant=%s", tenant_id)
            reply_text = STAFF_HANDOVER_FAILED_TEXT
        else:
            about = f" for the {handover['product']}" if handover.get("product") else ""
            reply_text = (
                f"Thanks! I've {'passed' if notified else 'logged'} your request{about} to {team} "
                "with the details you gave. A member of staff will reply here soon to help you.")
        sent = _send_platform_text(settings, text=reply_text, kind="catalogue_ask_handover",
                                   **common)
        _record_platform_turn(settings, tenant_id=tenant_id, customer_key=customer_key,
                              message_id=message_id, customer_text=text, reply_text=reply_text,
                              sent=sent)
        return jsonify(ok=True, catalogue_ask="handover", reply=sent.get("state"))
    # A question or a list (or the continuation of one): recorded first, then sent.
    try:
        history = whatsapp_service.conversation_history(settings, tenant_id, customer_key)
        history.extend([{"role": "user", "text": text[:1000]},
                        {"role": "assistant", "text": reply.full_text[:1000]}])
        whatsapp_service.save_conversation(settings, tenant_id, customer_key, history)
    except Exception as error:  # noqa: BLE001 - history is context only
        logger.error("Catalogue ask history not saved tenant=%s error=%s", tenant_id,
                     type(error).__name__)
    outbox_row, outbox_state = _record_menu_outbound(
        settings, tenant_id, channel_id, conversation_id, message_id, reply,
        extra_payload=marker)
    if outbox_state == "already_sent":
        whatsapp_service.update_event(
            settings, tenant_id, message_id, "processed",
            response_message_id=(outbox_row or {}).get("provider_message_id"))
        return jsonify(ok=True, catalogue_ask=True, duplicate_reply=True)
    if outbox_state == "ambiguous":
        whatsapp_service.update_event(settings, tenant_id, message_id, "failed", "ambiguous_send")
        return jsonify(ok=True, ambiguous=True)
    return _dispatch_menu_reply(
        settings, channel=channel, phone_number_id=phone_number_id, tenant_id=tenant_id,
        conversation=conversation, customer_key=customer_key, menu_reply=reply,
        outbox_row=outbox_row, inbound_message_id=message_id)


def _catalogue_ask_choice(menu_ctx, result, *, menu_on: bool):
    """The customer typed the number of a choice: continue through the menu's own steps.

    Returns ``(reply, marker)``; ``(None, None)`` when the choice is stale (the normal path runs).
    A tenant without the menu gets plain text only (a product pick shows its options as numbers).
    """
    if result.product_id:
        product, options = catalogue_ask_service.narrowed_options(
            menu_ctx, result.product_id, result.years)
        if product is None or not options:
            return None, None
        reply, choices = catalogue_ask_service.options_reply(
            menu_ctx, product, options, menu_on=False)
        return reply, catalogue_ask_service.marker(result.words, "options", 2, choices)
    reply = menu_service.handle_action(
        menu_ctx, menu_service.make_action(str(result.step), result.arg))
    if reply is None:
        return None, None
    return (reply if menu_on else catalogue_ask_service.as_text(reply)), None


def _quotation_or_delivery_turn(
    settings,
    *,
    tenant_id: str,
    channel: dict,
    channel_id: str,
    phone_number_id: str,
    conversation: dict,
    customer: dict | None,
    customer_key: str,
    message_id: str,
    text: str,
    profile_name: str | None,
):
    """Stage 3: explicit quotation requests and delivery enquiries, handled
    deterministically for tenants that enabled quotations. None = let the AI answer.

    Ordinary price questions ("how much is a 1kg cake?") are NOT handled here: they
    reach the AI, which answers from the catalogue and never creates a quotation.
    """
    conversation_id = str(conversation["id"])
    # Decide cheaply whether this message can belong here at all, so an ordinary
    # message never reads the tenant settings (it goes straight to the AI).
    brief = quotation_flow.has_active_request(settings, tenant_id, conversation_id)
    quote_turn = quotation_flow.applies(text, brief)
    delivery_enquiry = quotation_intent.is_delivery_enquiry(text)
    awaiting_location = False
    if not quote_turn and not delivery_enquiry:
        if quotation_intent.classify(text) is not None or len(text) > 120:
            return None
        try:
            history = whatsapp_service.conversation_history(settings, tenant_id, customer_key)
        except Exception:  # noqa: BLE001
            history = []
        last = next(
            (item for item in reversed(history or [])
             if isinstance(item, dict) and item.get("role") == "assistant"),
            None,
        )
        awaiting_location = bool(last) and str(last.get("text") or "").strip() == (
            DELIVERY_LOCATION_QUESTION
        )
        if not awaiting_location:
            return None
    try:
        document = menu_service.load_document(settings, tenant_id) or {}
    except Exception as error:  # noqa: BLE001 - fall through to the AI path
        logger.error(
            "Quotation settings read failed tenant=%s error=%s", tenant_id, type(error).__name__
        )
        return None
    configuration = document.get("configuration") or {}
    if not saas_quotations.quotations_enabled(configuration):
        return None
    common = dict(
        tenant_id=tenant_id, channel=channel, channel_id=channel_id,
        phone_number_id=phone_number_id, conversation=conversation,
        customer_key=customer_key, message_id=message_id,
    )

    if quote_turn:
        find_part_ok = True
        try:
            from ..services import single_order as single_order_service  # noqa: PLC0415

            if single_order_service.find_part_live((brief or {}).get("brief")):
                # T1103: the request was started as Find my part; it ends in an order only
                # while the business still has every switch on right now.
                find_part_ok = single_order_service.mode(menu_service.MenuContext(
                    settings=settings, tenant_id=tenant_id, wa_id=customer_key,
                    document=document, channel=channel, phone_number_id=phone_number_id,
                    customer=customer, conversation=conversation, message_id=message_id))
        except Exception:  # noqa: BLE001 - when unsure, behave as before T1103
            find_part_ok = False
        step = quotation_flow.run(
            settings,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            customer_key=customer_key,
            customer_name=(customer or {}).get("name") or profile_name,
            message_id=message_id,
            text=text,
            provider=context().bot_provider,
            brief=brief,
            find_part_ok=find_part_ok,
        )
        if step is not None and step.kind == "menu":
            # T1094: the list so far / the quantity list / the change list, as a menu message
            # (plain text when the tenant's menu is off).
            handled = _quotation_menu_turn(
                settings, step=step, document=document, **common,
                customer=customer, conversation_id=conversation_id)
            if handled is not None:
                return handled
        if step is not None:
            return _send_quotation_step(
                settings, step, text=text, configuration=configuration, common=common,
                tenant_id=tenant_id, channel=channel, channel_id=channel_id,
                phone_number_id=phone_number_id, conversation=conversation,
                customer=customer, customer_key=customer_key, message_id=message_id)

    if configuration.get("delivery_available") is False:
        return None
    if not delivery_enquiry and not awaiting_location:
        return None
    location = (
        text.strip().strip(".!?")[:80] if awaiting_location else _delivery_location(text)
    )
    if not location:
        reply = DELIVERY_LOCATION_QUESTION
        kind = "delivery_question"
    else:
        handed = _staff_handover(
            settings, tenant_id=tenant_id, channel=channel, phone_number_id=phone_number_id,
            customer_key=customer_key, customer=customer, conversation=conversation,
            message_id=message_id, source="delivery_enquiry",
            request=f"Delivery charge to {location}", reason="custom_order",
            details={"location": location},
        )
        reply = (
            "Thanks. Delivery charges are calculated separately based on the delivery "
            f"location. I've passed \"{location}\" to our team and they will confirm the "
            "delivery charge with you here."
            if handed
            else STAFF_HANDOVER_FAILED_TEXT
        )
        kind = "delivery_handover"
    sent = _send_platform_text(settings, text=reply, kind=kind, **common)
    _record_platform_turn(
        settings, tenant_id=tenant_id, customer_key=customer_key, message_id=message_id,
        customer_text=text, reply_text=reply, sent=sent,
    )
    return jsonify(ok=True, delivery_step=kind, reply=sent.get("state"))


class _DbUnavailable(Exception):
    """Raised inside the webhook turn to hand over to the fail-closed path (S1)."""

    def __init__(self, stage: str):
        super().__init__(stage)
        self.stage = stage


def _db_gate(stage: str) -> None:
    """Stop the automated turn if any database access in this request was unavailable.

    Failures that callers deliberately swallow (persistence, brief load, tools) still
    set the request flag, so this check is what keeps a degraded turn from reaching
    the model, tools, menu, quotation or handover logic.
    """
    if db_errors.unavailable_stage():
        raise _DbUnavailable(stage)


def _mark_db_unavailable(settings, tenant_id: str, message_id: str, wamid=None) -> None:
    """Best-effort: the database may still be down, so this must never raise."""
    try:
        whatsapp_service.update_event(
            settings,
            tenant_id,
            message_id,
            "failed",
            degraded_service.ERROR_CODE,
            response_message_id=wamid,
        )
    except Exception as error:  # noqa: BLE001
        logger.error(
            "Webhook event not marked db_unavailable tenant=%s inbound=%s error=%s",
            tenant_id,
            message_id,
            type(error).__name__,
        )


def _db_unavailable_turn(settings, accepted: dict, *, stage: str, mode_verified: bool):
    """Finish an ACCEPTED message while the database is unavailable (S1, DB-5/DB-6).

    No model, tools, menu, quotation or handover. The one possible customer message is
    the fixed approved notice, and only through
    :func:`degraded.send_locked_notice`, which locks the conversation row, re-reads
    ``ai_mode`` and checks the database ledger in the same transaction as the send.
    Silence whenever that cannot be done: no conversation row, mode unverified earlier
    in this request, a lock timeout, any database error, a reply already sent, or a
    notice already sent in the last 10 minutes. Always HTTP 200: the message is
    claimed, so a redelivery would only be dropped as a duplicate.
    Logs carry the tenant, the inbound wamid, a hashed conversation reference, the
    stage and the reason, never the customer's text or phone number.
    """
    tenant_id = accepted["tenant_id"]
    message_id = accepted["message_id"]
    channel_id = accepted["channel_id"]
    customer_key = accepted["customer_key"]
    conversation = accepted.get("conversation")
    scope = f"{channel_id}:{customer_key}"
    conversation_ref = degraded_service.short_hash(scope)

    def _silent(reason: str):
        logger.error(
            "DB UNAVAILABLE: automated turn stopped, no customer message "
            "tenant=%s inbound=%s conversation_ref=%s stage=%s reason=db_unavailable "
            "detail=%s",
            tenant_id,
            message_id,
            conversation_ref,
            stage,
            reason,
        )
        _mark_db_unavailable(settings, tenant_id, message_id)
        return jsonify(ok=True, degraded=True, replied=False, detail=reason)

    if conversation is None or not mode_verified:
        # Without a conversation row there is nothing to lock and no mode to re-read.
        return _silent("mode_unverified")
    if whatsapp_service.sent_in_request():
        return _silent("reply_already_sent")

    channel = accepted["channel"]
    try:
        outcome = degraded_service.send_locked_notice(
            settings,
            tenant_id=tenant_id,
            channel_id=channel_id,
            conversation_id=str(conversation["id"]),
            inbound_message_id=message_id,
            scope=scope,
            send=lambda: whatsapp_service.send_text(
                settings,
                phone_number_id=accepted["phone_number_id"],
                tenant_id=tenant_id,
                credentials_ref=channel.get("credentials_ref"),
                recipient=customer_key,
                text=degraded_service.FALLBACK_TEXT,
                verified_channel={**channel, "phone_number_id": accepted["phone_number_id"]},
            ),
        )
    except Exception as error:  # noqa: BLE001 - mode/ledger unverifiable: silence
        db_errors.note(error, "notice")
        return _silent(
            "lock_timeout" if db_errors.is_lock_timeout(error) else "notice_unverifiable"
        )

    if outcome.kind not in ("sent", "sent_unrecorded"):
        detail = {"no_conversation": "mode_unverified"}.get(outcome.kind, outcome.kind)
        return _silent(detail)

    logger.error(
        "DB UNAVAILABLE: fallback notice sent tenant=%s inbound=%s conversation_ref=%s "
        "stage=%s reason=db_unavailable recorded=%s",
        tenant_id,
        message_id,
        conversation_ref,
        stage,
        outcome.kind == "sent",
    )
    _mark_db_unavailable(settings, tenant_id, message_id, outcome.wamid)
    return jsonify(ok=True, degraded=True, replied=True, message_id=outcome.wamid)


@whatsapp_bp.post("/webhooks/whatsapp")
def whatsapp_webhook():
    """Database-resilience wrapper around the webhook turn (S1).

    * Unavailable BEFORE the message is accepted (claimed): HTTP 503, nothing sent,
      nothing claimed, so Meta redelivers it and the redelivery is processed normally.
    * Unavailable AFTER acceptance: :func:`_db_unavailable_turn` (fail closed).
    """
    db_errors.reset()
    whatsapp_service.reset_request_sends()
    state: dict = {}
    try:
        return _whatsapp_webhook_turn(state)
    except _DbUnavailable as gate:
        return _db_unavailable_turn(
            context().settings,
            state["accepted"],
            stage=gate.stage,
            # A row-lock timeout means someone else is changing this conversation
            # (possibly its mode), so automation is not verifiably allowed.
            mode_verified=bool(state.get("mode_verified"))
            and not db_errors.lock_timeout_seen(),
        )
    except Exception as error:
        unavailable = db_errors.is_db_unavailable(error)
        if state.get("accepted") and (unavailable or db_errors.unavailable_stage()):
            return _db_unavailable_turn(
                context().settings,
                state["accepted"],
                stage=db_errors.unavailable_stage() or "turn",
                # A conversation-lock timeout means the mode could not be re-checked
                # under the lock, so automation is not verifiably allowed.
                mode_verified=bool(state.get("mode_verified"))
                and not db_errors.lock_timeout_seen()
                and not db_errors.is_lock_timeout(error),
            )
        if not state.get("accepted") and unavailable:
            logger.error(
                "DB UNAVAILABLE before acceptance: returning 503 for redelivery "
                "stage=%s reason=db_unavailable error=%s",
                db_errors.unavailable_stage() or "pre_accept",
                type(error).__name__,
            )
            return jsonify(ok=False, error="Temporarily unavailable."), 503
        raise


def _business_name(settings, tenant_id: str) -> str | None:
    try:
        return (menu_service.load_document(settings, tenant_id) or {}).get("business_name")
    except Exception as error:  # noqa: BLE001 - wording falls back to "us"
        db_errors.note(error, "settings_read")
        return None


def _consent_turn(
    settings,
    *,
    tenant_id: str,
    channel: dict,
    channel_id: str,
    phone_number_id: str,
    conversation: dict | None,
    customer: dict | None,
    customer_key: str,
    message_id: str,
    action: str,
    label: str,
    typed: bool,
    context_id: str | None = None,
):
    """Record the customer's own messaging choice and confirm it (broadcast phase 1).

    Returns None when the message is not a consent answer after all (a typed YES with no
    open question, START without an earlier opt-out), so the turn continues as normal.
    Runs in every conversation mode: a STOP must be honoured even while staff handle the
    chat. The confirmation is a platform-worded ``notice``, the one automated send allowed
    while automation is paused.
    """
    if not conversation or not customer:
        return None
    customer_id = str(customer["id"])
    conversation_id = str(conversation["id"])
    verb = "replied" if typed else "tapped"
    source = f'Customer {verb} "{label[:60]}" on WhatsApp (message {message_id})'
    stale = False
    state: dict | None = None
    try:
        if action == "opt_out":
            status: str | None = "opted_out"
        elif action == "opt_in_again":
            state = messaging_consent.latest_state(settings, tenant_id, customer_id)
            if "opted_out" not in state.values():
                return None
            status = "opted_in"
        elif action in ("affirm", "decline"):
            # Answering closes the question and records the choice atomically. A typed
            # YES / NO with no open question is an ordinary message; a tap on a question
            # that is closed (answered, or overtaken by a newer choice) changes nothing and
            # the customer is told where things stand.
            status = "opted_in" if action == "affirm" else None
            answered = messaging_consent.answer_prompt(
                settings, tenant_id, customer_id, conversation_id,
                answer="yes" if action == "affirm" else "no", status=status,
                source=source, context_id=context_id, typed=typed,
            )
            if not answered:
                if typed:
                    return None
                stale = True
                state = messaging_consent.latest_state(settings, tenant_id, customer_id)
            status = None  # already recorded (or nothing to record)
        else:
            return None
        if status:
            messaging_consent.record_self_service(
                settings, tenant_id, customer_id, status, source
            )
    except Exception as error:  # noqa: BLE001 - never confirm a choice that was not saved
        db_errors.note(error, "persistence")
        _db_gate("persistence")
        logger.error(
            "Messaging consent not recorded tenant=%s action=%s error=%s",
            tenant_id,
            action,
            type(error).__name__,
        )
        whatsapp_service.update_event(
            settings, tenant_id, message_id, "failed", "consent_record_failed"
        )
        return jsonify(ok=True, consent=action, recorded=False, consent_saved=False)
    logger.info(
        "Messaging consent %s tenant=%s action=%s",
        "tap ignored (question closed)" if stale else "recorded",
        tenant_id,
        action,
    )
    business = _business_name(settings, tenant_id)
    if stale:
        action = "stale"
        text = messaging_consent.stale_text(business, state or {})
    elif action == "opt_out":
        text = messaging_consent.opted_out_text(business)
    elif action == "decline":
        text = messaging_consent.DECLINED_TEXT
    else:
        text = messaging_consent.opted_in_text(business)
    kind = f"consent_{action}_ack"
    payload = {"text": text, "kind": kind}
    try:
        outbox_row = customer_service.save_message(
            settings,
            tenant_id,
            channel_id,
            conversation_id,
            direction="outbound",
            sender_type="system",
            message_type="text",
            body_text=text,
            payload=payload,
            reply_to_provider_message_id=message_id,
        )
    except customer_service.DuplicateReplyError:
        existing = customer_service.find_outbound_reply(
            settings, tenant_id, channel_id, message_id
        )
        already_sent = (existing or {}).get("provider_message_id")
        if already_sent:
            whatsapp_service.update_event(
                settings, tenant_id, message_id, "processed",
                response_message_id=str(already_sent),
            )
        else:
            whatsapp_service.update_event(
                settings, tenant_id, message_id, "failed", "ambiguous_send"
            )
        return jsonify(ok=True, consent=action, duplicate_reply=True)
    except Exception as error:  # noqa: BLE001 - the send below is still gated and locked
        logger.error(
            "Consent confirmation intent not recorded tenant=%s error=%s",
            tenant_id,
            type(error).__name__,
        )
        outbox_row = None
    try:
        outcome = outbound_dispatch.dispatch_reply(
            settings,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            message_row_id=str(outbox_row["id"]) if (outbox_row or {}).get("id") else None,
            sender_type="system",
            notice=True,
            send=lambda: whatsapp_service.send_text(
                settings,
                phone_number_id=phone_number_id,
                tenant_id=tenant_id,
                credentials_ref=channel.get("credentials_ref"),
                recipient=customer_key,
                text=text,
            ),
        )
    except Exception as error:  # noqa: BLE001
        wamid = getattr(error, "sent_wamid", None)
        if not wamid:
            raise
        whatsapp_service.update_event(
            settings, tenant_id, message_id, "failed", "ack_sent_unrecorded",
            response_message_id=wamid,
        )
        return jsonify(ok=True, consent=action, delivery="sent", recorded=False)
    if outcome.kind == "sent":
        recorded = outbox_row is not None
        if not recorded:
            try:
                customer_service.save_message(
                    settings,
                    tenant_id,
                    channel_id,
                    conversation_id,
                    direction="outbound",
                    sender_type="system",
                    provider_message_id=outcome.wamid,
                    message_type="text",
                    body_text=text,
                    payload=payload,
                    delivery_status="sent",
                )
                recorded = True
            except Exception as error:  # noqa: BLE001 - reported below, never hidden
                logger.error(
                    "UNRECORDED OUTBOUND: consent confirmation was sent but its message "
                    "row could not be saved tenant=%s inbound=%s wamid=%s error=%s",
                    tenant_id,
                    message_id,
                    outcome.wamid,
                    type(error).__name__,
                )
        whatsapp_service.update_event(
            settings,
            tenant_id,
            message_id,
            "processed",
            None if recorded else "ack_sent_unrecorded",
            response_message_id=outcome.wamid,
        )
        return jsonify(ok=True, consent=action, delivery="sent", recorded=recorded)
    whatsapp_service.update_event(
        settings,
        tenant_id,
        message_id,
        "failed",
        "ambiguous_send" if outcome.kind == "unknown" else (outcome.error_code or "send_failed"),
    )
    return jsonify(
        ok=True,
        consent=action,
        delivery="uncertain" if outcome.kind == "unknown" else "failed",
    )


BATCHED_OPT_OUT_FAILED = "batched_opt_out_failed"


def _response_json(result) -> dict:
    response = result[0] if isinstance(result, tuple) else result
    try:
        return response.get_json(silent=True) or {}
    except AttributeError:
        return {}


def _batched_template_opt_outs(settings, payload, main_event: dict) -> bool:
    """Honour "Stop promotions" taps that arrived in the same delivery as another message.

    The webhook handles one event per delivery (text wins over taps), so an opt-out tap
    batched with a text would otherwise be dropped. Each tap is claimed by its own message
    id (so a redelivery is ignored), stored, recorded and confirmed exactly as a lone tap.

    Fails CLOSED (review broadcast-consent-p1 R3): if a claimed tap's opt-out could not be
    saved, the tap is marked ``batched_opt_out_failed`` and this returns False; the caller
    then refuses the whole delivery (503) BEFORE the main message is accepted, so Meta
    redelivers both and the redelivery takes the failed tap back and retries it.
    """
    for tap in whatsapp_service.parse_template_buttons(payload):
        if tap.get("message_id") == main_event.get("message_id"):
            continue
        if messaging_consent.button_action(tap) != "opt_out":
            continue
        try:
            channel = whatsapp_service.resolve_channel(settings, tap["phone_number_id"])
            if channel is None:
                continue
            tenant_id = str(channel["tenant_id"])
            channel_id = str(channel["channel_id"])
            if not whatsapp_service.claim_event(
                settings, tenant_id, channel_id, tap["message_id"], tap["customer_key"]
            ) and not whatsapp_service.reclaim_failed_event(
                settings, tenant_id, tap["message_id"], BATCHED_OPT_OUT_FAILED
            ):
                continue
        except _DbUnavailable:
            raise
        except Exception as error:  # noqa: BLE001 - not claimed: nothing to retry later
            logger.error("Batched opt-out tap not claimed error=%s", type(error).__name__)
            db_errors.note(error, "persistence")
            return False  # refuse the delivery; Meta redelivers it
        try:
            customer = customer_service.get_or_create_customer(
                settings, tenant_id, channel_id, tap["customer_key"], **_identity_args(tap)
            )
            tap = _canonical_event(tap, customer)
            conversation = customer_service.get_or_create_conversation(
                settings, tenant_id, customer["id"], channel_id
            )
            try:
                customer_service.save_message(
                    settings, tenant_id, channel_id, str(conversation["id"]),
                    direction="inbound", sender_type="customer",
                    provider_message_id=tap["message_id"], message_type="interactive",
                    body_text=tap.get("action_title") or None, payload=tap,
                )
            except Exception as error:  # noqa: BLE001
                if getattr(error, "sqlstate", None) != "23505":
                    raise  # 23505: stored by an earlier attempt of this same tap
            result = _consent_turn(
                settings, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
                phone_number_id=tap["phone_number_id"], conversation=conversation,
                customer=customer, customer_key=tap["customer_key"],
                message_id=tap["message_id"], action="opt_out",
                label=str(tap.get("action_title") or tap.get("action_id") or "stop"),
                typed=False,
            )
            if result is None or _response_json(result).get("consent_saved") is False:
                raise RuntimeError("opt-out not saved")
        except Exception as error:  # noqa: BLE001 - fail closed, retried on redelivery
            logger.error(
                "Batched opt-out tap NOT saved; refusing the delivery for a retry error=%s",
                type(error).__name__,
            )
            try:
                whatsapp_service.update_event(
                    settings, tenant_id, tap["message_id"], "failed", BATCHED_OPT_OUT_FAILED
                )
            except Exception as mark_error:  # noqa: BLE001 - logged; see residual note
                logger.error(
                    "Batched opt-out tap could not be marked for retry error=%s",
                    type(mark_error).__name__,
                )
            return False
    return True


def _maybe_ask_consent(
    settings,
    *,
    tenant_id: str,
    channel: dict,
    channel_id: str,
    phone_number_id: str,
    conversation: dict | None,
    customer: dict | None,
    customer_key: str,
) -> str | None:
    """Ask once, after an order or quotation, whether the customer wants updates and offers.

    Off unless CONSENT_PROMPT_ENABLED. Sent after the turn's own reply, as an ordinary
    automated message (so a paused conversation suppresses it). Never raises: the turn's
    reply has already gone out. Returns the dispatch outcome kind, or None if not asked.
    """
    if not settings.consent_prompt_enabled or not conversation or not customer:
        return None
    try:
        conversation_id = str(conversation["id"])
        if not messaging_consent.should_ask(
            settings, tenant_id, str(customer["id"]), conversation_id
        ):
            return None
        text = messaging_consent.prompt_text(_business_name(settings, tenant_id))
        buttons = [dict(button) for button in messaging_consent.BUTTONS]
        row = customer_service.save_message(
            settings,
            tenant_id,
            channel_id,
            conversation_id,
            direction="outbound",
            sender_type="assistant",
            message_type="interactive",
            body_text=text,
            payload={
                "kind": messaging_consent.PROMPT_KIND,
                "text": text,
                "buttons": [button["id"] for button in buttons],
            },
        )
        outcome = outbound_dispatch.dispatch_reply(
            settings,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            message_row_id=str(row["id"]) if (row or {}).get("id") else None,
            sender_type="assistant",
            send=lambda: whatsapp_service.send_buttons(
                settings,
                phone_number_id=phone_number_id,
                tenant_id=tenant_id,
                credentials_ref=channel.get("credentials_ref"),
                recipient=customer_key,
                body=text,
                buttons=buttons,
            ),
        )
        logger.info("Consent question %s tenant=%s", outcome.kind, tenant_id)
        return outcome.kind
    except Exception as error:  # noqa: BLE001 - optional follow-up, never breaks the turn
        logger.error(
            "Consent question not sent tenant=%s error=%s", tenant_id, type(error).__name__
        )
        return None


def _schedule_followups(settings, tenant_id: str, *, quotation: dict | None,
                        delivery: dict | None, conversation: dict | None,
                        customer: dict | None, channel_id: str) -> None:
    """0057: schedule quotation follow-ups once the customer has the document.

    Only a delivery that went out now (``sent``) counts; ``already`` (a replay), a failed
    or an uncertain delivery schedules nothing. ``schedule`` is idempotent per quotation and
    never raises.
    """
    if not (quotation and quotation.get("id") and conversation and customer):
        return
    if (delivery or {}).get("outcome") != "sent":
        return
    quotation_followups.schedule(
        settings, tenant_id, quotation_id=str(quotation["id"]),
        conversation_id=str(conversation["id"]), customer_id=str(customer["id"]),
        channel_id=channel_id)


def _booking_remind_turn(
    settings,
    *,
    tenant_id: str,
    channel: dict,
    channel_id: str,
    phone_number_id: str,
    conversation: dict | None,
    customer: dict | None,
    customer_key: str,
    message_id: str,
    booking_id: str,
):
    """The "Remind me" button on a booking confirmation (Bookings 3a, D-3).

    Like a consent tap it runs in every conversation mode: it is the customer's own choice, and
    the reply is a platform-worded ``notice``. The booking must belong to this customer
    (``booking_reminders.handle_remind_tap``); anything else changes nothing.
    """
    if not conversation or not customer:
        whatsapp_service.update_event(settings, tenant_id, message_id, "failed",
                                      "remind_no_customer")
        return jsonify(ok=True, ignored=True, kind="booking_remind")
    try:
        text = booking_reminders_service.handle_remind_tap(
            settings, tenant_id, customer_id=str(customer["id"]), booking_id=booking_id,
            evidence_message_id=message_id)
    except Exception as error:  # noqa: BLE001 - never confirm a choice that was not saved
        db_errors.note(error, "persistence")
        _db_gate("persistence")
        logger.error("Reminder choice not recorded tenant=%s error=%s", tenant_id,
                     type(error).__name__)
        whatsapp_service.update_event(settings, tenant_id, message_id, "failed",
                                      "remind_record_failed")
        return jsonify(ok=True, booking_remind=True, recorded=False)
    conversation_id = str(conversation["id"])
    try:
        outbox_row = customer_service.save_message(
            settings, tenant_id, channel_id, conversation_id, direction="outbound",
            sender_type="system", message_type="text", body_text=text,
            payload={"text": text, "kind": "booking_remind_ack"},
            reply_to_provider_message_id=message_id,
        )
    except customer_service.DuplicateReplyError:
        whatsapp_service.update_event(settings, tenant_id, message_id, "processed")
        return jsonify(ok=True, booking_remind=True, duplicate_reply=True)
    except Exception as error:  # noqa: BLE001 - the send below is still gated and locked
        logger.error("Reminder confirmation intent not recorded tenant=%s error=%s", tenant_id,
                     type(error).__name__)
        outbox_row = None

    def send() -> str:
        return whatsapp_service.send_text(
            settings, phone_number_id=phone_number_id, tenant_id=tenant_id,
            credentials_ref=channel.get("credentials_ref"), recipient=customer_key, text=text)

    try:
        outcome = outbound_dispatch.dispatch_reply(
            settings, tenant_id=tenant_id, conversation_id=conversation_id,
            message_row_id=str(outbox_row["id"]) if (outbox_row or {}).get("id") else None,
            sender_type="system", notice=True, send=send,
        )
    except Exception as error:  # noqa: BLE001
        wamid = getattr(error, "sent_wamid", None)
        whatsapp_service.update_event(settings, tenant_id, message_id, "failed",
                                      "ack_sent_unrecorded" if wamid else "ack_unknown",
                                      response_message_id=wamid)
        return jsonify(ok=True, booking_remind=True, delivery="sent" if wamid else "unknown")
    whatsapp_service.update_event(
        settings, tenant_id, message_id, "processed" if outcome.kind == "sent" else "failed",
        None if outcome.kind == "sent" else f"remind_ack_{outcome.kind}",
        response_message_id=outcome.wamid)
    return jsonify(ok=True, booking_remind=True, delivery=outcome.kind)


# --- Bookings Phase 4b-1: the deterministic WhatsApp booking flow (off unless bookings.enabled) -------


def _booking_menu_reply(step, *, notice: bool):
    """A flow step as a menu reply. Every platform sentence passes the strict output gate first
    (only the confirmation written from a created booking row may say a booking exists)."""
    def gate(value: str) -> str:
        safe, blocked = output_safety.safe_customer_text(
            value, bookings=True, allow_booking_claims=step.allow_booking_claims)
        if blocked:
            logger.error("Booking flow text blocked reason=%s kind=%s", blocked, step.kind)
            return output_safety.FALLBACK_TEXT
        return safe

    text = gate(step.text)
    if step.reply == "text":
        return menu_service.MenuReply(text=text, kind="text", notice=notice)
    body = gate(step.body or step.text)
    if body == output_safety.FALLBACK_TEXT or text == output_safety.FALLBACK_TEXT:
        return menu_service.MenuReply(text=output_safety.FALLBACK_TEXT, kind="text", notice=notice)
    return menu_service.MenuReply(
        text=text, kind=step.reply, body=body, button_text=step.button_text,
        buttons=tuple(step.buttons), sections=tuple(step.sections), notice=notice)


def _booking_now() -> datetime:
    return datetime.now(timezone.utc)


def _booking_context(settings, *, tenant_id: str, conversation: dict, customer_key: str,
                     message_id: str, document: dict):
    return booking_flow_service.FlowContext(
        tenant_id=tenant_id,
        conversation_id=str(conversation["id"]),
        customer_key=customer_key,
        message_id=message_id,
        backend=booking_flow_service.DatabaseBackend(settings.app_database_url),
        store=booking_flow_service.StateStore(
            tenant_id, str(conversation["id"]), settings.app_database_url),
        now=_booking_now(),
        configuration=document.get("configuration") or {},
        escalate_topics=booking_flow_service.escalate_topics_from(document.get("bot_persona")),
        provider=context().bot_provider,
    )


def _send_booking_step(
    settings, step, *, tenant_id: str, channel: dict, channel_id: str, phone_number_id: str,
    conversation: dict, customer: dict | None, customer_key: str, message_id: str, notice: bool,
):
    """Send one flow step: a handover through the existing handover machinery (record, notify,
    pause, and a reply that follows the REAL notification outcome), anything else as one recorded
    reply through the dispatch boundary."""
    if step.kind == "staff":
        return _handle_human_request(
            settings, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
            phone_number_id=phone_number_id, conversation=conversation, customer=customer,
            customer_key=customer_key, message_id=message_id, source="booking_flow",
            requested_product=step.request,
            acknowledgement=lambda notified: (step.text if notified
                                              else (step.fallback_text or step.text)),
            ack_kind="booking_handover_ack", reason=step.reason, details=step.details)
    reply = _booking_menu_reply(step, notice=notice)
    if step.message_key == "booking_confirmation" and reply.kind == "text" \
            and reply.text != output_safety.FALLBACK_TEXT:
        # Optional feedback line (T1035), off unless the owner switched it on: plain text only, a
        # message with buttons is never touched. The setting is read only for this one message.
        configuration = (menu_service.load_document(settings, tenant_id) or {}).get("configuration")
        if feedback_service.prompt_enabled(configuration):
            reply = dataclasses.replace(reply, text=feedback_service.with_prompt_line(
                reply.text, configuration))
    outbox_row, outbox_state = _record_menu_outbound(
        settings, tenant_id, channel_id, str(conversation["id"]), message_id, reply,
        message_key=step.message_key)
    if outbox_state == "already_sent":
        whatsapp_service.update_event(
            settings, tenant_id, message_id, "processed",
            response_message_id=(outbox_row or {}).get("provider_message_id"))
        return jsonify(ok=True, booking_step=step.kind, duplicate_reply=True)
    if outbox_state == "ambiguous":
        whatsapp_service.update_event(settings, tenant_id, message_id, "failed", "ambiguous_send")
        return jsonify(ok=True, booking_step=step.kind, ambiguous=True)
    return _dispatch_menu_reply(
        settings, channel=channel, phone_number_id=phone_number_id, tenant_id=tenant_id,
        conversation=conversation, customer_key=customer_key, menu_reply=reply,
        outbox_row=outbox_row, inbound_message_id=message_id)


def _booking_text_turn(
    settings, *, tenant_id: str, channel: dict, channel_id: str, phone_number_id: str,
    conversation: dict, customer: dict | None, customer_key: str, message_id: str, text: str,
):
    """A customer message for a tenant that enabled bookings. Returns ``(response, open_brief)``:
    a response when the flow handled the message, else None (the normal bot answers); ``open_brief``
    says a booking is in progress, so an open booking brief wins over the quotation flow.
    With bookings off this returns ``(None, False)``: after one read-only look at the conversation's
    state for an ordinary message, plus one settings read when it has booking wording."""
    # An ordinary message must not cost the tenant settings: the (read-only) brief decides first, and
    # only an open brief or booking wording makes it worth reading them.
    conversation_id = str(conversation["id"])
    try:
        brief = booking_flow_service.load_brief(tenant_id, conversation_id, settings.app_database_url)
    except Exception as error:  # noqa: BLE001 - the normal path decides (and fails closed)
        logger.error("Booking brief read failed tenant=%s error=%s", tenant_id, type(error).__name__)
        return None, False
    open_brief = booking_flow_service.is_open(brief, _booking_now())
    if not open_brief and not booking_flow_service.intent_in(text):
        return None, False
    document = menu_service.load_document(settings, tenant_id) or {}
    if not booking_flow_service.enabled(document.get("configuration")):
        return None, False
    quotation_open = False
    if not open_brief:
        quotation_open = quotation_flow.has_active_request(
            settings, tenant_id, conversation_id) is not None
    if not booking_flow_service.route(document.get("configuration"), text, brief,
                                      quotation_open=quotation_open, now=_booking_now()):
        return None, open_brief
    try:
        ctx = _booking_context(settings, tenant_id=tenant_id, conversation=conversation,
                               customer_key=customer_key, message_id=message_id, document=document)
        step = booking_flow_service.handle_text(ctx, text)
    except Exception as error:  # noqa: BLE001 - never lose the customer's message to a flow bug
        db_errors.note(error, "persistence")
        logger.error("Booking flow failed tenant=%s error=%s", tenant_id, type(error).__name__)
        return None, open_brief
    if step is None:
        return None, open_brief
    if step.kind == "staff":
        # The Handovers list (and the staff alert) show what the customer actually asked, whether or not
        # anyone could be notified.
        step.details = {**step.details, "customer_message": " ".join(str(text).split())[:200]}
    response = _send_booking_step(
        settings, step, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
        phone_number_id=phone_number_id, conversation=conversation, customer=customer,
        customer_key=customer_key, message_id=message_id, notice=False)
    try:  # keep the AI's short history in step with what the customer was shown
        history = whatsapp_service.conversation_history(settings, tenant_id, customer_key)
        history.extend([{"role": "user", "text": text[:1000]},
                        {"role": "assistant", "text": step.text[:1000]}])
        whatsapp_service.save_conversation(settings, tenant_id, customer_key, history)
    except Exception as error:  # noqa: BLE001 - history is context only
        logger.error("Booking history save failed tenant=%s error=%s", tenant_id,
                     type(error).__name__)
    return response, True


def _booking_tap_turn(
    settings, *, tenant_id: str, channel: dict, channel_id: str, phone_number_id: str,
    conversation: dict | None, customer: dict | None, customer_key: str, message_id: str,
    action_id: str, mode: str,
):
    """A booking button or list tap. Like a consent or restock tap it is handled in EVERY ai_mode
    (the customer's own choice; the reply is a platform-worded ``notice`` when automation is
    paused). It never reaches the model, and the flow decides what a stale, expired or forged tap
    gets (a fresh list, never a booking)."""
    if not conversation or not customer:
        whatsapp_service.update_event(settings, tenant_id, message_id, "failed",
                                      "booking_no_customer")
        return jsonify(ok=True, ignored=True, kind="booking")
    document = menu_service.load_document(settings, tenant_id) or {}
    if not booking_flow_service.enabled(document.get("configuration")):
        whatsapp_service.update_event(settings, tenant_id, message_id, "failed", "bookings_off")
        return jsonify(ok=True, ignored=True, kind="booking")
    try:
        ctx = _booking_context(settings, tenant_id=tenant_id, conversation=conversation,
                               customer_key=customer_key, message_id=message_id, document=document)
        step = booking_flow_service.handle_action(ctx, action_id)
    except Exception as error:  # noqa: BLE001
        db_errors.note(error, "persistence")
        _db_gate("persistence")
        logger.error("Booking tap failed tenant=%s error=%s", tenant_id, type(error).__name__)
        whatsapp_service.update_event(settings, tenant_id, message_id, "failed", "booking_flow_error")
        return jsonify(ok=True, booking=True, handled=False)
    if step is None:
        return jsonify(ok=True, ignored=True, kind="booking")
    return _send_booking_step(
        settings, step, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
        phone_number_id=phone_number_id, conversation=conversation, customer=customer,
        customer_key=customer_key, message_id=message_id, notice=mode != "ai_active")


def _promo_book_turn(
    settings, *, tenant_id: str, channel: dict, channel_id: str, phone_number_id: str,
    conversation: dict | None, customer: dict | None, customer_key: str, message_id: str,
    document: dict | None,
):
    """A promotion's "Book" button: start the booking flow, as if the customer asked to book.
    Returns the response, or None when bookings are off or the flow does not start (the caller
    then sends the main menu)."""
    configuration = (document or {}).get("configuration")
    if not conversation or not booking_flow_service.enabled(configuration):
        return None
    try:
        ctx = _booking_context(settings, tenant_id=tenant_id, conversation=conversation,
                               customer_key=customer_key, message_id=message_id,
                               document=document or {})
        step = booking_flow_service.handle_text(ctx, "I would like to book an appointment")
    except Exception as error:  # noqa: BLE001 - the customer still gets the main menu
        db_errors.note(error, "persistence")
        logger.error("Promotion booking start failed tenant=%s error=%s", tenant_id,
                     type(error).__name__)
        return None
    if step is None or step.kind == "staff":
        return None
    return _send_booking_step(
        settings, step, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
        phone_number_id=phone_number_id, conversation=conversation, customer=customer,
        customer_key=customer_key, message_id=message_id, notice=False)


QUOTATION_OPEN_BOOKING_TEXT = (
    "We're still working on your quotation request. Please finish that first, or talk "
    "to staff."
)


def _menu_booking_turn(
    settings, *, step: str, tenant_id: str, channel: dict, channel_id: str,
    phone_number_id: str, conversation: dict | None, customer: dict | None, customer_key: str,
    message_id: str, document: dict,
):
    """A tap (or typed label) of an OFFERED "Book an appointment" / "My booking" menu row.

    The caller has already verified the conversation is automated (not paused or handled by
    staff) and that bookings are on and the row is saved and enabled. The tenant comes from the
    webhook only. This starts the existing deterministic booking flow; it creates nothing: only
    the flow's own Confirm button books, reschedules or cancels.
    """
    if not conversation or not customer:
        whatsapp_service.update_event(settings, tenant_id, message_id, "failed",
                                      "booking_no_customer")
        return jsonify(ok=True, ignored=True, kind="booking")
    send = dict(
        tenant_id=tenant_id, channel=channel, channel_id=channel_id,
        phone_number_id=phone_number_id, conversation=conversation, customer=customer,
        customer_key=customer_key, message_id=message_id, notice=False)
    try:
        if step == "book":
            conversation_id = str(conversation["id"])
            brief = booking_flow_service.load_brief(
                tenant_id, conversation_id, settings.app_database_url)
            if not booking_flow_service.is_open(brief, _booking_now()) and \
                    quotation_flow.has_active_request(
                        settings, tenant_id, conversation_id) is not None:
                # An open quotation request keeps its precedence over starting a booking.
                blocked = booking_flow_service.FlowStep(
                    "ask", QUOTATION_OPEN_BOOKING_TEXT, reply="buttons",
                    body=QUOTATION_OPEN_BOOKING_TEXT,
                    buttons=tuple(menu_service.escape_buttons()))
                return _send_booking_step(settings, blocked, **send)
        ctx = _booking_context(settings, tenant_id=tenant_id, conversation=conversation,
                               customer_key=customer_key, message_id=message_id,
                               document=document)
        flow_step = (booking_flow_service.start_new(ctx) if step == "book"
                     else booking_flow_service.start_manage(ctx))
    except Exception as error:  # noqa: BLE001 - never lose the customer's tap to a flow bug
        db_errors.note(error, "persistence")
        _db_gate("persistence")
        logger.error("Menu booking start failed tenant=%s error=%s", tenant_id,
                     type(error).__name__)
        whatsapp_service.update_event(settings, tenant_id, message_id, "failed",
                                      "booking_flow_error")
        return jsonify(ok=True, booking=True, handled=False)
    if flow_step.kind == "none_upcoming":
        buttons = tuple(menu_service.no_booking_buttons(document))
        flow_step = dataclasses.replace(flow_step, reply="buttons", body=flow_step.text,
                                        buttons=buttons)
    elif flow_step.kind == "staff":
        flow_step.details = {**flow_step.details, "customer_message": "Menu: " + (
            "Book an appointment" if step == "book" else "My booking")}
    return _send_booking_step(settings, flow_step, **send)


def _booking_human_reason(settings, tenant_id: str, conversation: dict | None
                          ) -> tuple[str, str] | None:
    """``(booking_request, intent)`` when the customer asks for a person in the middle of a booking,
    a reschedule or a cancel (and then the brief is closed, as the conversation is handed over);
    None otherwise, so every other request for a person is recorded exactly as before."""
    if not conversation:
        return None
    try:
        document = menu_service.load_document(settings, tenant_id) or {}
        if not booking_flow_service.enabled(document.get("configuration")):
            return None
        conversation_id = str(conversation["id"])
        brief = booking_flow_service.load_brief(tenant_id, conversation_id, settings.app_database_url)
        if not booking_flow_service.is_open(brief, _booking_now()):
            return None
        booking_flow_service.close_brief(tenant_id, conversation_id, settings.app_database_url,
                                         now=_booking_now())
        intent = brief.get("intent") if brief.get("intent") in booking_flow_service.MANAGE else "new"
        return booking_flow_service.REASON, intent
    except Exception as error:  # noqa: BLE001 - fall back to the ordinary request for a person
        logger.error("Booking human-request check failed tenant=%s error=%s", tenant_id,
                     type(error).__name__)
        return None


def _restock_turn(
    settings,
    *,
    tenant_id: str,
    channel: dict,
    channel_id: str,
    phone_number_id: str,
    conversation: dict | None,
    customer: dict | None,
    customer_key: str,
    message_id: str,
    tap: tuple[str, str],
):
    """Apply a restock-notification button tap (0057) and confirm it.

    Like a consent tap it runs in every conversation mode: it is the customer's own choice,
    and the confirmation is a platform-worded ``notice``. The subscription must belong to
    this customer (``restock.handle_tap``); anything else changes nothing.
    """
    if not conversation or not customer:
        whatsapp_service.update_event(settings, tenant_id, message_id, "failed",
                                      "restock_no_customer")
        return jsonify(ok=True, ignored=True, kind="restock")
    action, subscription_id = tap
    try:
        text = restock_service.handle_tap(
            settings, tenant_id, customer_id=str(customer["id"]), action=action,
            subscription_id=subscription_id, evidence_message_id=message_id)
    except Exception as error:  # noqa: BLE001 - never confirm a choice that was not saved
        db_errors.note(error, "persistence")
        _db_gate("persistence")
        logger.error("Restock choice not recorded tenant=%s action=%s error=%s", tenant_id,
                     action, type(error).__name__)
        whatsapp_service.update_event(settings, tenant_id, message_id, "failed",
                                      "restock_record_failed")
        return jsonify(ok=True, restock=action, recorded=False)
    subscribed = action == "yes" and text.startswith("Done.")
    buttons = restock_service.cancel_button(subscription_id) if subscribed else None
    conversation_id = str(conversation["id"])
    try:
        outbox_row = customer_service.save_message(
            settings, tenant_id, channel_id, conversation_id, direction="outbound",
            sender_type="system", message_type="interactive" if buttons else "text",
            body_text=text, payload={"text": text, "kind": f"restock_{action}_ack",
                                     **({"buttons": [b["id"] for b in buttons]} if buttons else {})},
            reply_to_provider_message_id=message_id,
        )
    except customer_service.DuplicateReplyError:
        whatsapp_service.update_event(settings, tenant_id, message_id, "processed")
        return jsonify(ok=True, restock=action, duplicate_reply=True)
    except Exception as error:  # noqa: BLE001 - the send below is still gated and locked
        logger.error("Restock confirmation intent not recorded tenant=%s error=%s", tenant_id,
                     type(error).__name__)
        outbox_row = None

    def send() -> str:
        if buttons:
            return whatsapp_service.send_buttons(
                settings, phone_number_id=phone_number_id, tenant_id=tenant_id,
                credentials_ref=channel.get("credentials_ref"), recipient=customer_key,
                body=text, buttons=buttons)
        return whatsapp_service.send_text(
            settings, phone_number_id=phone_number_id, tenant_id=tenant_id,
            credentials_ref=channel.get("credentials_ref"), recipient=customer_key, text=text)

    try:
        outcome = outbound_dispatch.dispatch_reply(
            settings, tenant_id=tenant_id, conversation_id=conversation_id,
            message_row_id=str(outbox_row["id"]) if (outbox_row or {}).get("id") else None,
            sender_type="system", notice=True, send=send,
        )
    except Exception as error:  # noqa: BLE001
        wamid = getattr(error, "sent_wamid", None)
        whatsapp_service.update_event(settings, tenant_id, message_id, "failed",
                                      "ack_sent_unrecorded" if wamid else "ack_unknown",
                                      response_message_id=wamid)
        return jsonify(ok=True, restock=action, delivery="sent" if wamid else "unknown")
    whatsapp_service.update_event(
        settings, tenant_id, message_id, "processed" if outcome.kind == "sent" else "failed",
        None if outcome.kind == "sent" else f"restock_ack_{outcome.kind}",
        response_message_id=outcome.wamid)
    return jsonify(ok=True, restock=action, delivery=outcome.kind)


def _staff_verify_turn(settings, *, channel, tenant_id: str, event: dict, code: str):
    """Answer a specialist's ``VERIFY <code>`` (Bookings Phase 3b, D-12), or None when the
    number has no pending code here (then it is an ordinary customer message).

    Nothing is stored as a customer message; the outcome is audited without the number or code.
    The reply is free-form text: the specialist has just messaged the business."""
    try:
        outcome, staff = bookings_admin_service.handle_verify_message(
            settings, tenant_id, "+" + str(event["customer_key"]).lstrip("+"), code)
    except Exception as error:  # noqa: BLE001 - fail closed: no reply, no customer turn
        db_errors.note(error, "persistence")
        logger.error("Staff number verification failed tenant=%s error=%s", tenant_id,
                     type(error).__name__)
        whatsapp_service.update_event(settings, tenant_id, event["message_id"], "failed",
                                      "staff_verify_failed")
        return jsonify(ok=True, staff_verify="error")
    if outcome == "none":
        return None
    text = bookings_admin_service.VERIFY_REPLIES[outcome].format(
        name=automations_service.first_name((staff or {}).get("display_name"), "there"),
        business=automations_service.business_name(settings, tenant_id))
    try:
        wamid = whatsapp_service.send_text(
            settings, phone_number_id=event["phone_number_id"], tenant_id=tenant_id,
            credentials_ref=channel.get("credentials_ref"), recipient=event["customer_key"],
            text=text)
    except Exception as error:  # noqa: BLE001 - the verification itself is already saved
        logger.error("Staff verification reply failed tenant=%s error=%s", tenant_id,
                     type(error).__name__)
        wamid = None
    whatsapp_service.update_event(settings, tenant_id, event["message_id"], "processed",
                                  response_message_id=wamid)
    return jsonify(ok=True, staff_verify=outcome)


def _hot_lead_takeover_turn(settings, *, channel, tenant_id: str, event: dict, conversation_id: str):
    """Answer a "Take over" tap on a Hot lead alert: only the tenant's own staff numbers may use it.

    The AI is paused on that conversation (the inbox's Take over, audited as "taken over from hot lead
    alert") and the staff member gets one confirmation. Nothing is sent to the customer."""
    message_id = event["message_id"]
    try:
        document = menu_service.load_document(settings, tenant_id)
        if not hot_lead_takeover.is_staff_sender(document, event["customer_key"]):
            whatsapp_service.update_event(settings, tenant_id, message_id, "ignored", "not_staff")
            return jsonify(ok=True, ignored=True, kind=event["kind"])
        name = hot_lead_takeover.take_over(settings, tenant_id=tenant_id,
                                           conversation_id=conversation_id)
    except Exception as error:  # noqa: BLE001 - fail closed: nothing was paused that we know of
        db_errors.note(error, "persistence")
        logger.error("Hot lead takeover failed tenant=%s error=%s", tenant_id, type(error).__name__)
        whatsapp_service.update_event(settings, tenant_id, message_id, "failed", "hot_lead_takeover_failed")
        return jsonify(ok=True, hot_lead_takeover="error")
    if name is None:
        whatsapp_service.update_event(settings, tenant_id, message_id, "ignored", "unknown_conversation")
        return jsonify(ok=True, ignored=True, kind=event["kind"])
    try:
        wamid = whatsapp_service.send_text(
            settings, phone_number_id=event["phone_number_id"], tenant_id=tenant_id,
            credentials_ref=channel.get("credentials_ref"), recipient=event["customer_key"],
            text=hot_lead_takeover.DONE_TEXT.format(name=name))
    except Exception as error:  # noqa: BLE001 - the AI is already paused; the confirmation is a courtesy
        logger.error("Hot lead takeover reply failed tenant=%s error=%s", tenant_id, type(error).__name__)
        wamid = None
    whatsapp_service.update_event(settings, tenant_id, message_id, "processed", response_message_id=wamid)
    return jsonify(ok=True, hot_lead_takeover=True)


def _send_ai_text(settings, *, channel: dict, phone_number_id: str, tenant_id: str,
                  recipient: str, text: str, menu_button: bool, staff_button: bool = False) -> str:
    """Send one automated AI text reply; with the Menu button setting on, as a one-button
    interactive message that opens the main menu (T1052).

    A reply too long for an interactive body, or an interactive send that was definitely
    rejected, goes as plain text ending with the "Reply *Menu* anytime" line. An ambiguous
    interactive failure is re-raised: the message may already be delivered, so nothing is resent.
    """
    credentials_ref = channel.get("credentials_ref")
    if staff_button:
        # T1056: the honest handover offer carries a "Talk to staff" button; the reply itself also
        # says "reply talk to a person", so a rejected or too-long interactive send loses nothing.
        if len(text) <= menu_service.MENU_BUTTON_BODY_LIMIT:
            try:
                return whatsapp_service.send_buttons(
                    settings,
                    phone_number_id=phone_number_id,
                    tenant_id=tenant_id,
                    credentials_ref=credentials_ref,
                    recipient=recipient,
                    body=text,
                    buttons=[{"id": menu_service.PERMANENT_STAFF_ACTION,
                              "title": menu_service.STAFF_BUTTON_TITLE}],
                )
            except whatsapp_service.WhatsAppSendError as error:
                if error.ambiguous:
                    raise
                logger.warning("Staff button send rejected; using text tenant=%s code=%s",
                               tenant_id, error.provider_code or error.http_status)
            except (ServiceError, ValueError) as error:
                logger.warning("Staff button send unavailable; using text tenant=%s error=%s",
                               tenant_id, type(error).__name__)
        menu_button = False
    if menu_button:
        if len(text) <= menu_service.MENU_BUTTON_BODY_LIMIT:
            try:
                return whatsapp_service.send_buttons(
                    settings,
                    phone_number_id=phone_number_id,
                    tenant_id=tenant_id,
                    credentials_ref=credentials_ref,
                    recipient=recipient,
                    body=text,
                    buttons=[{"id": menu_service.PERMANENT_MAIN_ACTION,
                              "title": menu_service.MENU_BUTTON_TITLE}],
                )
            except whatsapp_service.WhatsAppSendError as error:
                if error.ambiguous:
                    raise
                logger.warning("Menu button send rejected; using text tenant=%s code=%s",
                               tenant_id, error.provider_code or error.http_status)
            except (ServiceError, ValueError) as error:
                logger.warning("Menu button send unavailable; using text tenant=%s error=%s",
                               tenant_id, type(error).__name__)
        hinted = f"{text}\n\n{menu_service.MENU_HINT_LINE}"
        if len(hinted) <= 4096:
            text = hinted
    return whatsapp_service.send_text(
        settings,
        phone_number_id=phone_number_id,
        tenant_id=tenant_id,
        credentials_ref=credentials_ref,
        recipient=recipient,
        text=text,
    )


def _menu_button_from_response(response) -> bool:
    """The tenant's ``menu_button`` setting, read from the context the bot turn already loaded
    (so an ordinary reply costs no extra settings read). Anything unexpected means off."""
    bot_settings = getattr(getattr(response, "context", None), "settings", None)
    if not isinstance(bot_settings, dict):
        return False
    return menu_service.menu_button_enabled({"configuration": bot_settings.get("configuration")})


# T1075: a returning customer whose previous inbound message is older than this gets the
# greeting-only main menu for a bare "hi" (inside the gap the AI answers, as before).
RETURNING_GREETING_GAP = timedelta(hours=12)


def _returning_gap_elapsed(previous: Any) -> bool:
    """True when ``previous`` (a datetime) is older than RETURNING_GREETING_GAP. Anything that
    is not a datetime (no previous message, bad data) means False: today's behaviour."""
    if not isinstance(previous, datetime):
        return False
    if previous.tzinfo is None:
        previous = previous.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - previous > RETURNING_GREETING_GAP


def _note_first_contact(state: dict, settings, *, tenant_id: str, channel: dict, channel_id: str,
                        event: dict, customer: dict | None, conversation: dict | None) -> None:
    """Remember in ``state`` that this inbound text is the customer's first ever (T1052).

    Looked at before any automated work, from the messages store. Never raises: when the lookup
    fails the message is simply treated as not first (no menu, today's behaviour).
    """
    if not customer or not conversation or not settings.whatsapp_send_enabled:
        return
    try:
        first = customer_service.is_first_inbound(
            settings, tenant_id, str(customer["id"]), event["message_id"])
    except Exception as error:  # noqa: BLE001 - treated as "not first"
        logger.info("First-contact lookup failed tenant=%s error=%s", tenant_id,
                    type(error).__name__)
        return
    returning = False
    if first is not True:
        # T1075: a bare greeting from a customer who has been away gets the menu too. Only
        # greetings are looked up, so ordinary messages cost no extra query.
        if first is not False or not menu_service.is_greeting(event["text"]):
            return
        try:
            previous = customer_service.last_inbound_before(
                settings, tenant_id, str(customer["id"]), event["message_id"])
        except Exception as error:  # noqa: BLE001 - treated as "not returning"
            logger.info("Returning-customer lookup failed tenant=%s error=%s", tenant_id,
                        type(error).__name__)
            return
        if not _returning_gap_elapsed(previous):
            return
        returning = True
    state["first_contact"] = {
        "tenant_id": tenant_id, "channel": channel, "channel_id": channel_id,
        "message_id": event["message_id"], "phone_number_id": event["phone_number_id"],
        "customer_key": event["customer_key"], "customer": customer,
        "conversation": conversation, "main_menu_sent": False, "handled": False,
        "returning": returning,
    }


def _first_contact_allowed(settings, tenant_id: str, conversation: dict):
    """The tenant document when the first-contact menu may be sent now, else None.

    Needs the menu enabled and valid with ``first_contact`` on, sending on, an active AI mode
    (not paused or handled by a person) and no plan AI pause. Anything unreadable means no menu.
    """
    try:
        document = menu_service.load_document(settings, tenant_id) or {}
        if not menu_service.first_contact_enabled(document):
            return None
        mode, _attention = _automation_state(settings, tenant_id, conversation)
        if mode != "ai_active":
            return None
        if _plan_pause_state(settings, tenant_id).paused:
            return None
        return document
    except Exception as error:  # noqa: BLE001 - no menu rather than a broken turn
        logger.info("First-contact settings unreadable tenant=%s error=%s", tenant_id,
                    type(error).__name__)
        return None


def _first_contact_greeting_turn(settings, state: dict, first: dict, *, event: dict, channel: dict,
                                 customer: dict | None, customer_key: str, conversation: dict):
    """A greeting-only first message: the main menu (its welcome text) and no AI call.

    Returns the webhook response, or None to let the message take the ordinary path.
    """
    tenant_id = first["tenant_id"]
    document = _first_contact_allowed(settings, tenant_id, conversation)
    if document is None:
        return None
    ctx = menu_service.MenuContext(
        settings=settings, tenant_id=tenant_id, wa_id=customer_key, document=document,
        channel=channel, phone_number_id=event["phone_number_id"], customer=customer,
        conversation=conversation, message_id=event["message_id"])
    try:
        reply = menu_service.first_contact_menu(
            document, greeting_only=True,
            quotations_enabled=menu_service.quotations_offered(ctx))
    except Exception:  # noqa: BLE001 - a menu bug must not break the AI path
        logger.exception("First-contact menu build failed tenant=%s", tenant_id)
        return None
    first["handled"] = True
    outbox_row, outbox_state = _record_menu_outbound(
        settings, tenant_id, first["channel_id"], str(conversation["id"]),
        event["message_id"], reply)
    if outbox_state == "already_sent":
        whatsapp_service.update_event(
            settings, tenant_id, event["message_id"], "processed",
            response_message_id=(outbox_row or {}).get("provider_message_id"))
        return jsonify(ok=True, menu=True, duplicate_reply=True)
    if outbox_state == "ambiguous":
        whatsapp_service.update_event(settings, tenant_id, event["message_id"], "failed",
                                      "ambiguous_send")
        return jsonify(ok=True, ambiguous=True)
    return _dispatch_menu_reply(
        settings, channel=channel, phone_number_id=event["phone_number_id"],
        tenant_id=tenant_id, conversation=conversation, customer_key=customer_key,
        menu_reply=reply, outbox_row=outbox_row, inbound_message_id=event["message_id"])


def _first_contact_followup(settings, state: dict, first: dict) -> None:
    """After the ordinary handling of a customer's first real message: the main menu as a
    SECOND message ("Here's what else I can help with:"). Best effort: any failure is logged.

    Sent only when the first handling really delivered a reply, the main menu was not already
    sent, and the conversation is still in AI mode. The outbox row is keyed
    ``<inbound id>:first_menu`` so a retry can never send it twice.
    """
    if first.get("main_menu_sent") or first.get("returning"):
        return  # T1075: a returning customer's greeting is menu-only, never a second menu
    tenant_id = first["tenant_id"]
    conversation = first["conversation"]
    existing = customer_service.find_outbound_reply(
        settings, tenant_id, first["channel_id"], first["message_id"])
    if not (existing or {}).get("provider_message_id"):
        return  # the first handling produced no customer reply
    document = _first_contact_allowed(settings, tenant_id, conversation)
    if document is None:
        return
    ctx = menu_service.MenuContext(
        settings=settings, tenant_id=tenant_id, wa_id=first["customer_key"], document=document,
        channel=first["channel"], phone_number_id=first["phone_number_id"],
        customer=first["customer"], conversation=conversation, message_id=first["message_id"])
    reply = menu_service.first_contact_menu(
        document, greeting_only=False, quotations_enabled=menu_service.quotations_offered(ctx))
    outbox_row, outbox_state = _record_menu_outbound(
        settings, tenant_id, first["channel_id"], str(conversation["id"]),
        first["message_id"], reply, reply_to=f"{first['message_id']}:first_menu")
    if outbox_state in ("already_sent", "ambiguous"):
        return
    channel = first["channel"]
    phone_number_id = first["phone_number_id"]
    customer_key = first["customer_key"]

    def _send() -> str:
        result = _send_menu_reply(settings, channel, phone_number_id, tenant_id, customer_key, reply)
        if result.outcome == "sent" and result.wamid:
            return result.wamid
        raise outbound_dispatch.SendFailed(
            result.error_code or ("ambiguous_send" if result.outcome == "uncertain"
                                  else "menu_delivery_failed"),
            (result.error_message or "First-contact menu delivery failed")[:500],
            ambiguous=result.outcome == "uncertain")

    outcome = outbound_dispatch.dispatch_reply(
        settings, tenant_id=tenant_id, conversation_id=str(conversation["id"]),
        message_row_id=str(outbox_row["id"]) if (outbox_row or {}).get("id") else None,
        sender_type="assistant", send=_send)
    logger.info("First-contact menu tenant=%s outcome=%s", tenant_id, outcome.kind)


def _whatsapp_webhook_turn(state: dict):
    settings = context().settings
    raw_body = request.get_data(cache=True)
    if not whatsapp_service.verify_signature(
        raw_body, request.headers.get("X-Hub-Signature-256"), settings.whatsapp_app_secret
    ):
        return jsonify(ok=False, error="Invalid webhook signature."), 403
    payload = None
    try:
        payload = request.get_json(silent=True)
        event = whatsapp_service.parse_event(payload)
    except (TypeError, ValueError):
        event = None
    # WhatsApp coexistence (T1041/T1043): phone replies (echoes), chat-history chunks, contact syncs
    # and account_update for a Business-app number. Off by default; with the flag off this does
    # nothing and the delivery is handled exactly as before. A delivery can carry these changes AND
    # ordinary messages/statuses: every change is handled independently, so neither kind is dropped
    # because the other is present. The delivery is answered 2xx only if all of it was handled (or
    # ignored on purpose and idempotently); a coexistence change that could not be stored makes it a
    # 503 AFTER the rest has been processed, and Meta's redelivery repeats only idempotent work.
    coexistence_counts = None
    coexistence_failed = False
    if coexistence_service.enabled() and coexistence_service.has_coexistence_fields(payload):
        try:
            coexistence_counts = coexistence_service.handle(settings, payload)
        except Exception as error:  # noqa: BLE001
            coexistence_failed = True
            logger.error("Coexistence webhook failed type=%s", type(error).__name__)
    response = _whatsapp_webhook_deliver(state, settings, payload, event, coexistence_counts)
    if coexistence_failed:
        return jsonify(ok=False, error="Temporarily unavailable."), 503
    return response


def _whatsapp_webhook_deliver(state, settings, payload, event, coexistence_counts):
    """One verified delivery, then (T1052) the optional first-contact menu as a second message."""
    response = _whatsapp_webhook_deliver_inner(state, settings, payload, event, coexistence_counts)
    first = state.get("first_contact")
    if first and not first.get("handled"):
        first["handled"] = True
        try:
            _first_contact_followup(settings, state, first)
        except Exception as error:  # noqa: BLE001 - the menu must never break or repeat the reply
            logger.error("First-contact menu failed tenant=%s error=%s",
                         first.get("tenant_id"), type(error).__name__)
    return response


def _whatsapp_webhook_deliver_inner(state, settings, payload, event, coexistence_counts):
    """The ordinary part of one verified delivery (messages, statuses, templates, reactions).
    ``coexistence_counts`` is what the coexistence handler stored for the same delivery (or None)."""
    co = {"coexistence": coexistence_counts} if coexistence_counts is not None else {}
    # Customer reactions (T1035) are feedback only: stored on their own, best effort, and never part
    # of how the rest of the delivery is handled (a text beside one is still handled normally; a
    # reaction alone is still acknowledged as ignored, exactly as before).
    reactions = whatsapp_service.parse_reaction_events(payload)
    if reactions:
        feedback_service.capture(settings, reactions)
    # WhatsApp cart orders (T1055). Only for a tenant that linked a catalogue and only for that
    # catalogue's carts; anything else is acknowledged and ignored exactly as before. Parsed even
    # when the same delivery also carries an ordinary message (T1076): Meta can batch both.
    cart_orders = whatsapp_service.parse_order_events(payload)
    handled_orders = 0
    for cart in cart_orders:
        try:
            handled_orders += 1 if _cart_order_turn(settings, cart) else 0
        except Exception as error:  # noqa: BLE001 - never fail the whole delivery on one cart
            logger.error("Cart order failed type=%s", type(error).__name__)
    if handled_orders:
        co = {**co, "orders": handled_orders}
    if event is not None and not _batched_template_opt_outs(settings, payload, event):
        # Nothing of this delivery was accepted yet: Meta redelivers it all (fail closed).
        return jsonify(ok=False, error="Temporarily unavailable."), 503
    if event is None:
        # A delivery-status webhook describes a message we sent. It carries no customer
        # message id, so it is never claimed in whatsapp_webhook_events; applying it is
        # idempotent instead (see customers.update_delivery_status).
        statuses = whatsapp_service.parse_status_events(payload)
        if statuses:
            _apply_delivery_statuses(settings, statuses)
        # Template review results and category changes (account-level fields). Applied
        # only to the one tenant that owns the account; duplicates are ignored. Checked even
        # when the same delivery also carried message statuses, so neither is dropped.
        if message_templates_service.is_template_webhook(payload):
            changed = message_templates_service.handle_webhook(settings, payload)
            if statuses:
                return jsonify(ok=True, statuses=len(statuses), templates=changed, **co)
            return jsonify(ok=True, templates=changed, **co)
        if statuses:
            return jsonify(ok=True, statuses=len(statuses), **co)
        if co:
            return jsonify(ok=True, **co)
        return jsonify(ok=True, ignored=True)
    if event["kind"] != "text":
        action_id = str(event.get("action_id") or "")
        consent_action = messaging_consent.button_action(event)
        restock_tap = restock_service.parse_button(action_id)
        remind_tap = booking_reminders_service.parse_button(action_id)
        booking_tap = booking_flow_service.parse_action(action_id)
        promo_tap = menu_service.parse_promo(action_id)
        takeover_conversation = hot_lead_takeover.parse_button(action_id)
        # T1063: the completion of a WhatsApp Flow we sent (interactive type nfm_reply).
        flow_tap = event.get("action_type") == "nfm_reply"
        parsed = None
        document = None
        if (consent_action is None and restock_tap is None and remind_tap is None
                and booking_tap is None and promo_tap is None and takeover_conversation is None
                and not flow_tap
                and not action_id.startswith(menu_service.ACTION_PREFIX + ".")):
            # Not one of our menu ids (or menus are off): acknowledge and ignore, exactly
            # as an unsupported interactive message behaved before menus existed.
            logger.info(
                "Interactive inbound acknowledged without routing channel=%s action_type=%s",
                event["phone_number_id"],
                event["action_type"],
            )
            return jsonify(ok=True, ignored=True, kind=event["kind"])
        channel = whatsapp_service.resolve_channel(settings, event["phone_number_id"])
        if channel is None:
            if booking_tap is not None:  # as an unknown interactive id behaved before bookings
                return jsonify(ok=True, ignored=True, kind=event["kind"])
            return jsonify(ok=False, error="Unknown or inactive channel."), 404
        tenant_id = str(channel["tenant_id"])
        channel_id = str(channel["channel_id"])
        if booking_tap is not None and not booking_flow_service.enabled(
                (menu_service.load_document(settings, tenant_id) or {}).get("configuration")):
            # Bookings off: a booking id is not ours to act on, exactly as before (acknowledged,
            # not claimed, nothing sent).
            logger.info("Interactive inbound acknowledged without routing channel=%s action_type=%s",
                        event["phone_number_id"], event["action_type"])
            return jsonify(ok=True, ignored=True, kind=event["kind"])
        flow_response = None
        if flow_tap:
            document = menu_service.load_document(settings, tenant_id)
            if not (menu_service.is_enabled(document)
                    and menu_service.flow_config(document) is not None):
                # Not a Flow this tenant sends: acknowledge and ignore, nothing claimed or sent.
                logger.info("Flow reply ignored (Flow off) tenant=%s", tenant_id)
                return jsonify(ok=True, ignored=True, kind=event["kind"])
            flow_response = (
                None if event.get("flow_response_oversized")
                else menu_service.parse_flow_response(event.get("flow_response"))
            )
        elif consent_action is None and restock_tap is None and remind_tap is None \
                and booking_tap is None and takeover_conversation is None:
            document = menu_service.load_document(settings, tenant_id)
            parsed = menu_service.parse_action(action_id)
            # T1099: the Place order / Change list taps belong to the one switch
            # quotations.place_order, not to the general menu switch.
            order_tap = (
                parsed.selection is not None
                and parsed.selection.step in quote_order_service.STEPS
                and saas_quotations.place_order_enabled((document or {}).get("configuration")))
            # A promotion's quick-reply button (p1.*) is the tenant's own message: it is answered
            # whether or not the main menu is on (a stale one gets the menu, or a plain note).
            # T1056: the "Talk to staff" button on the honest handover offer works even when the
            # tenant's menu is switched off.
            if promo_tap is None and not order_tap and ((not menu_service.is_enabled(document)
                    and action_id != menu_service.PERMANENT_STAFF_ACTION) or (
                parsed.selection is None and not parsed.expired
            )):
                logger.info(
                    "Interactive menu ignored (disabled or unknown) tenant=%s", tenant_id
                )
                return jsonify(ok=True, ignored=True, kind=event["kind"])
        if not whatsapp_service.claim_event(
            settings, tenant_id, channel_id, event["message_id"], event["customer_key"]
        ):
            return jsonify(ok=True, duplicate=True)
        # S1: the message is now accepted. From here a database failure must fail
        # closed (see whatsapp_webhook), never fall through to an AI reply.
        state["accepted"] = {
            "tenant_id": str(channel["tenant_id"]),
            "channel": channel,
            "channel_id": str(channel["channel_id"]),
            "phone_number_id": event["phone_number_id"],
            "customer_key": event["customer_key"],
            "message_id": event["message_id"],
            "conversation": None,
        }

        if takeover_conversation is not None:
            # A "Take over" tap on a Hot lead alert (T1057). The staff number is never stored as a
            # customer; a tap from any other number is ignored.
            return _hot_lead_takeover_turn(settings, channel=channel, tenant_id=tenant_id,
                                           event=event, conversation_id=takeover_conversation)

        customer = None
        conversation = None
        try:
            customer = customer_service.get_or_create_customer(
                settings, tenant_id, channel_id, event["customer_key"], **_identity_args(event)
            )
            conversation = customer_service.get_or_create_conversation(
                settings, tenant_id, customer["id"], channel_id
            )
            stored_body = event.get("action_title") or None
            stored_payload = event
            if flow_tap:
                # The raw reply is never stored: only what passed validation, as a conversation
                # record staff can read ("Flow completed: demo_request" plus the form values).
                stored_body = (flow_response.summary() if flow_response
                               else "Flow completed (reply not readable)")
                stored_payload = {
                    key: value for key, value in event.items()
                    if key not in ("flow_response", "flow_response_oversized")
                }
                stored_payload["flow_completion"] = (
                    {"choice": flow_response.choice, "fields": flow_response.fields,
                     "consent": flow_response.consent}
                    if flow_response else {"invalid": True}
                )
            customer_service.save_message(
                settings,
                tenant_id,
                channel_id,
                str(conversation["id"]),
                direction="inbound",
                sender_type="customer",
                provider_message_id=event["message_id"],
                message_type="interactive",
                body_text=stored_body,
                payload=stored_payload,
            )
            # The stored payload keeps the key Meta sent; everything after uses the canonical one.
            event = _canonical_event(event, customer)
            state["accepted"]["customer_key"] = event["customer_key"]
        except Exception as error:  # noqa: BLE001 - never block the acknowledgement
            db_errors.note(error, "persistence")
            logger.error(
                "Interactive persistence failed tenant=%s error=%s",
                tenant_id,
                type(error).__name__,
            )

        _touch_conversation(settings, tenant_id, conversation)
        state["accepted"]["conversation"] = conversation
        if conversation is None:
            _db_gate("persistence")  # mode never read: fail closed if DB is down
        mode, _attention = _automation_state(settings, tenant_id, conversation)
        if mode == "unavailable" and db_errors.unavailable_stage():
            raise _DbUnavailable("mode_read")  # human-mode unknown: no reply at all
        if consent_action is not None:
            _db_gate("persistence")
            handled = _consent_turn(
                settings,
                tenant_id=tenant_id,
                channel=channel,
                channel_id=channel_id,
                phone_number_id=event["phone_number_id"],
                conversation=conversation,
                customer=customer,
                customer_key=event["customer_key"],
                message_id=event["message_id"],
                action=consent_action,
                label=str(event.get("action_title") or action_id),
                typed=False,
                context_id=event.get("context_id"),
            )
            if handled is not None:
                return handled
            whatsapp_service.update_event(
                settings, tenant_id, event["message_id"], "failed", "consent_not_recorded"
            )
            return jsonify(ok=True, ignored=True, kind=event["kind"])
        if remind_tap is not None:
            _db_gate("persistence")
            return _booking_remind_turn(
                settings, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
                phone_number_id=event["phone_number_id"], conversation=conversation,
                customer=customer, customer_key=event["customer_key"],
                message_id=event["message_id"], booking_id=remind_tap,
            )
        if booking_tap is not None:
            _db_gate("persistence")
            return _booking_tap_turn(
                settings, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
                phone_number_id=event["phone_number_id"], conversation=conversation,
                customer=customer, customer_key=event["customer_key"],
                message_id=event["message_id"], action_id=action_id, mode=mode)
        if restock_tap is not None:
            _db_gate("persistence")
            return _restock_turn(
                settings, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
                phone_number_id=event["phone_number_id"], conversation=conversation,
                customer=customer, customer_key=event["customer_key"],
                message_id=event["message_id"], tap=restock_tap,
            )
        if mode != "ai_active":
            return _skip_automation(
                settings,
                tenant_id=tenant_id,
                conversation=conversation,
                message_id=event["message_id"],
                mode=mode,
                human_asked=bool(
                    parsed is not None and parsed.selection is not None
                    and parsed.selection.step == "staff"
                ),
            )
        state["mode_verified"] = True
        _db_gate("persistence")
        booking_menu_step = menu_service.booking_request(document, action_id=action_id)
        if booking_menu_step is not None:
            return _menu_booking_turn(
                settings, step=booking_menu_step, tenant_id=tenant_id, channel=channel,
                channel_id=channel_id, phone_number_id=event["phone_number_id"],
                conversation=conversation, customer=customer,
                customer_key=event["customer_key"], message_id=event["message_id"],
                document=document)
        ctx = menu_service.MenuContext(
            settings=settings,
            tenant_id=tenant_id,
            wa_id=event["customer_key"],
            document=document,
            channel=channel,
            phone_number_id=event["phone_number_id"],
            customer=customer,
            conversation=conversation,
            message_id=event["message_id"],
        )
        if promo_tap is not None and promo_tap[0] == "book":
            booked = _promo_book_turn(
                settings, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
                phone_number_id=event["phone_number_id"], conversation=conversation,
                customer=customer, customer_key=event["customer_key"],
                message_id=event["message_id"], document=document)
            if booked is not None:
                return booked
            reply = menu_service.promo_fallback(ctx)
        elif flow_tap:
            reply = menu_service.handle_flow_reply(ctx, flow_response)
            if reply is not None and reply.issue_quotation:
                return _flow_quotation_turn(
                    settings, reply, tenant_id=tenant_id, channel=channel,
                    channel_id=channel_id, phone_number_id=event["phone_number_id"],
                    conversation=conversation, customer=customer,
                    customer_key=event["customer_key"], message_id=event["message_id"],
                    document=document,
                    profile_name=event.get("profile_name"))
        else:
            if (conversation and parsed is not None and parsed.selection is not None
                    and parsed.selection.step == "qget"
                    and quotation_flow.has_active_request(
                        settings, tenant_id, str(conversation["id"])) is not None):
                # T1094 "Get quotation": run as if the customer asked for it in words, so the
                # quotation, its PDF and the follow-ups are exactly those of a typed request
                # (idempotency key = this tap's message id).
                issued = _quotation_or_delivery_turn(
                    settings, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
                    phone_number_id=event["phone_number_id"], conversation=conversation,
                    customer=customer, customer_key=event["customer_key"],
                    message_id=event["message_id"], text=menu_quote.GET_QUOTATION_TEXT,
                    profile_name=event.get("profile_name"))
                if issued is not None:
                    return issued
            reply = menu_service.handle_action(ctx, action_id)
        if reply is None:
            whatsapp_service.update_event(
                settings, tenant_id, event["message_id"], "failed", "menu_no_reply"
            )
            return jsonify(ok=True, ignored=True, kind=event["kind"])
        outbox_row, outbox_state = _record_menu_outbound(
            settings,
            tenant_id,
            channel_id,
            str(conversation["id"]) if conversation else None,
            event["message_id"],
            reply,
        )
        if outbox_state == "already_sent":
            existing = (outbox_row or {}).get("provider_message_id")
            whatsapp_service.update_event(
                settings,
                tenant_id,
                event["message_id"],
                "processed",
                response_message_id=existing,
            )
            return jsonify(ok=True, menu=True, duplicate_reply=True)
        if outbox_state == "ambiguous":
            whatsapp_service.update_event(
                settings, tenant_id, event["message_id"], "failed", "ambiguous_send"
            )
            return jsonify(ok=True, ambiguous=True)
        tap_response = _dispatch_menu_reply(
            settings,
            channel=channel,
            phone_number_id=event["phone_number_id"],
            tenant_id=tenant_id,
            conversation=conversation,
            customer_key=event["customer_key"],
            menu_reply=reply,
            outbox_row=outbox_row,
            inbound_message_id=event["message_id"],
        )
        if getattr(reply, "consent_due", False):  # T1099: asked after the order, never before
            _maybe_ask_consent(
                settings, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
                phone_number_id=event["phone_number_id"], conversation=conversation,
                customer=customer, customer_key=event["customer_key"])
        return tap_response
    channel = whatsapp_service.resolve_channel(settings, event["phone_number_id"])
    if channel is None:
        return jsonify(ok=False, error="Unknown or inactive channel."), 404
    if not whatsapp_service.claim_event(
        settings,
        str(channel["tenant_id"]),
        str(channel["channel_id"]),
        event["message_id"],
        event["customer_key"],
    ):
        return jsonify(ok=True, duplicate=True)
    # S1: the message is now accepted. From here a database failure must fail
    # closed (see whatsapp_webhook), never fall through to an AI reply.
    state["accepted"] = {
        "tenant_id": str(channel["tenant_id"]),
        "channel": channel,
        "channel_id": str(channel["channel_id"]),
        "phone_number_id": event["phone_number_id"],
        "customer_key": event["customer_key"],
        "message_id": event["message_id"],
        "conversation": None,
    }

    tenant_id = str(channel["tenant_id"])
    channel_id = str(channel["channel_id"])
    customer_key = event["customer_key"]

    # --- Bookings Phase 3b: a specialist verifying their number ------------------
    # "VERIFY 123456" from a number with a pending code is handled here, BEFORE any customer
    # record, conversation or AI turn exists for it; anything else continues as usual.
    verify_code = bookings_admin_service.parse_verify(event.get("text"))
    if verify_code is not None:
        handled = _staff_verify_turn(settings, channel=channel, tenant_id=tenant_id,
                                     event=event, code=verify_code)
        if handled is not None:
            return handled

    # --- tenant-isolated customer / conversation / message persistence -------
    # These writes are non-fatal: a persistence problem must not prevent a
    # 200 to Meta (which would trigger redelivery), but they are logged so
    # the gap is visible. The existing whatsapp_conversations jsonb writes are
    # preserved during the transition.
    customer = None
    conversation = None
    try:
        customer = customer_service.get_or_create_customer(
            settings, tenant_id, channel_id, customer_key, **_identity_args(event)
        )
        conversation = customer_service.get_or_create_conversation(
            settings, tenant_id, customer["id"], channel_id
        )
        customer_service.save_message(
            settings,
            tenant_id,
            channel_id,
            str(conversation["id"]),
            direction="inbound",
            sender_type="customer",
            provider_message_id=event["message_id"],
            message_type="text",
            body_text=event["text"],
            payload=event,
        )
        # The stored payload keeps the key Meta sent; everything after uses the canonical one
        # (the phone once the customer has one), so a BSUID message reaches the same customer.
        event = _canonical_event(event, customer)
        customer_key = event["customer_key"]
        state["accepted"]["customer_key"] = customer_key
    except Exception as error:  # noqa: BLE001 - never block webhook ack on persistence
        db_errors.note(error, "persistence")
        logger.error(
            "Customer/conversation/inbound persistence failed tenant=%s error=%s",
            tenant_id,
            type(error).__name__,
        )
    _touch_conversation(settings, tenant_id, conversation)
    _note_first_contact(state, settings, tenant_id=tenant_id, channel=channel,
                        channel_id=channel_id, event=event, customer=customer,
                        conversation=conversation)

    # --- per-conversation AI control, decided BEFORE any automated work ---------
    # Paused / human-handled conversations get no model call, no tools, no menu and
    # no automated reply. The dispatch boundary rechecks the mode under the row lock
    # immediately before any send, which covers turns already in flight.
    human_asked = human_request_service.is_human_request(event["text"])
    state["accepted"]["conversation"] = conversation
    if conversation is None:
        _db_gate("persistence")  # mode never read: fail closed if DB is down
    mode, _attention = _automation_state(settings, tenant_id, conversation)
    if mode == "unavailable" and db_errors.unavailable_stage():
        raise _DbUnavailable("mode_read")  # human-mode unknown: no reply at all
    # The customer's own messaging choice (STOP / START, or YES / NO to the opt-in
    # question) is honoured in every mode, before any automated work.
    consent_action = messaging_consent.classify_text(event["text"])
    if consent_action and conversation and customer:
        _db_gate("persistence")
        handled = _consent_turn(
            settings,
            tenant_id=tenant_id,
            channel=channel,
            channel_id=channel_id,
            phone_number_id=event["phone_number_id"],
            conversation=conversation,
            customer=customer,
            customer_key=customer_key,
            message_id=event["message_id"],
            action=consent_action,
            label=messaging_consent.normalise(event["text"]),
            typed=True,
        )
        if handled is not None:
            return handled
    if mode != "ai_active":
        return _skip_automation(
            settings,
            tenant_id=tenant_id,
            conversation=conversation,
            message_id=event["message_id"],
            mode=mode,
            human_asked=human_asked,
        )
    state["mode_verified"] = True
    _db_gate("persistence")
    if human_asked and conversation:
        # Bookings 4b-1: asking for a person in the middle of a booking is a booking_request.
        booking_reason = _booking_human_reason(settings, tenant_id, conversation)
        return _handle_human_request(
            settings,
            tenant_id=tenant_id,
            channel=channel,
            channel_id=channel_id,
            phone_number_id=event["phone_number_id"],
            conversation=conversation,
            customer=customer,
            customer_key=customer_key,
            message_id=event["message_id"],
            **({} if booking_reason is None else {
                "reason": booking_reason[0],
                "details": {"why": "human", "flow": "booking_flow", "intent": booking_reason[1]},
                "requested_product": "Booking request: the customer asked for a person"}),
        )
    # Discounts, special pricing and price negotiation are human decisions (approved
    # Stage 3 decision Q2): pause the AI for this conversation and hand over to staff.
    if conversation and quotation_intent.is_discount_request(event["text"]):
        return _handle_human_request(
            settings,
            tenant_id=tenant_id,
            channel=channel,
            channel_id=channel_id,
            phone_number_id=event["phone_number_id"],
            conversation=conversation,
            customer=customer,
            customer_key=customer_key,
            message_id=event["message_id"],
            source="discount_request",
            requested_product=(
                "Discount or special pricing requested: " + event["text"][:150]
            ),
            acknowledgement=DISCOUNT_ACKNOWLEDGEMENT,
            ack_kind="discount_request_ack",
        )

    # T1052: a greeting-only first message gets the main menu and nothing else (no AI call).
    first = state.get("first_contact")
    if first and conversation and menu_service.is_greeting(event["text"]):
        handled = _first_contact_greeting_turn(
            settings, state, first, event=event, channel=channel, customer=customer,
            customer_key=customer_key, conversation=conversation)
        if handled is not None:
            return handled
        if first.get("returning"):
            first["handled"] = True  # a returning greeting never gets the follow-up menu

    # Explicit menu commands: "menu", "order <number>", a legacy option name, or a
    # possibly configured row label. Lowercase ordinary chat stays on the AI path
    # without a settings read; the authoritative label check happens after load.
    if (
        menu_service.is_menu_command(event["text"])
        or menu_service.could_be_configured_label(event["text"])
    ):
        document = menu_service.load_document(settings, tenant_id)
        if menu_service.is_enabled(document) and menu_service.is_menu_command(
            event["text"], document
        ):
            menu_ctx = menu_service.MenuContext(
                settings=settings,
                tenant_id=tenant_id,
                wa_id=customer_key,
                document=document,
                channel=channel,
                phone_number_id=event["phone_number_id"],
                customer=customer,
                conversation=conversation,
                message_id=event["message_id"],
            )
            booking_menu_step = menu_service.booking_request(document, text=event["text"])
            if booking_menu_step is not None:
                return _menu_booking_turn(
                    settings, step=booking_menu_step, tenant_id=tenant_id, channel=channel,
                    channel_id=channel_id, phone_number_id=event["phone_number_id"],
                    conversation=conversation, customer=customer, customer_key=customer_key,
                    message_id=event["message_id"], document=document)
            try:
                menu_reply = menu_service.handle_text(menu_ctx, event["text"])
            except Exception:  # noqa: BLE001 - a menu bug must not break the AI path
                logger.exception("Menu text handling failed tenant=%s", tenant_id)
                menu_reply = None
            if menu_reply is not None:
                if first and menu_service.is_main_menu_reply(menu_reply):
                    first["main_menu_sent"] = True  # the customer typed "menu": no second menu
                outbox_row, outbox_state = _record_menu_outbound(
                    settings,
                    tenant_id,
                    channel_id,
                    str(conversation["id"]) if conversation else None,
                    event["message_id"],
                    menu_reply,
                )
                if outbox_state == "already_sent":
                    existing = (outbox_row or {}).get("provider_message_id")
                    whatsapp_service.update_event(
                        settings,
                        tenant_id,
                        event["message_id"],
                        "processed",
                        response_message_id=existing,
                    )
                    return jsonify(ok=True, menu=True, duplicate_reply=True)
                if outbox_state == "ambiguous":
                    whatsapp_service.update_event(
                        settings, tenant_id, event["message_id"], "failed", "ambiguous_send"
                    )
                    return jsonify(ok=True, ambiguous=True)
                return _dispatch_menu_reply(
                    settings,
                    channel=channel,
                    phone_number_id=event["phone_number_id"],
                    tenant_id=tenant_id,
                    conversation=conversation,
                    customer_key=customer_key,
                    menu_reply=menu_reply,
                    outbox_row=outbox_row,
                    inbound_message_id=event["message_id"],
                )

    # An explicit request for the PDF of an existing quotation. This is handled
    # deterministically (and only when the tenant has opted in and sending works), so
    # the document is built from the persisted quotation rather than model output.
    if saas_quotations.is_pdf_request(event["text"]):
        try:
            document = menu_service.load_document(settings, tenant_id)
            quotations_enabled = saas_quotations.quotations_enabled(
                (document or {}).get("configuration")
            )
        except Exception as error:  # noqa: BLE001 - fall through to the AI path
            db_errors.note(error, "settings_read")
            logger.error(
                "Quotation settings read failed tenant=%s error=%s",
                tenant_id,
                type(error).__name__,
            )
            quotations_enabled = False
        if quotations_enabled and settings.whatsapp_send_enabled:
            try:
                quotation = saas_quotations.latest_quotation_for_customer(
                    settings, tenant_id, customer_key
                )
            except Exception as error:  # noqa: BLE001 - never fail on a lookup
                logger.error(
                    "Quotation lookup failed tenant=%s error=%s",
                    tenant_id,
                    type(error).__name__,
                )
                quotation = None
            if quotation is not None:
                delivery = _deliver_quotation_pdf(
                    settings,
                    tenant_id=tenant_id,
                    channel=channel,
                    channel_id=channel_id,
                    conversation=conversation,
                    customer_key=customer_key,
                    quotation=quotation,
                    inbound_message_id=event["message_id"],
                    phone_number_id=event["phone_number_id"],
                )
                _schedule_followups(settings, tenant_id, quotation=quotation,
                                    delivery=delivery, conversation=conversation,
                                    customer=customer, channel_id=channel_id)
                if delivery["outcome"] in {"sent", "already"}:
                    whatsapp_service.update_event(
                        settings,
                        tenant_id,
                        event["message_id"],
                        "processed",
                        response_message_id=delivery.get("wamid"),
                    )
                else:
                    whatsapp_service.update_event(
                        settings,
                        tenant_id,
                        event["message_id"],
                        "failed",
                        "quotation_document_uncertain"
                        if delivery["outcome"] == "uncertain"
                        else "quotation_document_failed",
                    )
                return jsonify(
                    ok=True,
                    quotation_pdf=True,
                    delivery=delivery["outcome"],
                )

    # Bookings Phase 4b-1: the deterministic booking flow, only for a tenant with
    # configuration.bookings.enabled. An open booking brief wins over the quotation flow.
    booking_open = False
    if conversation and customer:
        handled, booking_open = _booking_text_turn(
            settings, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
            phone_number_id=event["phone_number_id"], conversation=conversation,
            customer=customer, customer_key=customer_key, message_id=event["message_id"],
            text=event["text"])
        if handled is not None:
            return handled

    # T1093: the number of a choice from our own numbered list (a tenant without the menu).
    if conversation and customer and not booking_open:
        handled = _catalogue_ask_turn(
            settings, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
            phone_number_id=event["phone_number_id"], conversation=conversation,
            customer=customer, customer_key=customer_key, message_id=event["message_id"],
            text=event["text"])
        if handled is not None:
            return handled

    # Deterministic quotation workflow and delivery enquiries (Stage 3). Each returns a
    # response when it handled the message, or None to let the AI answer it.
    if conversation and customer:
        handled = _quote_order_text_turn(
            settings, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
            phone_number_id=event["phone_number_id"], conversation=conversation,
            customer=customer, customer_key=customer_key, message_id=event["message_id"],
            text=event["text"])
        if handled is not None:
            return handled
    if conversation and not (booking_open and quotation_intent.is_quote_request(event["text"])):
        handled = _quotation_or_delivery_turn(
            settings,
            tenant_id=tenant_id,
            channel=channel,
            channel_id=channel_id,
            phone_number_id=event["phone_number_id"],
            conversation=conversation,
            customer=customer,
            customer_key=customer_key,
            message_id=event["message_id"],
            text=event["text"],
            profile_name=event.get("profile_name"),
        )
        if handled is not None:
            return handled
    # T1048: past 150% of the plan's AI-reply limit the AI is paused: no model call, no cost.
    paused = _plan_limit_pause_turn(
        settings, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
        phone_number_id=event["phone_number_id"], conversation=conversation,
        customer_key=customer_key, message_id=event["message_id"])
    if paused is not None:
        return paused
    _db_gate("pre_model")

    try:
        history = whatsapp_service.conversation_history(
            settings, tenant_id, customer_key
        )
        turns = [
            ConversationTurn(str(item.get("role", "")), str(item.get("text", "")))
            for item in history
            if isinstance(item, dict)
        ]
        provider = context().bot_provider
        if provider is None:
            raise ServiceError("The AI provider is not configured.", 503)
        brief = None
        if conversation:
            try:
                brief = saas_quotations.load_brief(
                    settings, tenant_id, str(conversation["id"])
                )
            except Exception as error:  # noqa: BLE001 - quotations may be unbuilt here
                db_errors.note(error, "brief_read")
                logger.info(
                    "Quotation brief unavailable tenant=%s error=%s",
                    tenant_id,
                    type(error).__name__,
                )
                brief = None
        _db_gate("pre_model")
        ask_holder: dict = {}
        response = BotResponseEngine(
            TenantBotContextLoader(settings.app_database_url), provider
        ).respond(
            tenant_id,
            event["text"],
            turns,
            channel="whatsapp",
            safe_test_mode=False,
            customer_key=customer_key,
            message_id=event["message_id"],
            conversation_id=str(conversation["id"]) if conversation else None,
            customer_name=(customer or {}).get("name"),
            send_enabled=settings.whatsapp_send_enabled,
            brief=brief,
            catalogue_gate=_catalogue_gate(
                settings, tenant_id=tenant_id, channel=channel,
                phone_number_id=event["phone_number_id"], conversation=conversation,
                customer=customer, customer_key=customer_key, message_id=event["message_id"],
                text=event["text"], holder=ask_holder),
        )
        # A tool or context read that hit an unavailable database must not let the
        # model's text out: its answer was produced without the state it needed.
        _db_gate("model_turn")
        # T1093: the AI was about to record a product handover but the customer's words fit the
        # catalogue and only a detail is missing: nothing was recorded, a list goes out instead.
        if getattr(response, "catalogue_ask", False) is True and "plan" in ask_holder:
            delivered = _deliver_catalogue_plan(
                settings, ask_holder["plan"], ask_holder["ctx"], tenant_id=tenant_id,
                channel=channel, channel_id=channel_id, phone_number_id=event["phone_number_id"],
                conversation=conversation, customer=customer, customer_key=customer_key,
                message_id=event["message_id"], text=event["text"])
            if delivered is not None:
                return delivered
        handover_outcome: dict = {}
        reply_marker: dict = {}
        # A turn that needs a human handover is answered with wording the platform owns,
        # chosen from whether the staff notification actually succeeded. Handover trouble
        # must never silence the bot, so it falls back to the honest apology instead.
        try:
            handover_reply = handover_service.handle_turn(
                settings,
                tenant_id=tenant_id,
                channel=channel,
                phone_number_id=event["phone_number_id"],
                customer_key=customer_key,
                customer=customer,
                conversation=conversation,
                message_id=event["message_id"],
                customer_message=event["text"],
                bot_response=response,
                history=history,
                outcome=handover_outcome,
            )
        except Exception as error:  # noqa: BLE001 - never silence the bot
            logger.error(
                "Handover handling failed tenant=%s error=%s", tenant_id, type(error).__name__
            )
            handover_reply = handover_service.safe_reply(response)
        # Only a real payload or an explicit True flag may replace the model's own text;
        # anything else (an unexpected object on a mocked response) falls through.
        if handover_reply:
            reply_text = handover_reply
        elif isinstance(response.quotation, dict):
            # Platform-owned wording built from the persisted row, never the model's.
            reply_marker = {"kind": "quotation_summary"}  # recorded so a reaction can be labelled
            try:
                reply_text = saas_quotations.format_customer_summary(response.quotation)
            except Exception:  # noqa: BLE001
                reply_text = saas_quotations.fallback_customer_summary(
                    response.quotation
                )
            # Optional feedback line (T1035): off unless the owner switched it on.
            reply_text = feedback_service.with_prompt_line(
                reply_text,
                (menu_service.load_document(settings, tenant_id) or {}).get("configuration"))
        elif response.quotation_failed is True:
            reply_text = QUOTATION_FAILED_TEXT
        else:
            reply_text = response.text
        blocked = getattr(response, "output_blocked", None)
        if isinstance(blocked, str) and blocked and not handover_reply:
            # The engine already replaced the unsafe text with the platform fallback.
            logger.warning(
                "AI OUTPUT BLOCKED tenant=%s conversation=%s inbound=%s reason=%s",
                tenant_id,
                (conversation or {}).get("id"),
                event["message_id"],
                blocked,
            )

        if conversation and getattr(response, "output_blocked", None) == "ungrounded_slot":
            # The reply asks only for the service (the customer already gave a day or time): keep
            # that day for the slot offer once the service is named.
            try:
                document = menu_service.load_document(settings, tenant_id) or {}
                if booking_flow_service.enabled(document.get("configuration")):
                    booking_flow_service.seed_day_brief(
                        _booking_context(settings, tenant_id=tenant_id, conversation=conversation,
                                         customer_key=customer_key,
                                         message_id=event["message_id"], document=document),
                        event["text"])
            except Exception as error:  # noqa: BLE001 - the reply still goes out
                logger.info("Booking day not remembered tenant=%s error=%s", tenant_id,
                            type(error).__name__)

        # Record the intent to reply BEFORE sending. The partial unique index on
        # (tenant_id, channel_id, reply_to_provider_message_id) is what makes a second
        # outbound row for the same inbound message impossible, so a redelivery cannot
        # produce a duplicate reply even if the claim table is ever bypassed.
        outbox_row = None
        outbox_supported = True
        if conversation:
            try:
                outbox_row = customer_service.save_message(
                    settings,
                    tenant_id,
                    channel_id,
                    str(conversation["id"]),
                    direction="outbound",
                    sender_type="assistant",
                    message_type="text",
                    body_text=reply_text,
                    payload={"text": reply_text, **reply_marker},
                    reply_to_provider_message_id=event["message_id"],
                )
            except customer_service.DuplicateReplyError:
                existing = customer_service.find_outbound_reply(
                    settings, tenant_id, channel_id, event["message_id"]
                )
                already_sent = (existing or {}).get("provider_message_id")
                if already_sent:
                    # The reply was already sent for this inbound message. Finish the
                    # bookkeeping without sending a second one.
                    whatsapp_service.update_event(
                        settings,
                        tenant_id,
                        event["message_id"],
                        "processed",
                        response_message_id=str(already_sent),
                    )
                    return jsonify(
                        ok=True, message_id=str(already_sent), duplicate_reply=True
                    )
                # Ambiguous: an earlier attempt recorded the reply but we never saw a
                # successful send response. A free-form reply is not repeatable, so it is
                # never resent automatically. The row is left for manual reconciliation
                # (docs/OUTBOUND_DELIVERY.md): this code does not send
                # biz_opaque_callback_data yet, so a receipt cannot identify it.
                logger.error(
                    "Ambiguous outbound reply, not resending tenant=%s message_id=%s",
                    tenant_id,
                    event["message_id"],
                )
                whatsapp_service.update_event(
                    settings, tenant_id, event["message_id"], "failed", "ambiguous_send"
                )
                return jsonify(ok=True, ambiguous=True)
            except customer_service.SchemaOutOfDateError:
                # Migration 0035 has not been applied here. Keep the pre-0035 behaviour
                # (persist the outbound row after the send) instead of losing history.
                outbox_supported = False
                logger.warning(
                    "Outbound correlation columns are absent; using pre-0035 persistence. "
                    "Apply migration 0035 to enable reply correlation."
                )
            except Exception as error:  # noqa: BLE001 - never silence the bot
                logger.error(
                    "Outbound intent persistence failed tenant=%s error=%s",
                    tenant_id,
                    type(error).__name__,
                )
        # The model recorded the customer's own request for a person: stop AI for
        # this conversation now, then send the platform-worded confirmation as the
        # one notice allowed after the pause.
        human_notice = bool(
            handover_reply
            and conversation
            and handover_outcome.get("reason") == "customer_request"
        )
        # T1052: the optional "Menu" button on an automated AI reply (never on a handover reply).
        menu_button = (not handover_reply) and _menu_button_from_response(response)
        if human_notice:
            try:
                conversation_control.request_human(
                    settings,
                    tenant_id=tenant_id,
                    conversation_id=str(conversation["id"]),
                    source="ai_handover_tool",
                )
            except Exception as error:  # noqa: BLE001 - reply still goes out
                logger.error(
                    "Human request flag failed tenant=%s error=%s",
                    tenant_id,
                    type(error).__name__,
                )
        ai_photo = None
        ai_card = None
        if not (handover_reply or isinstance(response.quotation, dict)
                or response.quotation_failed is True or response.quotation_pdf):
            # A product photo (opt-in): only the model's own reply, about one catalogue product
            # that the catalogue tool returned in this turn (see services/ai_photos.py).
            try:
                # The settings already loaded for this turn: no extra read per reply.
                ai_photo = ai_photos.photo_for_reply(
                    getattr(getattr(response, "context", None), "settings", None), reply_text,
                    response.tool_results, output_blocked=getattr(response, "output_blocked", None),
                    grounding=getattr(response, "grounding", None))
            except Exception:  # noqa: BLE001 - text only
                ai_photo = None
            try:
                ai_card = whatsapp_catalogue_service.product_card_for_ai(
                    settings, tenant_id, channel_id,
                    ai_photos.variant_ids_for_reply(
                        reply_text, response.tool_results,
                        output_blocked=getattr(response, "output_blocked", None),
                        grounding=getattr(response, "grounding", None)))
            except Exception:  # noqa: BLE001 - text only
                ai_card = None
        outcome = outbound_dispatch.dispatch_reply(
            settings,
            tenant_id=tenant_id,
            conversation_id=str(conversation["id"]) if conversation else None,
            message_row_id=str(outbox_row["id"]) if outbox_row else None,
            sender_type="assistant",
            notice=human_notice,
            send=lambda: _send_ai_reply(
                settings, channel=channel, phone_number_id=event["phone_number_id"],
                tenant_id=tenant_id, recipient=customer_key, text=reply_text,
                image_url=ai_photo, product_card=ai_card, menu_button=menu_button,
                staff_button=getattr(response, "staff_offer", False) is True and not handover_reply),
        )
        if outcome.kind == "suppressed":
            whatsapp_service.update_event(
                settings, tenant_id, event["message_id"], "failed", "ai_reply_suppressed"
            )
            return jsonify(ok=True, suppressed=True)
        if outcome.kind in ("failed", "unknown"):
            # The disposition is already recorded inside the boundary. Report the
            # observed provider outcome against the event and fail the webhook call
            # exactly as before. Nothing here (or anywhere) resends.
            whatsapp_service.update_event(
                settings,
                tenant_id,
                event["message_id"],
                "failed",
                "ambiguous_send"
                if outcome.kind == "unknown"
                else (outcome.error_type or "ServiceError"),
            )
            return jsonify(ok=False, error=outcome.error_message or "Send failed."), 502
        outbound_id = outcome.wamid
        # Meter one AI reply per answered inbound message (the inbound id is the exactly-once
        # key, so a retried webhook never counts twice). Never blocks or alters the reply.
        usage.record(tenant_id, usage.AI_REPLIES, f"ai:{event['message_id']}",
                     settings.app_database_url)
        if not outbox_row and not outbox_supported and conversation:
            # Pre-0035 schema: preserve the original behaviour of recording the outbound
            # message after a successful send. Correlation is unavailable, history is not.
            try:
                customer_service.save_message(
                    settings,
                    tenant_id,
                    channel_id,
                    str(conversation["id"]),
                    direction="outbound",
                    sender_type="assistant",
                    provider_message_id=outbound_id,
                    message_type="text",
                    body_text=reply_text,
                    payload={"text": reply_text, **reply_marker},
                    delivery_status="sent",
                )
            except Exception as error:  # noqa: BLE001 - non-fatal
                logger.error(
                    "Outbound message persistence failed tenant=%s error=%s",
                    tenant_id,
                    type(error).__name__,
                )
        # The customer asked for a quotation PDF during the AI turn (tool-driven path).
        # It is sent after the text reply, and the delivery ledger prevents a replay.
        if isinstance(response.quotation_pdf, dict):
            try:
                pdf_delivery = _deliver_quotation_pdf(
                    settings,
                    tenant_id=tenant_id,
                    channel=channel,
                    channel_id=channel_id,
                    conversation=conversation,
                    customer_key=customer_key,
                    quotation=response.quotation_pdf,
                    inbound_message_id=event["message_id"],
                    phone_number_id=event["phone_number_id"],
                )
                _schedule_followups(settings, tenant_id, quotation=response.quotation_pdf,
                                    delivery=pdf_delivery, conversation=conversation,
                                    customer=customer, channel_id=channel_id)
            except Exception as error:  # noqa: BLE001 - the text reply already went out
                logger.error(
                    "Quotation document delivery failed tenant=%s error=%s",
                    tenant_id,
                    type(error).__name__,
                )
        if conversation:
            try:
                customer_service.update_conversation_activity(
                    settings, tenant_id, str(conversation["id"])
                )
            except Exception as error:  # noqa: BLE001 - non-fatal
                logger.error(
                    "Conversation activity refresh failed tenant=%s error=%s",
                    tenant_id,
                    type(error).__name__,
                )
        history.extend(
            [
                {"role": "user", "text": event["text"][:1000]},
                {"role": "assistant", "text": reply_text[:1000]},
            ]
        )
        whatsapp_service.save_conversation(
            settings, tenant_id, customer_key, history
        )
        whatsapp_service.update_event(
            settings,
            tenant_id,
            event["message_id"],
            "processed",
            response_message_id=outbound_id,
        )
        if messaging_consent.turn_completed_purchase(response):
            _maybe_ask_consent(
                settings, tenant_id=tenant_id, channel=channel, channel_id=channel_id,
                phone_number_id=event["phone_number_id"], conversation=conversation,
                customer=customer, customer_key=customer_key,
            )
        else:
            restock_service.maybe_offer(
                settings, tenant_id, conversation=conversation, customer=customer,
                channel=channel, channel_id=channel_id,
                phone_number_id=event["phone_number_id"], customer_key=customer_key,
                text=event["text"], dispatch=outbound_dispatch.dispatch_reply,
                send_buttons=whatsapp_service.send_buttons,
            )
        return jsonify(ok=True, message_id=outbound_id)
    except _DbUnavailable:
        raise
    except ServiceError as error:
        if db_errors.is_db_unavailable(error) or db_errors.unavailable_stage():
            raise
        whatsapp_service.update_event(
            settings, str(channel["tenant_id"]), event["message_id"], "failed", type(error).__name__
        )
        return jsonify(ok=False, error=error.message), error.status
    except Exception as error:
        if db_errors.is_db_unavailable(error) or db_errors.unavailable_stage():
            raise
        whatsapp_service.update_event(
            settings, str(channel["tenant_id"]), event["message_id"], "failed", "processing_error"
        )
        logger.error(
            "WhatsApp webhook processing failed type=%s", type(error).__name__
        )
        return jsonify(ok=False, error="WhatsApp message processing failed."), 502


def _apply_delivery_statuses(settings, statuses: list[dict[str, str]]) -> None:
    """Apply delivery receipts to the outbound rows they refer to.

    Delivery is Meta's own signal, so this never creates a row and never fails the
    webhook: an unknown wamid or channel is logged and ignored. Matching is by wamid,
    falling back to the outbox row id only if a sender supplied it as
    ``biz_opaque_callback_data``. No caller supplies it yet, so every receipt today is
    matched by wamid, and an outbound row without one needs manual reconciliation
    (see docs/OUTBOUND_DELIVERY.md).
    """
    for item in statuses:
        channel = whatsapp_service.resolve_channel(settings, item["phone_number_id"])
        if channel is None:
            logger.warning("Delivery status for an unknown channel was ignored.")
            continue
        row_id = None
        callback = item.get("biz_opaque_callback_data") or ""
        if callback:
            try:
                row_id = str(uuid.UUID(callback))
            except (ValueError, AttributeError, TypeError):
                row_id = None
        try:
            changed = customer_service.update_delivery_status(
                settings,
                str(channel["tenant_id"]),
                status=item["status"],
                provider_message_id=item["provider_message_id"],
                row_id=row_id,
                error_code=item.get("error_code") or None,
                error_message=item.get("error_message") or None,
            )
        except Exception as error:  # noqa: BLE001 - never fail a status webhook
            logger.error(
                "Delivery status write failed tenant=%s error=%s",
                str(channel["tenant_id"]),
                type(error).__name__,
            )
            continue
        if not changed and item["status"] == "failed":
            # Not a customer message: it may be a staff alert (handover) that Meta accepted but
            # could not deliver, e.g. the staff phone's 24-hour window had closed. The request
            # then says "alert not delivered" instead of "notified".
            try:
                reason = " ".join(
                    part for part in (
                        "WhatsApp reported the staff alert as not delivered.",
                        str(item.get("error_code") or "").strip(),
                        str(item.get("error_message") or "").strip(),
                    ) if part
                )
                changed = handover_store.mark_alert_undelivered(
                    str(channel["tenant_id"]), item["provider_message_id"], reason,
                    settings.app_database_url,
                )
            except Exception as error:  # noqa: BLE001 - never fail a status webhook
                logger.error("Staff alert status write failed tenant=%s error=%s",
                             str(channel["tenant_id"]), type(error).__name__)
        if not changed:
            logger.info("Delivery status matched no message and was ignored.")


def _page_size_arg(default: int = paging.DEFAULT_PAGE_SIZE) -> int:
    """``?page_size=``: 50 by default, at most 200 (saas/paging.py)."""
    return paging.page_size_arg(request.args.get("page_size"), default)


def _cursor_arg() -> str | None:
    """The keyset cursor of the page being viewed (validated by the list that decodes it;
    a malformed link is answered with a 400; a well-formed hand-made one is accepted and
    only moves the window within the rows this admin may already see)."""
    return (request.args.get("cursor") or "")[:1000] or None


@admin_bp.errorhandler(paging.PageCursorError)
def _bad_page_cursor(_error):
    return render_template("error.html", message="That page link is not valid. "
                           "Go back to the list and use Newer / Older.", code=400), 400


# ----------------------------------------------------------------- customers
@admin_bp.get("/tenants/<tenant_id>/customers")
@admin_required
def customer_list(tenant_id):
    _tenant(tenant_id)
    settings = context().settings
    search = (request.args.get("search") or "").strip() or None
    page, total = customer_service.list_customers_page(
        settings, tenant_id, search=search, token=_cursor_arg(), size=_page_size_arg()
    )
    return render_template(
        "customer_list.html",
        tenant=g.tenant,
        customers=page.rows,
        page=page,
        total=total,
        page_size=page.page_size,
        search=search or "",
        tab="customers",
    )


@admin_bp.get("/tenants/<tenant_id>/customers/<customer_id>")
@admin_required
def customer_detail(tenant_id, customer_id):
    _tenant(tenant_id)
    settings = context().settings
    customer = customer_service.get_customer(settings, tenant_id, customer_id)
    if customer is None:
        abort(404)
    page = max(1, int(request.args.get("page", "1") or "1"))
    page_size = max(1, min(int(request.args.get("page_size", "50") or "50"), 200))
    conversations, total = customer_service.list_conversations(
        settings, tenant_id, customer_id=customer_id, page=page, page_size=page_size
    )
    pages = (total + page_size - 1) // page_size if total else 1
    return render_template(
        "customer_detail.html",
        tenant=g.tenant,
        customer=customer,
        identifiers=identity_service.load_identifiers(settings, tenant_id, customer_id),
        conversations=conversations,
        page=page,
        pages=pages,
        page_size=page_size,
        tab="customers",
    )


@admin_bp.get("/tenants/<tenant_id>/conversations/<conversation_id>")
@admin_required
def conversation_detail(tenant_id, conversation_id):
    _tenant(tenant_id)
    settings = context().settings
    conversation = customer_service.get_conversation(settings, tenant_id, conversation_id)
    if conversation is None:
        abort(404)
    page, total = customer_service.list_messages_page(
        settings, tenant_id, str(conversation["id"]), token=_cursor_arg(), size=_page_size_arg()
    )
    return render_template(
        "conversation_detail.html",
        tenant=g.tenant,
        conversation=conversation,
        messages=page.rows,
        page=page,
        total=total,
        page_size=page.page_size,
        tab="customers",
    )


# --------------------------------------------------------------------- auth
@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return render_template("login.html")

    ctx = context()
    email = (request.form.get("email") or "").strip().lower()[:254]
    ip = request.remote_addr or "unknown"
    if not ctx.limiter.allow(ip, email):
        flash("Too many attempts. Try again later.", "error")
        return render_template("login.html"), 429
    try:
        identity = ctx.authenticator.login(email, request.form.get("password") or "")
        from saas import platform as platform_db  # noqa: PLC0415

        if not platform_db.is_platform_admin(
            identity.user_id, url=ctx.settings.platform_database_url
        ):
            raise AuthError(GENERIC_LOGIN_ERROR)
    except AuthError:
        ctx.limiter.record_failure(ip, email)
        flash(GENERIC_LOGIN_ERROR, "error")
        return render_template("login.html"), 401

    ctx.limiter.reset(ip, email)
    clear_admin_session()
    session.permanent = True
    session["user_id"] = identity.user_id
    session["email"] = identity.email
    session["exp"] = time.time() + ctx.settings.session_minutes * 60
    csrf.rotate()
    return redirect(url_for("admin.overview"))


@auth_bp.post("/logout")
def logout():
    clear_admin_session()
    return redirect(url_for("auth.login"))


# ------------------------------------------------------------------ helpers
def _tenant(tenant_id: str) -> dict:
    tenant = tenant_service.get_tenant(context().settings, g.admin_id, tenant_id)
    g.tenant = tenant
    return tenant


def _act(redirect_endpoint: str, tenant_id: str, success: str, action):
    """Run a service call; flash the outcome; redirect back to the tab."""
    try:
        action()
        flash(success, "ok")
    except ServiceError as error:
        flash(error.message, "error")
    return redirect(url_for(redirect_endpoint, tenant_id=tenant_id))


def _form() -> dict:
    return request.form.to_dict()


def _preferred_tenant_id(
    tenant_id: str | None = None,
    tenant_slug: str | None = None,
    *,
    tenants: list[dict] | None = None,
) -> str | None:
    candidates = []
    if tenant_id:
        candidates.append(("id", tenant_id))
    if tenant_slug:
        candidates.append(("slug", tenant_slug))
    if tenants is None:
        tenants = tenant_service.list_tenants(context().settings, g.admin_id)
    by_id = {str(t["id"]): t for t in tenants}
    by_slug = {str(t["slug"]).lower(): t for t in tenants}
    for _, value in candidates:
        if value and isinstance(value, str):
            exact = by_id.get(value) or by_slug.get(value.lower())
            if exact:
                return str(exact["id"])
    preferred = next((t for t in tenants if str(t.get("slug") or "").lower() == "saas-test"), None)
    if preferred is not None:
        return str(preferred["id"])
    return str(tenants[0]["id"]) if tenants else None


def _playground_histories() -> dict[str, list[dict[str, str]]]:
    histories = session.get("playground_histories")
    return histories if isinstance(histories, dict) else {}


def _playground_carts() -> dict[str, list[dict]]:
    carts = session.get("playground_carts")
    return carts if isinstance(carts, dict) else {}


def _render_playground(
    tenant_id: str | None,
    *,
    form_message: str = "",
    result: dict | None = None,
    panel: str = "chat",
    selected_product_id: str | None = None,
    context_data: dict | None = None,
):
    settings = context().settings
    tenants = tenant_service.list_tenants(settings, g.admin_id)
    selected_id = _preferred_tenant_id(
        tenant_id,
        request.args.get("tenant_slug") or request.form.get("tenant_slug"),
        tenants=tenants,
    )
    if selected_id is None:
        return render_template("bot_playground.html", tenant=None, tenants=[], tab="playground", history=[], result=None, form_message=form_message)
    selected = next((t for t in tenants if str(t["id"]) == str(selected_id)), None)
    if selected is None:
        selected = tenant_service.get_tenant(settings, g.admin_id, selected_id)
    if selected is None:
        return render_template("bot_playground.html", tenant=None, tenants=[], tab="playground", history=[], result=None, form_message=form_message)
    if context_data is None:
        context_data = playground_service.load_tenant_context(settings, selected["id"])
    elif str(context_data["tenant"]["id"]) != str(selected["id"]):
        raise ServiceError("The supplied playground context does not match the selected tenant.")
    history = _playground_histories().get(str(selected["id"]), [])
    cart = playground_service.cart_summary(
        context_data["catalogue"],
        _playground_carts().get(str(selected["id"]), []),
        context_data["settings"].get("currency"),
    )
    return render_template(
        "bot_playground.html",
        tenant=context_data["tenant"],
        tenants=tenants,
        settings=context_data["settings"],
        catalogue=context_data["catalogue"],
        tab="playground",
        history=history,
        result=result,
        form_message=form_message,
        cart=cart,
        panel=panel,
        selected_product_id=selected_product_id,
        selected_tenant_id=str(selected_id),
        checkout=playground_service.checkout_capabilities(context_data["settings"]),
        demo_time=datetime.now().astimezone().strftime("%H:%M"),
    )


def _playground_view_data(
    context_data: dict,
    tenant_id: str,
    *,
    panel: str,
    result: dict | None = None,
    selected_product_id: str | None = None,
) -> dict:
    cart = playground_service.cart_summary(
        context_data["catalogue"],
        _playground_carts().get(str(tenant_id), []),
        context_data["settings"].get("currency"),
    )
    return {
        "tenant": context_data["tenant"],
        "settings": context_data["settings"],
        "catalogue": context_data["catalogue"],
        "history": _playground_histories().get(str(tenant_id), []),
        "cart": cart,
        "checkout": playground_service.checkout_capabilities(context_data["settings"]),
        "panel": panel,
        "result": result,
        "selected_product_id": selected_product_id,
        "demo_time": datetime.now().astimezone().strftime("%H:%M"),
    }


def _perform_playground_action(
    settings,
    tenant: dict,
    context_data: dict,
    form: dict,
) -> dict:
    action = "reset" if form.get("start_new") == "1" else form.get("action") or "message"
    tenant_key = str(tenant["id"])
    catalogue = context_data["catalogue"]
    carts = _playground_carts()
    cart = carts.get(tenant_key, [])
    output = {
        "action": action,
        "panel": "chat",
        "result": None,
        "selected_product_id": None,
        "messages": [],
        "notice": None,
        "reset": False,
    }

    if action == "reset":
        histories = _playground_histories()
        histories.pop(tenant_key, None)
        session["playground_histories"] = histories
        carts.pop(tenant_key, None)
        session["playground_carts"] = carts
        output.update(
            reset=True,
            notice="Started a new demo conversation and cleared its cart.",
        )
        return output
    if action == "browse":
        output["panel"] = "catalogue"
        return output
    if action == "talk":
        return output
    if action == "view_product":
        product_id = form.get("product_id", "")
        playground_service.validate_product(catalogue, product_id)
        output.update(panel="catalogue", selected_product_id=product_id)
        return output
    if action == "add_cart":
        cart = playground_service.add_cart_item(
            catalogue,
            cart,
            form.get("product_id", ""),
            form.get("variant_id", ""),
            form.get("quantity"),
        )
        carts[tenant_key] = cart
        session["playground_carts"] = carts
        output.update(panel="cart", notice="Added to the demo cart.")
        return output
    if action in {"update_cart", "remove_cart"}:
        quantity = 0 if action == "remove_cart" else form.get("quantity")
        cart = playground_service.change_cart_item(
            catalogue,
            cart,
            form.get("product_id", ""),
            form.get("variant_id", ""),
            quantity,
        )
        carts[tenant_key] = cart
        session["playground_carts"] = carts
        output["panel"] = "cart"
        return output
    if action == "clear_cart":
        carts.pop(tenant_key, None)
        session["playground_carts"] = carts
        output.update(panel="cart", notice="Demo cart cleared.")
        return output
    if action == "view_cart":
        output["panel"] = "cart"
        return output
    if action == "checkout":
        output["panel"] = "checkout"
        return output
    if action == "confirm_checkout":
        summary = playground_service.cart_summary(
            catalogue, cart, context_data["settings"].get("currency")
        )
        confirmation = playground_service.demo_confirmation(
            context_data["settings"],
            summary,
            form.get("customer_name"),
            form.get("delivery_details"),
        )
        carts.pop(tenant_key, None)
        session["playground_carts"] = carts
        output.update(
            panel="confirmation",
            result={"mode": "safe-test", "confirmation": confirmation},
        )
        return output
    if action != "message":
        raise ServiceError("Unknown playground action.")

    customer_message = form.get("customer_message", "")
    histories = _playground_histories()
    history = histories.get(tenant_key, [])
    now = datetime.now().astimezone().strftime("%H:%M")
    # T1052: the simulator behaves like the WhatsApp channel. A tenant with no history here is a
    # brand-new customer (Reset conversation clears it), so with "first_contact" on a greeting
    # gets the main menu alone, and any other first message is answered and then followed by the
    # menu. T1075: the playground has no clock, so it only covers the first-contact case (a
    # greeting after Reset conversation); the returning-after-a-gap menu is WhatsApp-only.
    # "menu_button" adds the Menu button (or the hint line on a long reply). Defaults: off.
    document = {"configuration": (context_data.get("settings") or {}).get("configuration")}
    first_contact = (not history) and menu_service.first_contact_enabled(document)
    if first_contact and menu_service.is_greeting(customer_message):
        menu_reply = menu_service.first_contact_menu(document, greeting_only=True)
        text = playground_service.v.text(customer_message, "Customer message", max_length=2_000) or ""
        response = {"mode": "safe-test", "tenant": context_data["tenant"],
                    "response": menu_reply.text, "customer_message": text}
        messages = (
            {"role": "user", "text": text[:750], "time": now},
            {"role": "assistant", "text": menu_reply.text[:750], "time": now, "menu": True},
        )
    else:
        response = playground_service.respond_to_customer(
            settings,
            context().bot_provider,
            tenant["id"],
            customer_message,
            [item for item in history if not item.get("menu")],
            context_data.get("bot_context"),
        )
        reply_text = response["response"]
        reply = {"role": "assistant", "text": reply_text[:750], "time": now}
        if menu_service.menu_button_enabled(document):
            if len(reply_text) <= menu_service.MENU_BUTTON_BODY_LIMIT:
                reply["button"] = menu_service.MENU_BUTTON_TITLE
            else:
                reply["text"] = (reply_text[:750] + "\n\n" + menu_service.MENU_HINT_LINE)
        messages = (
            {"role": "user", "text": response["customer_message"][:750], "time": now},
            reply,
        )
        if first_contact:
            menu_reply = menu_service.first_contact_menu(document, greeting_only=False)
            messages = (*messages, {"role": "assistant", "text": menu_reply.text[:750],
                                    "time": now, "menu": True})
    history.extend(messages)
    # Keep the last four conversation turns as before; the menu bubbles are display-only and
    # never reach the model.
    turns = [index for index, item in enumerate(history) if not item.get("menu")]
    histories[tenant_key] = history[turns[-4]:] if len(turns) >= 4 else history
    session["playground_histories"] = histories
    output.update(result=response, messages=list(messages))
    return output


def _playground_json_payload(context_data: dict, tenant_id: str, outcome: dict) -> dict:
    view_data = _playground_view_data(
        context_data,
        tenant_id,
        panel=outcome["panel"],
        result=outcome["result"],
        selected_product_id=outcome["selected_product_id"],
    )
    cart = {key: value for key, value in view_data["cart"].items() if key != "normalized"}
    return {
        "ok": True,
        "action": outcome["action"],
        "messages": outcome["messages"],
        "reset": outcome["reset"],
        "notice": outcome["notice"],
        "panel": outcome["panel"],
        "cart": cart,
        "catalogue": view_data["catalogue"],
        "checkout": view_data["checkout"],
        "confirmation": (
            outcome["result"].get("confirmation") if outcome["result"] else None
        ),
        "chat_html": render_template("_bot_playground_messages.html", **view_data),
        "panel_html": render_template("_bot_playground_panel.html", **view_data),
    }


# ----------------------------------------------------------------- overview
@admin_bp.get("/")
@admin_required
def overview():
    data = tenant_service.overview(context().settings, g.admin_id)
    return render_template("overview.html", data=data)


# ------------------------------------------------------------------ operational alerts (S6-11)
@admin_bp.get("/alerts")
@admin_required
def operational_alerts():
    state = request.args.get("state") or "unresolved"
    if state not in operational_alerts_service.STATES:
        abort(400)
    page = operational_alerts_service.list_alerts_page(
        context().settings, g.admin_id, state, _cursor_arg(), _page_size_arg())
    return render_template("operational_alerts.html", alerts=page.rows, page=page, state=state,
                           states=operational_alerts_service.STATES)


def _alert_action(action, success: str):
    try:
        action()
        flash(success, "ok")
    except ServiceError as error:
        flash(error.message, "error")
    return redirect(url_for("admin.operational_alerts"))


@admin_bp.post("/alerts/<alert_id>/acknowledge")
@admin_required
def operational_alert_acknowledge(alert_id):
    return _alert_action(lambda: operational_alerts_service.acknowledge(context().settings, g.admin_id, alert_id),
                         "Alert acknowledged.")


@admin_bp.post("/alerts/<alert_id>/resolve")
@admin_required
def operational_alert_resolve(alert_id):
    return _alert_action(lambda: operational_alerts_service.resolve(context().settings, g.admin_id, alert_id),
                         "Alert resolved.")


# ------------------------------------------------------------------ tenants
@admin_bp.get("/tenants")
@admin_required
def tenants():
    status = request.args.get("status")
    if status not in (None, "", "draft", "active", "suspended", "inactive"):
        abort(400)
    page = tenant_service.list_tenants_page(
        context().settings, g.admin_id, status or None, _cursor_arg(), _page_size_arg())
    # T1049: Starter tenants' Meta message count (information only; nothing is blocked or sent).
    # It costs a few read-only statements per tenant on the page, so it is computed only when the
    # admin asks for it (``?meta=show``) or filters to the Starter tenants at or over 2,000
    # (``?meta=over``); the default list stays at a fixed number of statements.
    meta_mode = request.args.get("meta") if request.args.get("meta") in ("show", "over") else ""
    meta: dict = {}
    rows = page.rows
    if meta_mode == "over":
        # The filter covers ALL matching tenants (every page, bounded), not just the page on screen.
        scanned, token, hops = [], None, 0
        current = page
        while True:
            scanned.extend(current.rows)
            token, hops = current.older, hops + 1
            if not token or hops >= 100:
                break
            current = tenant_service.list_tenants_page(
                context().settings, g.admin_id, status or None, token, paging.MAX_PAGE_SIZE)
        meta = usage.starter_meta_counts([str(t["id"]) for t in scanned],
                                         context().settings.app_database_url)
        rows = [t for t in scanned if (meta.get(str(t["id"])) or {}).get("over")]
        page = paging.Page(rows=rows, older=None, newer=None, page_size=len(rows) or 1)
    elif meta_mode:
        meta = usage.starter_meta_counts([str(t["id"]) for t in page.rows],
                                         context().settings.app_database_url)
    return render_template("tenants.html", tenants=rows, page=page, status=status, meta=meta,
                           meta_mode=meta_mode)


@admin_bp.route("/tenants/new", methods=["GET", "POST"])
@admin_required
def tenant_new():
    settings = context().settings
    plans = tenant_service.list_plans(settings, g.admin_id)
    if request.method == "POST":
        try:
            tenant_id = tenant_service.create_tenant(settings, g.admin_id, _form())
        except ServiceError as error:
            flash(error.message, "error")
            return render_template("tenant_new.html", plans=plans, form=_form()), error.status
        flash("Tenant created as a draft.", "ok")
        return redirect(url_for("admin.tenant_overview", tenant_id=tenant_id))
    return render_template("tenant_new.html", plans=plans, form={})


@admin_bp.get("/tenants/<tenant_id>")
@admin_required
def tenant_overview(tenant_id):
    tenant = _tenant(tenant_id)
    readiness = tenant_service.readiness(context().settings, g.admin_id, tenant["id"])
    try:
        reply_times = response_times_service.last_seven_days(context().settings, tenant["id"])
    except Exception:  # noqa: BLE001 - one row must never break the tenant page
        logging.getLogger("platform_admin.routes").warning("reply-time row failed")
        reply_times = None
    try:
        starter = starter_service.overview(context().settings, tenant["id"])
    except Exception:  # noqa: BLE001 - cosmetic: never break the tenant page
        logging.getLogger("platform_admin.routes").warning("starter templates row failed")
        starter = None
    return render_template("tenant_overview.html", tenant=tenant, readiness=readiness,
                           tab="overview", reply_times=reply_times, starter=starter,
                           starter_states=starter_service.STATE_LABELS,
                           chat_audit_available=coexistence_service.enabled())


@admin_bp.get("/tenants/<tenant_id>/templates/<uuid:template_id>")
@admin_required
def tenant_template_detail(tenant_id, template_id):
    """Platform admin: read-only view of one of this business's message templates."""
    tenant = _tenant(tenant_id)
    template = message_templates_service.get_template(context().settings, tenant["id"],
                                                      str(template_id))
    return render_template(
        "tenant_template_detail.html", tenant=tenant, tab="overview", template=template,
        labels=message_templates_service.STATUS_LABELS,
        preview=message_templates_service.render_preview(template))


@admin_bp.post("/tenants/<tenant_id>/starter-templates")
@admin_required
def tenant_starter_templates(tenant_id):
    """Platform admin: create and submit this business's standard templates (idempotent)."""
    tenant = _tenant(tenant_id)
    try:
        outcome = starter_service.setup(context().settings, tenant["id"], str(g.admin_id),
                                        source="admin")
    except ServiceError as error:
        flash(error.message, "error")
    else:
        message, category = starter_service.summary_message(outcome)
        flash(message, category)
    return redirect(url_for("admin.tenant_overview", tenant_id=tenant["id"]))


@admin_bp.post("/tenants/<tenant_id>/status")
@admin_required
def tenant_status(tenant_id):
    tenant = _tenant(tenant_id)
    return _act(
        "admin.tenant_overview", tenant["id"], "Tenant status updated.",
        lambda: tenant_service.change_status(
            context().settings, g.admin_id, tenant["id"], request.form.get("status", ""),
            request.form.get("waive_owner") == "1",
        ),
    )


@admin_bp.route("/tenants/<tenant_id>/bookings", methods=["GET", "POST"])
@admin_required
def tenant_bookings(tenant_id):
    """The Bookings enable switch: business model and ``bookings.enabled`` (nothing is deleted)."""
    tenant = _tenant(tenant_id)
    settings = context().settings
    if request.method == "POST":
        try:
            live = bookings_admin_service.save_switch(settings, g.admin_id, tenant["id"],
                                                      request.form)
            flash("Bookings settings saved." if live else
                  "Bookings settings saved as a Bot Studio draft: they apply when that version "
                  "is activated.", "ok")
        except ServiceError as error:
            flash(error.message, "error")
        return redirect(url_for("admin.tenant_bookings", tenant_id=tenant["id"]))
    return render_template("tenant_bookings.html", tenant=tenant, tab="bookings",
                           switch=bookings_admin_service.get_switch(settings, tenant["id"]))


@admin_bp.route("/tenants/<tenant_id>/profile", methods=["GET", "POST"])
@admin_required
def tenant_profile(tenant_id):
    tenant = _tenant(tenant_id)
    settings = context().settings
    if request.method == "POST":
        def _save():
            tenant_service.update_profile(settings, g.admin_id, tenant["id"], _form())
            # The tenant portal caches name + timezone per process (T1026); show the change now.
            from .tenant_dashboard import invalidate_shell_profile
            invalidate_shell_profile(tenant["id"])

        return _act("admin.tenant_profile", tenant["id"], "Profile saved.", _save)
    profile = tenant_service.get_profile(settings, tenant["id"])
    return render_template("tenant_profile.html", tenant=tenant, profile=profile, tab="profile")


#: UX redesign 2026-12: the former "Rules / AI" page is part of Bot Studio. Each configuration
#: section keeps its own save endpoint (below); after a save the admin returns to the Bot Studio
#: area that shows that section.
RULES_SECTION_AREA = {
    "identity": "instructions", "persona": "instructions",
    "rules": "behaviour", "hours": "behaviour", "logic": "behaviour", "lead_alerts": "behaviour",
    "knowledge": "knowledge", "faq": "knowledge", "document": "knowledge",
    "menu": "channel", "api": "channel", "quotations": "channel",
}


def _studio_area_url(tenant_id: str, area: str, anchor: str = "") -> str:
    return url_for("admin.tenant_studio", tenant_id=tenant_id, s=area) + (f"#{anchor}" if anchor else "")


def _render_rules(
    tenant: dict, *, errors: dict | None = None, submitted: dict | None = None, area: str | None = None
) -> str:
    """Render Bot Studio with the configuration sections (formerly the "Rules / AI" tab)."""
    from .studio import render_studio  # noqa: PLC0415  (studio imports this module)

    return render_studio(tenant, area=area, rules=rules_context(tenant, errors=errors, submitted=submitted))


def rules_context(
    tenant: dict, *, errors: dict | None = None, submitted: dict | None = None
) -> dict:
    """Render the rules tab from the tenant's *stored* configuration.

    ``submitted`` overlays what a rejected save posted, so a failed change keeps the
    operator's edits on screen next to the error instead of silently discarding them.
    """
    settings = context().settings
    stored = bot_config_service.editor_configuration(settings, tenant["id"])
    fields = bot_config_service.field_values(stored)
    if submitted:
        fields = {**fields, **{key: value for key, value in submitted.items() if key in fields}}
        if submitted.get("present_menu_options"):
            submitted_options = []
            for index in range(menu_service.MAX_MENU_OPTIONS):
                option = {
                    "id": submitted.get(f"option_id_{index}", ""),
                    "label": submitted.get(f"option_label_{index}", ""),
                    "action": submitted.get(f"option_action_{index}", ""),
                    "enabled": submitted.get(f"option_enabled_{index}") == "1",
                    "position": submitted.get(f"option_position_{index}", ""),
                }
                if any(option[key] for key in ("id", "label", "action")):
                    submitted_options.append(option)
            fields["menu_options"] = submitted_options
    products = catalogue_service.list_catalogue(settings, tenant["id"])
    categories = sorted({p["category"] for p in products if p.get("category")})
    return dict(
        documents=tenant_service.mask_documents(stored),
        labels=tenant_service.RULE_DOCUMENTS,
        fields=fields,
        categories=categories,
        constants=tenant_service,
        menu_actions=menu_service.MENU_ACTIONS,
        version=bot_config_service.version_of(stored),
        studio=stored.get("studio"),
        errors=errors or {},
        preview=tenant_service.bot_config_preview(stored),
    )


def _section_payload() -> dict:
    """The submitted section form: repeated controls become lists, uploads join documents."""
    payload = _form()
    for key in bot_config_service.MULTI_VALUE_FIELDS:
        if key in request.form or f"{bot_config_service.PRESENCE_PREFIX}{key}" in request.form:
            payload[key] = request.form.getlist(key)
    if "documents" in payload:
        uploaded = [f.filename for f in request.files.getlist("document_uploads") if f.filename]
        payload["documents"] = sorted(set(payload["documents"]) | set(uploaded))
    return payload


@admin_bp.route("/tenants/<tenant_id>/rules", methods=["GET", "POST"])
@admin_required
def tenant_rules(tenant_id):
    tenant = _tenant(tenant_id)
    settings = context().settings
    if request.method == "POST":
        try:
            if request.form.get("form_kind") == "whatsapp_onboarding":
                draft_no = tenant_service.update_rules_from_form(
                    settings, g.admin_id, tenant["id"], _section_payload())
            else:
                draft_no = tenant_service.update_rules(settings, g.admin_id, tenant["id"], _form())
        except ServiceError as error:
            flash(error.message, "error")
        else:
            if draft_no is None:
                flash("Bot configuration saved.", "ok")
            else:  # D-05: a Bot Studio tenant
                flash(f"Saved as draft v{draft_no}. It is not live: evaluate, approve and activate it "
                      "under Quality & go-live.", "ok")
        return redirect(_studio_area_url(tenant["id"], "advanced"))
    # UX redesign 2026-12: the configuration lives in Bot Studio; this URL stays as a redirect.
    return redirect(_studio_area_url(tenant["id"], "instructions"))


@admin_bp.get("/tenants/<tenant_id>/rules/config")
@admin_required
def tenant_rules_config(tenant_id):
    """The saved configuration for one tenant: the section forms load their state from this."""
    tenant = _tenant(tenant_id)
    return jsonify(
        ok=True, **bot_config_service.configuration_snapshot(context().settings, tenant["id"])
    )


@admin_bp.route("/tenants/<tenant_id>/rules/<section>", methods=["POST", "PATCH"])
@admin_required
def tenant_rules_section(tenant_id, section):
    """Save one section -- or, with ``focus``, one field -- without touching anything else."""
    tenant = _tenant(tenant_id)
    settings = context().settings
    payload = (
        dict(request.get_json(silent=True) or {}) if request.is_json else _section_payload()
    )
    try:
        stored = bot_config_service.apply_section(
            settings,
            g.admin_id,
            tenant["id"],
            section,
            payload,
            expected_version=payload.get(bot_config_service.VERSION_FIELD) or None,
        )
    except ServiceError as error:
        if request.is_json:
            return jsonify(ok=False, error=error.message), error.status
        if error.status == 404:
            abort(404)
        return _render_rules(tenant, errors={section: error.message}, submitted=payload,
                             area=_rules_area(section)), error.status
    studio = stored.get("studio")
    if request.is_json:
        return jsonify(
            ok=True,
            version=bot_config_service.version_of(stored),
            fields=bot_config_service.field_values(stored),
            draft_version=(studio or {}).get("draft_version"),
        )
    label = bot_config_service.SECTION_LABELS.get(section, "Configuration")
    if studio:
        flash(f"{label} saved as draft v{studio['draft_version']}. It is not live: evaluate, approve "
              "and activate it under Quality & go-live.", "ok")
    else:
        flash(f"{label} saved.", "ok")
    return redirect(_studio_area_url(tenant["id"], _rules_area(section), f"config-{section}"))


def _rules_area(section: str) -> str:
    """The Bot Studio area a configuration section is shown in; ``?area=`` (set by the form's
    action URL when a section's fields are split across areas) takes precedence."""
    wanted = request.args.get("area")
    if wanted in set(RULES_SECTION_AREA.values()) | {"advanced"}:
        return wanted
    return RULES_SECTION_AREA.get(section, "instructions")


# ---------------------------------------------------------------- handovers
@admin_bp.get("/tenants/<tenant_id>/handovers")
@admin_required
def tenant_handovers(tenant_id):
    """Human-handover requests for one tenant: what staff still have to answer."""
    tenant = _tenant(tenant_id)
    settings = context().settings
    status = (request.args.get("status") or "").strip()
    return render_template(
        "tenant_handovers.html",
        tenant=tenant,
        tab="handovers",
        requests=handover_service.tenant_requests(settings, tenant["id"], status=status or None),
        status=status,
        statuses=handover_service.STAFF_STATUSES,
        summary=handover_service.status_summary(settings, tenant["id"]),
    )


@admin_bp.post("/tenants/<tenant_id>/handovers/<handover_id>/status")
@admin_required
def tenant_handover_status(tenant_id, handover_id):
    tenant = _tenant(tenant_id)
    settings = context().settings
    status = request.form.get("status") or ""
    return _act("admin.tenant_handovers", tenant["id"], "Handover updated.",
                lambda: handover_service.change_status(
                    settings, g.admin_id, tenant["id"], handover_id, status))


@admin_bp.post("/tenants/<tenant_id>/handovers/<handover_id>/notify")
@admin_required
def tenant_handover_notify(tenant_id, handover_id):
    """Retry a staff notification that failed, using the tenant's active channel."""
    tenant = _tenant(tenant_id)
    settings = context().settings
    return _act("admin.tenant_handovers", tenant["id"], "Staff notified.",
                lambda: handover_service.renotify(
                    settings, g.admin_id, tenant, handover_id))


# ---------------------------------------------------------------- catalogue
@admin_bp.get("/tenants/<tenant_id>/catalogue")
@admin_required
def tenant_catalogue(tenant_id):
    tenant = _tenant(tenant_id)
    # Filters and search run in SQL over the whole catalogue; the page shows one keyset page.
    query = (request.args.get("q") or "").strip()[:100]
    status = request.args.get("status") if request.args.get("status") in ("shown", "hidden") else ""
    category = (request.args.get("category") or "").strip()[:100]
    data = catalogue_service.workspace(
        context().settings, tenant["id"], token=_cursor_arg(), size=_page_size_arg(),
        search=query, status=status, category=category,
        open_product=request.args.get("open") or "")
    return render_template(
        "tenant_catalogue.html", tenant=tenant, tab="catalogue", query=query,
        status=status, category=category, **data,
    )


def _back_to_catalogue(tenant_id: str, product_id: str | None = None):
    target = url_for("admin.tenant_catalogue", tenant_id=tenant_id,
                     **({"open": product_id} if product_id else {}))
    return redirect(target + (f"#product-{product_id}" if product_id else ""))


def _catalogue_step(tenant_id: str, success, action, product_id: str | None = None):
    """Run one workspace action, flash the outcome, and return to the same product."""
    try:
        result = action()
        flash(success(result) if callable(success) else success, "ok")
    except ServiceError as error:
        flash(error.message, "error")
    return _back_to_catalogue(tenant_id, product_id)


@admin_bp.post("/tenants/<tenant_id>/catalogue/workspace/products")
@admin_required
def catalogue_add_product(tenant_id):
    tenant = _tenant(tenant_id)
    try:
        product_id = catalogue_service.create_product_with_options(
            context().settings, g.admin_id, tenant["id"], _form())
    except ServiceError as error:
        flash(error.message, "error")
        return _back_to_catalogue(tenant["id"])
    flash("Product added.", "ok")
    return _back_to_catalogue(tenant["id"], product_id)


@admin_bp.post("/tenants/<tenant_id>/catalogue/products/<product_id>/save")
@admin_required
def catalogue_save_product(tenant_id, product_id):
    tenant = _tenant(tenant_id)
    return _catalogue_step(
        tenant["id"], "Changes saved.",
        lambda: catalogue_service.save_product(
            context().settings, g.admin_id, tenant["id"], product_id, _form()),
        product_id)


@admin_bp.post("/tenants/<tenant_id>/catalogue/products/<product_id>/advanced")
@admin_required
def catalogue_save_advanced(tenant_id, product_id):
    tenant = _tenant(tenant_id)
    return _catalogue_step(
        tenant["id"], "Advanced settings saved.",
        lambda: catalogue_service.save_advanced(
            context().settings, g.admin_id, tenant["id"], product_id, _form()),
        product_id)


def _deleted_message(names: list[str]) -> str:
    if len(names) == 1:
        return f"Deleted \u201c{names[0]}\u201d. You can restore it under Recently deleted."
    return f"Deleted {len(names)} products. You can restore them under Recently deleted."


def _confirm_delete_page(tenant, items, *, action_url, product_ids=None, kind="product",
                         guard=None):
    return render_template(
        "catalogue_confirm_delete.html", tenant=tenant, tab="catalogue", items=items,
        action_url=action_url, product_ids=product_ids or [], kind=kind, guard=guard or {},
    )


def _delete_products_or_confirm(tenant, product_ids, *, action_url, kind):
    """Delete after confirmation; otherwise (or when the count must be typed) ask first."""
    settings = context().settings
    if request.form.get("confirm") == "yes":
        try:
            names = catalogue_service.delete_products(
                settings, g.admin_id, tenant["id"], product_ids,
                confirm_count=request.form.get("confirm_count"))
        except catalogue_service.CountRequired as error:
            flash(error.message, "error")  # fall through to the confirmation page
        except ServiceError as error:
            flash(error.message, "error")
            return _back_to_catalogue(tenant["id"])
        else:
            flash(_deleted_message(names), "ok")
            return _back_to_catalogue(tenant["id"])
    try:
        items = catalogue_service.delete_preview(settings, tenant["id"], product_ids)
        guard = catalogue_service.delete_guard(settings, tenant["id"],
                                               [item["id"] for item in items])
    except ServiceError as error:
        flash(error.message, "error")
        return _back_to_catalogue(tenant["id"])
    return _confirm_delete_page(tenant, items, action_url=action_url,
                                product_ids=[item["id"] for item in items], kind=kind,
                                guard=guard)


@admin_bp.post("/tenants/<tenant_id>/catalogue/products/<product_id>/delete")
@admin_required
def catalogue_delete_product(tenant_id, product_id):
    tenant = _tenant(tenant_id)
    return _delete_products_or_confirm(
        tenant, [product_id], kind="product",
        action_url=url_for("admin.catalogue_delete_product", tenant_id=tenant["id"],
                           product_id=product_id))


@admin_bp.post("/tenants/<tenant_id>/catalogue/variants/<variant_id>/delete")
@admin_required
def catalogue_delete_variant(tenant_id, variant_id):
    tenant = _tenant(tenant_id)
    product_id = request.form.get("product_id") or None
    if product_id is not None:
        try:
            product_id = str(uuid.UUID(product_id))
        except ValueError:
            product_id = None
    if request.form.get("confirm") != "yes":
        name = (request.form.get("option_name") or "this option")[:200]
        return _confirm_delete_page(
            tenant, [{"name": name}], kind="option",
            action_url=url_for("admin.catalogue_delete_variant", tenant_id=tenant["id"],
                               variant_id=variant_id),
            product_ids=[product_id] if product_id else [])
    return _catalogue_step(
        tenant["id"],
        lambda name: f"Deleted option \u201c{name}\u201d. You can restore it under Recently deleted.",
        lambda: catalogue_service.delete_variant(context().settings, g.admin_id, tenant["id"],
                                                 variant_id),
        product_id)


@admin_bp.post("/tenants/<tenant_id>/catalogue/bulk")
@admin_required
def catalogue_bulk(tenant_id):
    tenant = _tenant(tenant_id)
    settings = context().settings
    action = request.form.get("action")
    product_ids = request.form.getlist("product_id")
    if action in ("show", "hide"):
        shown = action == "show"
        return _catalogue_step(
            tenant["id"],
            lambda n: f"{n} product{'s' if n != 1 else ''} "
                      f"{'shown to customers' if shown else 'hidden from customers'}.",
            lambda: catalogue_service.set_products_shown(settings, g.admin_id, tenant["id"],
                                                         product_ids, shown))
    if action == "delete":
        return _delete_products_or_confirm(
            tenant, product_ids, kind="bulk",
            action_url=url_for("admin.catalogue_bulk", tenant_id=tenant["id"]))
    flash("Choose Show, Hide or Delete.", "error")
    return _back_to_catalogue(tenant["id"])


@admin_bp.post("/tenants/<tenant_id>/catalogue/restore/<audit_id>")
@admin_required
def catalogue_restore(tenant_id, audit_id):
    tenant = _tenant(tenant_id)
    return _catalogue_step(
        tenant["id"], lambda label: f"Restored \u201c{label}\u201d.",
        lambda: catalogue_service.restore_deleted(context().settings, g.admin_id, tenant["id"],
                                                  audit_id))


@admin_bp.post("/tenants/<tenant_id>/catalogue/restore-group/<batch>")
@admin_required
def catalogue_restore_batch(tenant_id, batch):
    tenant = _tenant(tenant_id)
    return _catalogue_step(
        tenant["id"],
        lambda labels: (f"Restored {len(labels)} products." if len(labels) != 1
                        else f"Restored “{labels[0]}”."),
        lambda: catalogue_service.restore_batch(context().settings, g.admin_id, tenant["id"],
                                                batch))


@admin_bp.post("/tenants/<tenant_id>/catalogue/products")
@admin_required
def product_create(tenant_id):
    tenant = _tenant(tenant_id)
    return _act("admin.tenant_catalogue", tenant["id"], "Product created.",
                lambda: catalogue_service.create_product(context().settings, g.admin_id, tenant["id"], _form()))


@admin_bp.post("/tenants/<tenant_id>/catalogue/products/<product_id>")
@admin_required
def product_update(tenant_id, product_id):
    tenant = _tenant(tenant_id)
    return _act("admin.tenant_catalogue", tenant["id"], "Product saved.",
                lambda: catalogue_service.update_product(context().settings, g.admin_id, tenant["id"], product_id, _form()))


@admin_bp.post("/tenants/<tenant_id>/catalogue/products/<product_id>/active")
@admin_required
def product_active(tenant_id, product_id):
    tenant = _tenant(tenant_id)
    return _act("admin.tenant_catalogue", tenant["id"], "Product updated.",
                lambda: catalogue_service.set_product_active(
                    context().settings, g.admin_id, tenant["id"], product_id,
                    request.form.get("active") == "1"))


@admin_bp.post("/tenants/<tenant_id>/catalogue/products/<product_id>/variants")
@admin_required
def variant_create(tenant_id, product_id):
    tenant = _tenant(tenant_id)
    return _act("admin.tenant_catalogue", tenant["id"], "Variant created.",
                lambda: catalogue_service.create_variant(context().settings, g.admin_id, tenant["id"], product_id, _form()))


@admin_bp.post("/tenants/<tenant_id>/catalogue/variants/<variant_id>")
@admin_required
def variant_update(tenant_id, variant_id):
    tenant = _tenant(tenant_id)
    return _act("admin.tenant_catalogue", tenant["id"], "Variant saved.",
                lambda: catalogue_service.update_variant(context().settings, g.admin_id, tenant["id"], variant_id, _form()))


@admin_bp.post("/tenants/<tenant_id>/catalogue/variants/<variant_id>/active")
@admin_required
def variant_active(tenant_id, variant_id):
    tenant = _tenant(tenant_id)
    return _act("admin.tenant_catalogue", tenant["id"], "Variant updated.",
                lambda: catalogue_service.set_variant_active(
                    context().settings, g.admin_id, tenant["id"], variant_id,
                    request.form.get("active") == "1"))


@admin_bp.post("/tenants/<tenant_id>/catalogue/variants/<variant_id>/availability")
@admin_required
def variant_availability(tenant_id, variant_id):
    tenant = _tenant(tenant_id)
    return _act(
        "admin.tenant_catalogue",
        tenant["id"],
        "Variant availability updated.",
        lambda: catalogue_service.set_variant_availability(
            context().settings, g.admin_id, tenant["id"], variant_id, _form()
        ),
    )


@admin_bp.get("/tenants/<tenant_id>/catalogue/template.xlsx")
@admin_required
def catalogue_template(tenant_id):
    _tenant(tenant_id)
    return send_file(
        io.BytesIO(catalogue_import_service.template_bytes()),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name="catalogue-import-template.xlsx",
    )


@admin_bp.post("/tenants/<tenant_id>/catalogue/import/preview")
@admin_required
def catalogue_import_preview(tenant_id):
    tenant = _tenant(tenant_id)
    upload = request.files.get("workbook")
    if upload is None or not upload.filename:
        flash("Choose an .xlsx workbook to preview.", "error")
        return redirect(url_for("admin.tenant_catalogue", tenant_id=tenant["id"]))
    try:
        preview = catalogue_import_service.preview_import(
            context().settings,
            g.admin_id,
            tenant["id"],
            upload.filename,
            upload.stream.read(catalogue_import_service.MAX_FILE_BYTES + 1),
        )
    except ServiceError as error:
        flash(error.message, "error")
        return redirect(url_for("admin.tenant_catalogue", tenant_id=tenant["id"]))
    return render_template(
        "catalogue_import_preview.html",
        tenant=tenant,
        preview=preview,
        tab="catalogue",
    )


@admin_bp.post("/tenants/<tenant_id>/catalogue/import/<batch_id>/apply")
@admin_required
def catalogue_import_apply(tenant_id, batch_id):
    tenant = _tenant(tenant_id)
    return _act(
        "admin.tenant_catalogue",
        tenant["id"],
        "Catalogue import applied.",
        lambda: catalogue_import_service.apply_import(
            context().settings, g.admin_id, tenant["id"], batch_id
        ),
    )


# --------------------------------------------------------------- quotations
@admin_bp.get("/tenants/<tenant_id>/quotations")
@admin_required
def tenant_quotations(tenant_id):
    tenant = _tenant(tenant_id)
    page = quotation_service.list_quotations_page(
        context().settings, tenant["id"], _cursor_arg(), _page_size_arg())
    return render_template(
        "tenant_quotations.html",
        tenant=tenant,
        quotations=page.rows,
        page=page,
        tab="quotations",
    )


@admin_bp.route("/tenants/<tenant_id>/quotations/new", methods=["GET", "POST"])
@admin_required
def quotation_create(tenant_id):
    tenant = _tenant(tenant_id)
    if request.method == "POST":
        selections = list(
            zip(
                request.form.getlist("variant_id"),
                request.form.getlist("quantity"),
                strict=False,
            )
        )
        try:
            quotation_id = quotation_service.create_quotation(
                context().settings,
                g.admin_id,
                tenant["id"],
                request.form.get("customer_name"),
                request.form.get("customer_contact"),
                request.form.get("valid_days"),
                selections,
                request.form.get("terms"),
            )
        except ServiceError as error:
            flash(error.message, "error")
        else:
            flash("Quotation issued.", "ok")
            return redirect(
                url_for(
                    "admin.quotation_detail",
                    tenant_id=tenant["id"],
                    quotation_id=quotation_id,
                )
            )
    form_context = quotation_service.quotation_form_context(
        context().settings, tenant["id"]
    )
    return render_template(
        "quotation_form.html",
        tenant=tenant,
        form_context=form_context,
        tab="quotations",
    )


@admin_bp.get("/tenants/<tenant_id>/quotations/<quotation_id>")
@admin_required
def quotation_detail(tenant_id, quotation_id):
    tenant = _tenant(tenant_id)
    quotation = quotation_service.get_quotation(
        context().settings, tenant["id"], quotation_id
    )
    return render_template(
        "quotation_detail.html",
        tenant=tenant,
        quotation=quotation,
        tab="quotations",
    )


@admin_bp.get("/tenants/<tenant_id>/quotations/<quotation_id>.pdf")
@admin_required
def quotation_download(tenant_id, quotation_id):
    tenant = _tenant(tenant_id)
    # The stored, immutable document (0044); rendered and stored on first access for
    # quotations issued before it existed.
    quotation, pdf = quotation_service.document_for(
        context().settings, tenant["id"], quotation_id
    )
    response = send_file(
        io.BytesIO(pdf),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"{quotation['quotation_number']}.pdf",
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


# ----------------------------------------------------------------- whatsapp
def _render_whatsapp(tenant: dict, status: int = 200, live_channel: str | None = None,
                     reports: dict | None = None):
    """Render the tab. Page views never read Meta; only the explicit per-channel
    "Check with Meta" action (``live_channel``) does, so the page does not depend on Meta's
    latency. Click-time activation always re-checks live."""
    settings = context().settings
    channels = channel_service.list_channels(settings, tenant["id"])
    readiness = {}
    for channel in channels:
        if channel["status"] == "active":
            continue
        if reports and str(channel["id"]) in reports:
            readiness[str(channel["id"])] = reports[str(channel["id"])]
            continue
        try:
            report = activation_service.evaluate(
                settings, g.admin_id, tenant["id"], str(channel["id"]),
                live=str(channel["id"]) == live_channel)
        except ServiceError as error:
            report = {"error": error.message}
        readiness[str(channel["id"])] = report
    key_states = {}
    for channel in channels:
        if channel["status"] != "active":
            key_states[str(channel["id"])] = access_key_service.key_status(
                settings, tenant["id"], str(channel["id"]))
    return render_template(
        "tenant_whatsapp.html", tenant=tenant, channels=channels, tab="whatsapp",
        key_states=key_states,
        history_imports=(coexistence_service.import_status(settings, tenant["id"])
                         if coexistence_service.enabled() else []),
        import_labels=coexistence_service.IMPORT_LABELS,
        sync_labels=coexistence_service.SYNC_LABELS,
        open_app_days=coexistence_service.OPEN_APP_EVERY_DAYS,
        readiness=readiness, activation_policy=settings.channel_activation,
    ), status


@admin_bp.get("/tenants/<tenant_id>/whatsapp")
@admin_required
def tenant_whatsapp(tenant_id):
    return _render_whatsapp(_tenant(tenant_id))


@admin_bp.post("/tenants/<tenant_id>/whatsapp/connect")
@admin_required
def channel_connect(tenant_id):
    tenant = _tenant(tenant_id)
    return _act("admin.tenant_whatsapp", tenant["id"], "Channel recorded as pending.",
                lambda: channel_service.connect_channel(context().settings, g.admin_id, tenant, _form()))


@admin_bp.post("/tenants/<tenant_id>/whatsapp/<channel_id>")
@admin_required
def channel_update(tenant_id, channel_id):
    tenant = _tenant(tenant_id)
    return _act("admin.tenant_whatsapp", tenant["id"], "Channel saved.",
                lambda: channel_service.update_channel(
                    context().settings, g.admin_id, tenant["id"], channel_id, _form()))


@admin_bp.post("/tenants/<tenant_id>/whatsapp/<channel_id>/check")
@admin_required
def channel_check(tenant_id, channel_id):
    """Refresh one channel's readiness with a live (read-only) Meta check."""
    tenant = _tenant(tenant_id)
    try:
        channel_id = str(uuid.UUID(channel_id))
    except ValueError:
        abort(404)
    if not any(str(c["id"]) == channel_id for c in channel_service.list_channels(context().settings, tenant["id"])):
        abort(404)  # not a channel of the URL's tenant
    return _render_whatsapp(tenant, live_channel=channel_id)


@admin_bp.post("/tenants/<tenant_id>/whatsapp/<channel_id>/access-key")
@admin_required
def channel_access_key(tenant_id, channel_id):
    """Save the WhatsApp access key of a hand-recorded channel (verified read-only at Meta first).

    The key is read from the form here and handed to the service; it is never flashed, logged or
    rendered back, and the page after an error is rendered without any submitted value.
    """
    tenant = _tenant(tenant_id)
    try:
        channel_id = str(uuid.UUID(channel_id))
    except ValueError:
        abort(404)
    if not any(str(c["id"]) == channel_id for c in channel_service.list_channels(context().settings, tenant["id"])):
        abort(404)  # not a channel of the URL's tenant
    try:
        access_key_service.save_access_key(
            context().settings, g.admin_id, tenant["id"], channel_id,
            request.form.get("access_key", ""), request.form.get("confirm_last4", ""))
    except ServiceError as error:
        flash(error.message, "error")
        return _render_whatsapp(tenant, error.status)
    flash("Access key saved. It is stored encrypted and is never shown again.", "ok")
    return redirect(url_for("admin.tenant_whatsapp", tenant_id=tenant["id"]))


@admin_bp.post("/tenants/<tenant_id>/whatsapp/<channel_id>/activate")
@admin_required
def channel_activate(tenant_id, channel_id):
    tenant = _tenant(tenant_id)
    try:
        activation_service.activate(
            context().settings, g.admin_id, tenant["id"], channel_id,
            request.form.get("confirm_last4", ""))
    except ServiceError as error:
        flash(error.message, "error")
        report = getattr(error, "report", None)
        reports = {str(report["channel"]["id"]): report} if report else None
        return _render_whatsapp(tenant, error.status, reports=reports)
    flash("Channel activated. It now receives customer messages.", "ok")
    return redirect(url_for("admin.tenant_whatsapp", tenant_id=tenant["id"]))


@admin_bp.post("/tenants/<tenant_id>/whatsapp/<channel_id>/status")
@admin_required
def channel_status(tenant_id, channel_id):
    tenant = _tenant(tenant_id)
    return _act("admin.tenant_whatsapp", tenant["id"], "Channel status updated.",
                lambda: channel_service.set_channel_status(
                    context().settings, g.admin_id, tenant["id"], channel_id,
                    request.form.get("status", "")))


# ------------------------------------------------------------ members etc.
# Onboarding and member management. Every route is platform-admin only; Supabase Auth
# calls run server-side through context().auth_admin and the database enforces the rest
# (membership belongs to the URL's tenant, final active owner, audit in the same transaction).
@admin_bp.route("/tenants/onboard", methods=["GET", "POST"])
@admin_required
def tenant_onboard():
    ctx = context()
    plans = tenant_service.list_plans(ctx.settings, g.admin_id)
    form = _form() if request.method == "POST" else {"owner_mode": "invite"}
    if request.method == "POST":
        try:
            result = members_service.onboard(ctx.settings, ctx.auth_admin, g.admin_id, form)
        except ServiceError as error:
            flash(error.message, "error")
            return render_template(
                "tenant_onboard.html", plans=plans, form=form,
                auth_admin_configured=ctx.settings.auth_admin_configured,
            ), error.status
        if result.invited:
            flash(f"Tenant created as a draft. Invitation sent to {result.owner_email}; "
                  "they become the active owner and set their password from the email.", "ok")
        else:
            flash(f"Tenant created as a draft with {result.owner_email} as its active owner.", "ok")
        return redirect(url_for("admin.tenant_members", tenant_id=result.tenant_id))
    return render_template(
        "tenant_onboard.html", plans=plans, form=form,
        auth_admin_configured=ctx.settings.auth_admin_configured,
    )


@admin_bp.get("/members")
@admin_required
def members():
    settings = context().settings
    filters = {key: request.args.get(key, "") for key in ("q", "tenant_id", "role", "status", "view")}
    view = filters["view"] if filters["view"] in members_service.MEMBER_VIEWS else "all"
    filters["view"] = view
    rows: list = []
    accounts: list = []
    try:
        if view == "unattached":
            accounts = members_service.list_unattached_accounts(settings, g.admin_id, filters["q"])
        else:
            rows = members_service.list_members(settings, g.admin_id, filters)
            if view == "unverified":
                rows = [row for row in rows if not row.get("email")]
    except ServiceError as error:
        flash(error.message, "error")
    tenants = tenant_service.list_tenants(settings, g.admin_id)
    return render_template(
        "members.html", members=rows, accounts=accounts, tenants=tenants, filters=filters,
        roles=members_service.MEMBER_ROLES, statuses=members_service.MEMBER_STATUSES,
    )


@admin_bp.post("/members/link")
@admin_required
def members_link_account():
    """Give an account without a membership access to a tenant (verified by email)."""
    ctx = context()
    form = _form()
    tenant = _tenant(form.get("tenant_id") or "")
    try:
        flash(members_service.add_existing_member(
            ctx.settings, ctx.auth_admin, g.admin_id, tenant["id"], form), "ok")
    except ServiceError as error:
        flash(error.message, "error")
    return redirect(url_for("admin.members", view="unattached"))


def _members_return(tenant_id: str):
    """Back to the page the action came from: the global list or the tenant's tab."""
    if request.form.get("return_to") == "members":
        return redirect(url_for("admin.members"))
    return redirect(url_for("admin.tenant_members", tenant_id=tenant_id))


def _member_act(tenant_id: str, action):
    try:
        flash(action(), "ok")
    except ServiceError as error:
        flash(error.message, "error")
    return _members_return(tenant_id)


@admin_bp.route("/tenants/<tenant_id>/members", methods=["GET", "POST"])
@admin_required
def tenant_members(tenant_id):
    tenant = _tenant(tenant_id)
    ctx = context()
    if request.method == "POST":
        return _member_act(tenant["id"], lambda: members_service.add_existing_member(
            ctx.settings, ctx.auth_admin, g.admin_id, tenant["id"], _form()))
    rows = members_service.list_members(ctx.settings, g.admin_id, {"tenant_id": tenant["id"]})
    return render_template(
        "tenant_members.html", tenant=tenant, members=rows, tab="members",
        roles=members_service.MEMBER_ROLES,
        auth_admin_configured=ctx.settings.auth_admin_configured,
    )


@admin_bp.post("/tenants/<tenant_id>/members/invite")
@admin_required
def tenant_member_invite(tenant_id):
    tenant = _tenant(tenant_id)
    ctx = context()
    return _member_act(tenant["id"], lambda: members_service.invite_member(
        ctx.settings, ctx.auth_admin, g.admin_id, tenant["id"], _form()))


@admin_bp.post("/tenants/<tenant_id>/members/<membership_id>/role")
@admin_required
def tenant_member_role(tenant_id, membership_id):
    tenant = _tenant(tenant_id)
    return _member_act(tenant["id"], lambda: members_service.change_role(
        context().settings, g.admin_id, tenant["id"], membership_id, request.form.get("role")))


@admin_bp.post("/tenants/<tenant_id>/members/<membership_id>/status")
@admin_required
def tenant_member_status(tenant_id, membership_id):
    tenant = _tenant(tenant_id)
    return _member_act(tenant["id"], lambda: members_service.set_status(
        context().settings, g.admin_id, tenant["id"], membership_id, request.form.get("status")))


@admin_bp.post("/tenants/<tenant_id>/members/<membership_id>/remove")
@admin_required
def tenant_member_remove(tenant_id, membership_id):
    tenant = _tenant(tenant_id)
    if request.form.get("confirm") != "revoke":
        flash("Tick the confirmation box to revoke access.", "error")
        return _members_return(tenant["id"])
    return _member_act(tenant["id"], lambda: members_service.remove(
        context().settings, g.admin_id, tenant["id"], membership_id))


@admin_bp.post("/tenants/<tenant_id>/members/<membership_id>/resend-invite")
@admin_required
def tenant_member_resend(tenant_id, membership_id):
    tenant = _tenant(tenant_id)
    ctx = context()
    return _member_act(tenant["id"], lambda: members_service.resend_invitation(
        ctx.settings, ctx.auth_admin, g.admin_id, tenant["id"], membership_id))


@admin_bp.post("/tenants/<tenant_id>/members/<membership_id>/password-reset")
@admin_required
def tenant_member_password_reset(tenant_id, membership_id):
    tenant = _tenant(tenant_id)
    ctx = context()
    return _member_act(tenant["id"], lambda: members_service.send_password_reset(
        ctx.settings, ctx.auth_admin, g.admin_id, tenant["id"], membership_id))


@admin_bp.route("/tenants/<tenant_id>/subscription", methods=["GET", "POST"])
@admin_required
def tenant_subscription(tenant_id):
    tenant = _tenant(tenant_id)
    settings = context().settings
    if request.method == "POST":
        return _act("admin.tenant_subscription", tenant["id"], "Subscription saved.",
                    lambda: tenant_config.set_subscription(settings, g.admin_id, tenant["id"], _form()))
    data = tenant_config.get_subscription(settings, tenant["id"])
    return render_template("tenant_subscription.html", tenant=tenant, data=data,
                           statuses=tenant_config.SUBSCRIPTION_STATUSES, tab="subscription")


@admin_bp.post("/tenants/<tenant_id>/extra-ai-replies")
@admin_required
def tenant_extra_ai_replies(tenant_id):
    tenant = _tenant(tenant_id)  # a tenant id this admin cannot see is a 404, never data
    settings = context().settings
    return _act("admin.tenant_subscription", tenant["id"], "Extra AI replies added for this month.",
                lambda: tenant_config.add_extra_ai_replies(settings, g.admin_id, tenant["id"], _form()))


def _audit_view(tenant: dict, rows: list[dict]) -> str:
    """Add readable labels and local times to audit ``rows`` (in place); returns the zone name.
    Shared by the page and the Business CSV export so both read the same."""
    settings = context().settings
    # Audit F-011: readable action names, who acted, and times in the business's timezone.
    people: dict[str, str] = {}
    try:
        for member in members_service.list_members(settings, g.admin_id, {"tenant_id": tenant["id"]}):
            label = member.get("email") or member.get("full_name")
            if label:
                people[str(member["user_id"])] = f"{label} ({member.get('role') or 'member'})"
    except Exception:  # noqa: BLE001 - names are a convenience; the log must still render
        logger.warning("audit log: member names unavailable")
    people[str(g.admin_id)] = f"You ({session.get('email') or 'platform admin'})"
    zone_name = _audit_zone_name(tenant)
    zone = ZoneInfo(zone_name)
    for row in rows:
        row["action_label"] = audit_action_label(row.get("action"))
        row["actor_label"] = audit_actor_label(row, people)
        created = row.get("created_at")
        row["when"] = (created.astimezone(zone).strftime("%d %b %Y, %H:%M %Z")
                       if isinstance(created, datetime) else "")
    return zone_name


def _audit_zone_name(tenant: dict) -> str:
    try:
        name = (tenant_service.get_profile(context().settings, tenant["id"]).get("settings")
                or {}).get("timezone") or "UTC"
        ZoneInfo(name)
        return name
    except Exception:  # noqa: BLE001 - unknown zone: show UTC, labelled
        return "UTC"


@admin_bp.get("/tenants/<tenant_id>/audit")
@admin_required
def tenant_audit(tenant_id):
    tenant = _tenant(tenant_id)
    settings = context().settings
    rows = tenant_service.tenant_audit(settings, tenant["id"])
    zone_name = _audit_view(tenant, rows)
    business = audit_export_service.is_business(settings, tenant["id"])
    today = datetime.now(timezone.utc).astimezone(ZoneInfo(zone_name)).date()
    return render_template("tenant_audit.html", tenant=tenant, rows=rows, tab="audit",
                           zone_name=zone_name, export_available=business,
                           export_default_from=today - timedelta(days=audit_export_service.DEFAULT_DAYS),
                           export_default_to=today)


@admin_bp.post("/tenants/<tenant_id>/audit/export")
@admin_required
def tenant_audit_export(tenant_id):
    """Business plan only, platform admins only (no tenant-side route exists). POST + CSRF like
    every other admin action; the export itself is audit-logged."""
    tenant = _tenant(tenant_id)  # another tenant's id (or an unknown one) is a 404
    settings = context().settings
    if not audit_export_service.is_business(settings, tenant["id"]):
        flash("Activity log export is available on Business.", "error")
        return redirect(url_for("admin.tenant_audit", tenant_id=tenant["id"]))
    try:
        zone_name = _audit_zone_name(tenant)
        zone = ZoneInfo(zone_name)
        first, last = audit_export_service.parse_range(
            request.form.get("from"), request.form.get("to"), zone)
        rows = audit_export_service.fetch_rows(settings, tenant["id"], first, last, zone)
        _audit_view(tenant, rows)
        body = audit_export_service.build_csv(rows, zone, zone_name)
        audit_export_service.record_export(settings, g.admin_id, tenant["id"], first, last,
                                           len(rows))
    except ServiceError as error:
        flash(error.message, "error")
        return redirect(url_for("admin.tenant_audit", tenant_id=tenant["id"]))
    response = Response(body, mimetype="text/csv")
    response.headers["Content-Disposition"] = (
        f'attachment; filename="{audit_export_service.filename(tenant.get("slug", ""), first, last)}"')
    response.headers["Cache-Control"] = "no-store"
    return response


def audit_action_label(code) -> str:
    """``bot.version_activated`` -> ``Bot: version activated``."""
    code = str(code or "").strip()
    if not code:
        return "Activity"
    area, _, rest = code.partition(".")
    area = area.replace("_", " ").capitalize()
    rest = rest.replace("_", " ").replace(".", " ")
    return f"{area}: {rest}" if rest else area


def audit_actor_label(row: dict, people: dict[str, str]) -> str:
    user_id = str(row.get("actor_user_id") or "")
    if user_id and user_id in people:
        return people[user_id]
    kind = str(row.get("actor_type") or "")
    base = {"platform": "Platform admin", "tenant": "Business user", "system": "Samma (automatic)",
            "bot": "Assistant", "webhook": "WhatsApp"}.get(kind, kind.replace("_", " ").capitalize() or "Unknown")
    return f"{base} ({user_id[:8]}…)" if user_id else base


@admin_bp.route("/playground", methods=["GET", "POST"])
@admin_required
def bot_playground():
    request_started = time.perf_counter()
    settings = context().settings
    if request.method == "POST":
        tenant_id = request.form.get("tenant_id")
        if not tenant_id:
            abort(400)
        tenant = tenant_service.get_tenant(settings, g.admin_id, tenant_id)
        if tenant is None:
            abort(404)
        customer_message = request.form.get("customer_message", "")
        context_data = None
        try:
            context_data = playground_service.load_tenant_context(settings, tenant["id"])
            outcome = _perform_playground_action(
                settings, tenant, context_data, request.form.to_dict()
            )
            if outcome["notice"]:
                flash(outcome["notice"], "ok")
            if outcome["reset"]:
                return redirect(url_for("admin.bot_playground", tenant_id=tenant["id"]))
            rendered = _render_playground(
                tenant["id"],
                result=outcome["result"],
                panel=outcome["panel"],
                selected_product_id=outcome["selected_product_id"],
                context_data=context_data,
            )
            if outcome["action"] == "message":
                logger.info(
                    "Playground request timing total_ms=%.1f outcome=success",
                    (time.perf_counter() - request_started) * 1_000,
                )
            return rendered
        except ServiceError as error:
            flash(error.message, "error")
            rendered = _render_playground(
                tenant["id"],
                form_message=customer_message,
                panel=request.form.get("panel", "chat"),
                context_data=context_data,
            )
            if (request.form.get("action") or "message") == "message":
                logger.info(
                    "Playground request timing total_ms=%.1f outcome=error status=%d",
                    (time.perf_counter() - request_started) * 1_000,
                    error.status,
                )
            return rendered, error.status
    return _render_playground(request.args.get("tenant_id"), form_message="")


@admin_bp.post("/playground/api")
@admin_required
def bot_playground_api():
    request_started = time.perf_counter()
    settings = context().settings
    tenant_id = request.form.get("tenant_id")
    if not tenant_id:
        return jsonify(ok=False, error="Tenant is required."), 400
    try:
        tenant = tenant_service.get_tenant(settings, g.admin_id, tenant_id)
        if tenant is None:
            return jsonify(ok=False, error="Tenant not found."), 404
        context_data = playground_service.load_tenant_context(settings, tenant["id"])
        outcome = _perform_playground_action(
            settings, tenant, context_data, request.form.to_dict()
        )
        payload = _playground_json_payload(context_data, tenant["id"], outcome)
        if outcome["action"] == "message":
            logger.info(
                "Playground request timing total_ms=%.1f outcome=success transport=json",
                (time.perf_counter() - request_started) * 1_000,
            )
        return jsonify(payload)
    except ServiceError as error:
        logger.info(
            "Playground request timing total_ms=%.1f outcome=error status=%d transport=json",
            (time.perf_counter() - request_started) * 1_000,
            error.status,
        )
        return jsonify(ok=False, error=error.message), error.status


@admin_bp.get("/tenants/<tenant_id>/playground")
@admin_required
def tenant_bot_playground(tenant_id):
    return _render_playground(tenant_id, form_message="")


# ------------------------------------------------------- WhatsApp menu simulator
MENU_SIMULATOR_SESSION = "menu_simulator_states"


def _menu_simulator_states() -> dict:
    states = session.get(MENU_SIMULATOR_SESSION)
    return states if isinstance(states, dict) else {}


def _menu_simulator_key(tenant_id: str) -> str:
    return f"{g.admin_id}:{tenant_id}"


def _menu_simulator_signature(document: dict) -> str:
    """A stable signature so a saved builder change refreshes the simulator."""
    return repr(menu_service.menu_config(document))


def _new_menu_simulator_state(settings, tenant_id: str) -> tuple[bool, dict]:
    enabled, document = menu_simulator_service.status(settings, tenant_id)
    signature = _menu_simulator_signature(document)
    if not enabled:
        return False, {
            "enabled": False,
            "signature": signature,
            "messages": [
                {
                    "role": "assistant",
                    "text": menu_simulator_service.disabled_message(tenant_id),
                    "reply": None,
                }
            ],
        }
    reply = menu_service.main_menu(document)
    return True, {
        "enabled": True,
        "signature": signature,
        "messages": [
            {
                "role": "assistant",
                "text": reply.text,
                "reply": menu_simulator_service.reply_view(reply),
            }
        ],
    }


def _render_menu_simulator(
    tenant_id: str | None,
    *,
    state: dict | None = None,
    error: str | None = None,
):
    settings = context().settings
    tenants = tenant_service.list_tenants(settings, g.admin_id)
    selected_id = _preferred_tenant_id(
        tenant_id,
        request.args.get("tenant_slug") or request.form.get("tenant_slug"),
        tenants=tenants,
    )
    if selected_id is None:
        return render_template(
            "menu_simulator.html",
            tenants=[],
            tenant=None,
            selected_tenant_id=None,
            menu_enabled=False,
            state={"messages": []},
            error=error,
        )
    tenant = next((entry for entry in tenants if str(entry["id"]) == str(selected_id)), None)
    if tenant is None:
        tenant = tenant_service.get_tenant(settings, g.admin_id, selected_id)
    if tenant is None:
        return render_template(
            "menu_simulator.html",
            tenants=tenants,
            tenant=None,
            selected_tenant_id=None,
            menu_enabled=False,
            state={"messages": []},
            error=error,
        )
    enabled, document = menu_simulator_service.status(settings, tenant["id"])
    signature = _menu_simulator_signature(document)
    if state is not None and (
        bool(state.get("enabled")) != enabled or state.get("signature") != signature
    ):
        state = None
    if state is None:
        states = _menu_simulator_states()
        key = _menu_simulator_key(str(tenant["id"]))
        state = states.get(key)
        if (
            not state
            or bool(state.get("enabled")) != enabled
            or state.get("signature") != signature
        ):
            _, state = _new_menu_simulator_state(settings, tenant["id"])
            states[key] = state
            session[MENU_SIMULATOR_SESSION] = states
    return render_template(
        "menu_simulator.html",
        tenants=tenants,
        tenant=tenant,
        selected_tenant_id=str(selected_id),
        menu_enabled=enabled,
        state=state,
        error=error,
    )


@admin_bp.route("/playground/menu", methods=["GET", "POST"])
@admin_required
def menu_simulator():
    if request.method == "GET":
        return _render_menu_simulator(request.args.get("tenant_id"))

    tenant_id = request.form.get("tenant_id", "")
    try:
        tenant = _tenant(tenant_id)
        settings = context().settings
        enabled, document = menu_simulator_service.status(settings, tenant["id"])
        if not enabled:
            _, state = _new_menu_simulator_state(settings, tenant["id"])
            return _render_menu_simulator(tenant["id"], state=state)

        states = _menu_simulator_states()
        key = _menu_simulator_key(str(tenant["id"]))
        state = states.get(key)
        if not state or not state.get("enabled"):
            _, state = _new_menu_simulator_state(settings, tenant["id"])

        action = request.form.get("action") or "text"
        if action == "reset":
            _, state = _new_menu_simulator_state(settings, tenant["id"])
        elif action == "text":
            text = (request.form.get("customer_message") or "").strip()[:2000]
            if not text:
                raise ServiceError("Type a customer message first.")
            state["messages"].append({"role": "customer", "text": text, "reply": None})
            menu_context = menu_simulator_service.make_context(
                settings,
                tenant["id"],
                g.admin_id,
                document,
                message_id=f"sim-{uuid.uuid4().hex}",
                include_identity=True,
            )
            reply = menu_service.handle_text(menu_context, text)
            if reply is None:
                state["messages"].append(
                    {
                        "role": "assistant",
                        "text": (
                            "That isn't a menu command. Reply MENU or choose one of "
                            "the options shown above."
                        ),
                        "reply": None,
                    }
                )
            else:
                state["messages"].append(
                    {
                        "role": "assistant",
                        "text": reply.text,
                        "reply": menu_simulator_service.reply_view(reply),
                    }
                )
        else:
            action_id = (request.form.get("action_id") or "").strip()
            if not action_id:
                raise ServiceError("Choose a menu option first.", 400)
            action_title = (
                request.form.get("action_title") or "Menu option"
            ).strip()[:100]
            state["messages"].append(
                {"role": "customer", "text": action_title, "reply": None}
            )
            menu_context = menu_simulator_service.make_context(
                settings,
                tenant["id"],
                g.admin_id,
                document,
                message_id=f"sim-{uuid.uuid4().hex}",
                include_identity=True,
            )
            reply = menu_service.handle_action(menu_context, action_id)
            if reply is None:
                state["messages"].append(
                    {
                        "role": "assistant",
                        "text": (
                            "That menu option is no longer available. Reply MENU to "
                            "start again."
                        ),
                        "reply": None,
                    }
                )
            else:
                state["messages"].append(
                    {
                        "role": "assistant",
                        "text": reply.text,
                        "reply": menu_simulator_service.reply_view(reply),
                    }
                )

        state["messages"] = state["messages"][-20:]
        states[key] = state
        session[MENU_SIMULATOR_SESSION] = states
        return _render_menu_simulator(tenant["id"], state=state)
    except ServiceError as error:
        return _render_menu_simulator(tenant_id, error=error.message), error.status


def register_routes(app: Flask) -> None:
    app.jinja_env.filters["audit_label"] = audit_action_label
    app.jinja_env.filters["count_label"] = paging.count_label
    app.register_blueprint(auth_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(whatsapp_bp)
    from .health import health_bp  # noqa: PLC0415  (S6-11 worker heartbeat endpoint)

    app.register_blueprint(health_bp)


# Bot Studio (bot quality platform): routes live in their own module on admin_bp.
from . import studio  # noqa: E402,F401

# Prospect chat audit (T1039): routes live in their own module on admin_bp.
from . import prospect_audit  # noqa: E402,F401
