"""T1099 (B): turn a quotation into ONE order with taps.

After a quotation PDF the customer gets Place order / Change list / Talk to staff. Place order belongs
to exactly that quotation and that customer: the tap carries the quotation id, and the quotation is
read again scoped to the tenant AND the sender (another customer's, or another tenant's, id is simply
not found). Before anything is created the quotation is checked again against the live catalogue
(not expired, not already ordered, every option still active, in stock, same price); if something
changed the customer is told what and offered a new quotation, and nothing is created.

Then "Pick up" or "Delivery" (for delivery the place is asked for in one message and stored as the
order's ``delivery_location``; no delivery fee is ever stated). The order is created with the existing
order functions (``saas.tenant_admin``: ``create_order``, ``add_order_item``, ``confirm_order``), keyed
``quotation:<quotation id>`` so repeated taps and duplicate webhooks return the same order, with the
quotation's own prices and the status before payment (``pending_payment``). It does NOT reserve stock
and does NOT ask for payment.

Staff get ONE alert through ``handover.deliver`` / ``staff_alerts`` (text in the 24-hour window, the
approved template outside it) plus a "New order <number>" request on the Handovers page and an inbox
flag. A failed alert leaves the order and is visible on the request, like any other alert. Samma is
NOT silenced: nothing here pauses the conversation.

The tenant switch is ``configuration.quotations.place_order`` (stored JSON true, default OFF).
Everything state-like lives in existing tables (``orders``, ``quotation_briefs.brief``,
``handover_requests``); no migration.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from saas import handover as handover_store
from saas import quotations as saas_quotations
from saas.tenant_admin import tenant_admin

from . import conversation_control
from . import handover as handover_service
from . import menu, menu_quote, part_alert
from . import whatsapp as whatsapp_service

logger = logging.getLogger("platform_admin.quote_order")

#: Menu steps this module owns (registered in ``menu.STEPS``).
STEPS = frozenset({"qop", "qof", "qcl", "dop", "dof", "fso", "fsa", "fsm"})
PENDING_KEY = "order_pending"
PENDING_TTL_SECONDS = 1800
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_UUID_RE = re.compile(rf"^{_UUID}$")
_FULFIL_ARG_RE = re.compile(rf"^([pd])-({_UUID})$")

#: "place order" in words. A bare "yes" / "ok" is NOT here and never places an order.
_PLACE_ORDER_RE = re.compile(
    r"^(please\s+)?(place|make|confirm)\s+(my\s+|the\s+|this\s+)?order(\s+please)?$"
    r"|^nataka\s+ku\s*-?\s*(order|weka\s+order)$|^naomba\s+ku\s*-?\s*order$"
)
_CANCEL_WORDS = frozenset({"cancel", "no", "stop", "hapana", "acha"})
_NOT_A_PLACE = frozenset({"yes", "ok", "okay", "ndiyo", "sawa", "hi", "hello", "menu", "thanks",
                          "thank you", "asante", "quotation", "quote"})
#: A question or a change of mind while the place is awaited ("how much is delivery?", "bei gani") is not
#: a place: it goes on as today and the place question stays open.
_NOT_PLACE_RE = re.compile(
    r"^(how|what|whats|when|where|who|why|which|can|could|do|does|did|is|are|will|would|may|should"
    r"|i\s+(want|need|would|don|dont|do|have|changed)|change|remove|add|cancel|wait"
    r"|je|naweza|unaweza|mnaweza|mna|mko|iko|kuna|nataka|naomba|badilisha|ongeza|ondoa|subiri|hapana)\b"
    r"|\b(how\s+much|how\s+long|bei|ngapi|gani|lini|pick\s*up)\b")
MAX_LOCATION = 200


def _now() -> float:
    return time.time()


def normalise(text: Any) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s-]", " ", str(text or "").lower())).strip()


def is_place_order_text(text: Any) -> bool:
    """The typed words "place order" / "nataka kuorder" (never a bare yes / ok)."""
    return bool(_PLACE_ORDER_RE.match(normalise(text)))


def enabled(ctx: "menu.MenuContext") -> bool:
    """Switch ON, quotations ON, sending ON and a conversation to answer in. The general WhatsApp menu
    switch is NOT needed: ``configuration.quotations.place_order`` is the one tenant switch."""
    return bool(
        saas_quotations.place_order_enabled((ctx.document or {}).get("configuration"))
        and menu_quote.can_quote(ctx)
    )


# ---------------------------------------------------------------------------
# Replies
# ---------------------------------------------------------------------------

def _decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0")


def _money(currency: Any, amount: Any) -> str:
    return menu_quote._fmt(str(currency or ""), _decimal(amount))  # noqa: SLF001


def _buttons(text: str, buttons: list[dict[str, str]], header: str = "Your order",
             ) -> "menu.MenuReply":
    return menu._buttons(text, buttons, header=header)  # noqa: SLF001


def _staff_button(now: float | None) -> dict[str, str]:
    return {"id": menu.make_action("staff", now=now), "title": "Talk to staff"}


def offer_reply(quotation: Mapping[str, Any], *, now: float | None = None) -> "menu.MenuReply":
    """The message sent right after the quotation PDF: Place order / Change list / Talk to staff."""
    number = quotation.get("quotation_number") or "your quotation"
    total = _money(quotation.get("currency"), quotation.get("total"))
    qid = str(quotation["id"])
    text = (f"Quotation {number} is above (total {total}). Would you like to order these parts? "
            "Our team will confirm the fit and how to pay.")
    return _buttons(text, [
        {"id": menu.make_action("qop", qid, now=now), "title": "Place order"},
        {"id": menu.make_action("qcl", qid, now=now), "title": "Change list"},
        _staff_button(now),
    ], header="Your quotation")


def _refused(now: float | None) -> "menu.MenuReply":
    """Not found / not this customer's / not this business's: one answer for all, nothing leaked."""
    return _buttons("I couldn't find that quotation for this chat, so I haven't placed an order. "
                    "Reply MENU to start again, or talk to our team.",
                    [_staff_button(now), {"id": menu.make_action("main", now=now),
                                          "title": "Main menu"}])


def _unavailable(ctx: "menu.MenuContext") -> "menu.MenuReply | None":
    main = menu._render_step(ctx, menu.Selection("main", None), now=None)  # noqa: SLF001
    return menu_quote._with_line(main, "That isn't available right now.") if main else None  # noqa: SLF001


def _items_text(items: list[Mapping[str, Any]], limit: int = 700) -> str:
    parts = [f"{int(i.get('quantity') or 1)} x {i.get('name') or i.get('description')}"
             for i in items if i.get("item_type", "product") != "add_on"]
    out: list[str] = []
    used = 0
    for part in parts:
        if used + len(part) + 2 > limit:
            out.append(f"and {len(parts) - len(out)} more")
            break
        out.append(part)
        used += len(part) + 2
    return ", ".join(out)


def received_text(order: Mapping[str, Any], items: list[Mapping[str, Any]]) -> str:
    return (f"Order {order['order_number']} received: {_items_text(items)}, total "
            f"{_money(order.get('currency'), order.get('total'))}. "
            "Our team will confirm the fit and how to pay.")


def _already_reply(order: Mapping[str, Any], items: list[Mapping[str, Any]],
                   now: float | None) -> "menu.MenuReply":
    text = (f"Order {order['order_number']} was already received for this quotation: "
            f"{_items_text(items)}, total {_money(order.get('currency'), order.get('total'))}. "
            "I haven't created another one. Our team will confirm the fit and how to pay.")
    return _buttons(text, [_staff_button(now), {"id": menu.make_action("main", now=now),
                                                "title": "Main menu"}])


# ---------------------------------------------------------------------------
# The quotation, its checks and the order (seams the tests replace)
# ---------------------------------------------------------------------------

def _own_quotation(ctx: "menu.MenuContext", quotation_id: str) -> dict[str, Any] | None:
    """The quotation, only when it is this tenant's AND this sender's (RLS + sender predicate)."""
    if not _UUID_RE.match(str(quotation_id or "")):
        return None
    try:
        return saas_quotations.get_quotation(
            ctx.settings, ctx.tenant_id, quotation_id, customer_wa_id=ctx.wa_id)
    except saas_quotations.QuotationError:
        return None


def order_key(quotation_id: str) -> str:
    return f"quotation:{quotation_id}"


def _existing(ctx: "menu.MenuContext", quotation_id: str
              ) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    with tenant_admin(ctx.tenant_id, ctx.settings.app_database_url) as ta:
        order = ta.get_order_by_idempotency_key(order_key(quotation_id))
        if order is None:
            return None
        return order, ta.list_order_items(str(order["id"]))


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _variant_index(ctx: "menu.MenuContext") -> tuple[dict[str, tuple[Any, Any]],
                                                     dict[str, tuple[Any, Any]]] | None:
    """Active options of the live catalogue by id and by SKU (None when it cannot be read)."""
    products = menu._catalogue(ctx)  # noqa: SLF001 - tenant scoped
    if products is None:
        return None
    by_id: dict[str, tuple[Any, Any]] = {}
    by_sku: dict[str, tuple[Any, Any]] = {}
    for product in menu._active_products(products):  # noqa: SLF001
        for variant in menu._active_variants(product):  # noqa: SLF001
            by_id[str(variant.get("id"))] = (product, variant)
            sku = str(variant.get("sku") or "").strip().casefold()
            if sku:
                by_sku[sku] = (product, variant)
    return by_id, by_sku


def _live(index: tuple[dict, dict], line: Mapping[str, Any]) -> tuple[Any, Any] | None:
    by_id, by_sku = index
    found = by_id.get(str(line.get("source_variant_id") or ""))
    return found or by_sku.get(str(line.get("sku") or "").strip().casefold())


def _line_label(line: Mapping[str, Any], found: tuple[Any, Any] | None) -> str:
    """The short name of a quoted line ("Product – Option"): the quotation's own description also
    carries the product description, which is too long for a chat message or a staff alert."""
    if found is not None:
        product, variant = found
        name, option = str(product.get("name") or "").strip(), str(variant.get("name") or "").strip()
        if name:
            return (f"{name} – {option}" if option and option.casefold() != name.casefold()
                    else name)[:200]
    return str(line.get("description") or line.get("sku") or "An item")[:200]


def check(ctx: "menu.MenuContext", quotation: Mapping[str, Any]) -> tuple[str, list[str]]:
    """``("ok", [])`` or ``(kind, what changed)`` with kind ``invalid`` / ``expired`` /
    ``changed`` / ``unreadable``. Prices are compared with the quotation's own line prices."""
    number = quotation.get("quotation_number") or "this quotation"
    lines = list(quotation.get("lines") or [])
    if str(quotation.get("status") or "") != "issued" or not lines:
        return "invalid", [f"Quotation {number} is no longer valid."]
    expiry = _as_date(quotation.get("expiry_date"))
    if expiry is not None and expiry < part_alert._day(ctx):  # noqa: SLF001 - tenant-local day
        return "expired", [f"Quotation {number} has expired."]
    index = _variant_index(ctx)
    if index is None:
        return "unreadable", ["I can't check the catalogue right now."]
    currency = quotation.get("currency")
    problems: list[str] = []
    for line in lines:
        found = _live(index, line)
        label = _line_label(line, found)
        if found is None:
            problems.append(f"{label} is no longer available")
            continue
        _product, variant = found
        quantity = int(line.get("quantity") or 0)
        problem = part_alert.classify(dict(variant), quantity)
        if problem == part_alert.OUT_OF_STOCK:
            problems.append(f"{label} is out of stock")
        elif problem == part_alert.MORE_THAN_STOCK:
            problems.append(f"only {variant.get('stock_quantity')} of {label} in stock "
                            f"(you asked for {quantity})")
        elif _decimal(variant.get("price")) != _decimal(line.get("unit_price")):
            problems.append(f"the price of {label} changed from "
                            f"{_money(currency, line.get('unit_price'))} to "
                            f"{_money(currency, variant.get('price'))}")
    return ("changed", problems) if problems else ("ok", [])


def _changed_reply(quotation: Mapping[str, Any], kind: str, problems: list[str],
                   now: float | None) -> "menu.MenuReply":
    qid = str(quotation["id"])
    if kind == "unreadable":
        return _buttons("I can't check your quotation against our catalogue right now, so I "
                        "haven't placed an order. Please try again in a moment.",
                        [_staff_button(now), {"id": menu.make_action("main", now=now),
                                              "title": "Main menu"}])
    lead = {"changed": "Since your quotation was prepared:",
            "expired": "", "invalid": ""}[kind]
    body = (lead + "\n" if lead else "") + "\n".join(
        f"- {p}" if lead else p for p in problems[:8])
    text = (f"{body}\n\nI haven't placed an order. Tap Change list to review your parts and get "
            "a new quotation, or talk to our team.")
    return _buttons(text[:1000], [
        {"id": menu.make_action("qcl", qid, now=now), "title": "Change list"},
        _staff_button(now)])


def _create_order(ctx: "menu.MenuContext", quotation: Mapping[str, Any], fulfilment: str,
                  location: str | None) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    """ONE order for the quotation, with the existing order functions and the quotation's prices.

    ``(order, items, created)``. Keyed by the quotation id: a second call (double tap, duplicate
    webhook, a race) returns the first order. Status is ``pending_payment`` (accepted, not paid);
    no stock is reserved and no payment is requested."""
    key = order_key(str(quotation["id"]))
    wa_id = str(ctx.wa_id or "")
    digits = re.sub(r"\D", "", wa_id)
    phone = digits if digits and not whatsapp_service.is_bsuid(wa_id) else None
    name = ((ctx.customer or {}).get("name") or quotation.get("customer_name") or None)
    index = _variant_index(ctx) or ({}, {})
    try:
        with tenant_admin(ctx.tenant_id, ctx.settings.app_database_url) as ta:
            order = ta.get_order_by_idempotency_key(key)
            if order is not None:
                return order, ta.list_order_items(str(order["id"])), False
            order_id = ta.create_order(
                idempotency_key=key, customer_name=name, customer_phone=phone,
                whatsapp_wa_id=wa_id or None, currency=str(quotation.get("currency") or "KES"),
                fulfilment=fulfilment, delivery_location=location)
            for line in quotation["lines"]:
                ta.add_order_item(
                    order_id, name=_line_label(line, _live(index, line)),
                    quantity=int(line["quantity"]), unit_price=_decimal(line["unit_price"]),
                    product_id=line.get("source_product_id"),
                    variant_id=line.get("source_variant_id"), sku=line.get("sku"))
            tax = _decimal(quotation.get("tax_amount"))
            if tax > 0:  # the order total is the quotation total, tax included
                ta.add_order_item(order_id, item_type="add_on", name="Tax", quantity=1,
                                  unit_price=tax)
            ta.confirm_order(order_id)
            return ta.get_order(order_id), ta.list_order_items(order_id), True
    except Exception as error:  # noqa: BLE001 - a lost race on the key returns the winner
        if getattr(error, "sqlstate", None) != "23505":
            raise
    found = _existing(ctx, str(quotation["id"]))
    if found is None:
        raise RuntimeError("order key conflicted but no order was found")
    return found[0], found[1], False


# ---------------------------------------------------------------------------
# Staff
# ---------------------------------------------------------------------------

def _chassis_note(ctx: "menu.MenuContext") -> str | None:
    """The note the customer gave with the list (the Flow's "details"), kept on the request."""
    try:
        row = saas_quotations.load_brief(
            ctx.settings, ctx.tenant_id, str((ctx.conversation or {}).get("id") or ""))
    except Exception:  # noqa: BLE001
        return None
    note = ((row or {}).get("brief") or {}).get("notes")
    return str(note)[:500] if note else None


def alert_text(ctx: "menu.MenuContext", order: Mapping[str, Any], quotation: Mapping[str, Any],
               items: list[Mapping[str, Any]], *, note: str | None, reference: str) -> str:
    business = part_alert._clean((ctx.document or {}).get("business_name"), 80) or "your business"  # noqa: SLF001
    currency = order.get("currency")
    lines = [f"New order {order['order_number']} — {business}", ""]
    name = (ctx.customer or {}).get("name") or quotation.get("customer_name")
    if name:
        lines.append(f"Customer name: {part_alert._clean(name, 80)}")  # noqa: SLF001
    wa_id = str(ctx.wa_id or "")
    lines.append("Customer WhatsApp: phone number not shared (reply in the Samma inbox)"
                 if whatsapp_service.is_bsuid(wa_id) else f"Customer WhatsApp: {wa_id or 'unknown'}")
    lines.append("Items:")
    for item in items:
        if item.get("item_type", "product") == "add_on":
            lines.append(f"- {item['name']}: {_money(currency, item.get('line_total'))}")
        else:
            lines.append(f"- {int(item['quantity'])} x {item['name']}: "
                         f"{_money(currency, item.get('line_total'))}")
    lines.append(f"Total: {_money(currency, order.get('total'))}"
                 + (f" (quotation {quotation.get('quotation_number')})"
                    if quotation.get("quotation_number") else " (no quotation: ordered from Find my part)"))
    if order.get("fulfilment") == "delivery":
        lines.append(f"Delivery to: {part_alert._clean(order.get('delivery_location'), 200)}")  # noqa: SLF001
    else:
        lines.append("Pick up")
    if note:
        lines.append(f"Chassis / note: {part_alert._clean(note, 500)}")  # noqa: SLF001
    lines += ["", "Not paid. No stock reserved. No delivery fee has been stated: please confirm the "
                  "fit and how to pay. The customer is still chatting with Samma.",
              ]
    link = part_alert._link(ctx)  # noqa: SLF001
    if link:
        lines.append(f"Handovers: {link}")
    lines.append(f"Reference: {reference}")
    return "\n".join(lines)[:4096]


def _alert_staff(ctx: "menu.MenuContext", order: Mapping[str, Any], quotation: Mapping[str, Any],
                 items: list[Mapping[str, Any]]) -> bool:
    """ONE request on the Handovers page labelled "New order <number>" and ONE alert. Never raises:
    the order exists whatever happens here (a failed alert shows on the request)."""
    try:
        note = _chassis_note(ctx)
        details: dict[str, Any] = {
            "source": "quote_order", "order_number": order["order_number"],
            "quotation": quotation.get("quotation_number") or "none (Find my part)",
            "total": _money(order.get("currency"), order.get("total")),
            "fulfilment": "Delivery" if order.get("fulfilment") == "delivery" else "Pick up",
            "items": _items_text(items, 300)}
        if order.get("fulfilment") == "delivery":
            details["delivery_location"] = part_alert._clean(order.get("delivery_location"), 200)  # noqa: SLF001
        if note:
            details["chassis_note"] = note
        record, created = handover_store.create_request(
            ctx.tenant_id, wa_id=str(ctx.wa_id),
            requested_product=f"New order {order['order_number']}"[:200],
            dedupe_key=f"order:{quotation['id']}", reason="custom_order", details=details,
            customer_id=str(ctx.customer["id"]) if ctx.customer and ctx.customer.get("id") else None,
            conversation_id=str(ctx.conversation["id"]),
            customer_name=(ctx.customer or {}).get("name"),
            database_url=ctx.settings.app_database_url)
        if not created:
            return True  # this order was already announced (replay)
        notified = handover_service.deliver(
            ctx.settings, tenant_id=ctx.tenant_id, channel=ctx.channel or {},
            phone_number_id=str(ctx.phone_number_id or ""), record=record,
            settings_document=ctx.document or {},
            business_name=str((ctx.document or {}).get("business_name") or ""),
            text_override=alert_text(ctx, order, quotation, items, note=note,
                                     reference=str(record["id"])[:8]))
    except Exception:  # noqa: BLE001
        logger.exception("New-order request failed tenant=%s", ctx.tenant_id)
        return False
    try:  # the orange inbox flag; the conversation stays in AI mode
        conversation_control.set_needs_attention(
            ctx.settings, actor_user_id=None, tenant_id=ctx.tenant_id,
            conversation_id=str(ctx.conversation["id"]), active=True, source="order")
    except Exception:  # noqa: BLE001
        logger.warning("New-order inbox flag not set tenant=%s", ctx.tenant_id)
    return notified


# ---------------------------------------------------------------------------
# State: "which place?" (kept on the conversation's quotation request, no new table)
# ---------------------------------------------------------------------------

def _brief(ctx: "menu.MenuContext") -> dict[str, Any] | None:
    try:
        return saas_quotations.load_brief(
            ctx.settings, ctx.tenant_id, str((ctx.conversation or {}).get("id") or ""))
    except Exception:  # noqa: BLE001
        return None


def pending(ctx: "menu.MenuContext") -> dict[str, Any] | None:
    """The delivery-place question the customer has not answered yet (30 minutes), or None."""
    state = ((_brief(ctx) or {}).get("brief") or {}).get(PENDING_KEY)
    if not isinstance(state, dict) or not _UUID_RE.match(str(state.get("quotation_id") or "")):
        return None
    if _now() - float(state.get("at") or 0) > PENDING_TTL_SECONDS:
        return None
    return state


def _write_pending(ctx: "menu.MenuContext", state: dict[str, Any] | None) -> None:
    row = _brief(ctx)
    brief = dict((row or {}).get("brief") or {"items": []})
    if state is None:
        if PENDING_KEY not in brief:
            return
        brief.pop(PENDING_KEY)
    else:
        brief[PENDING_KEY] = state
    saas_quotations.save_brief(
        ctx.settings, ctx.tenant_id, str(ctx.conversation["id"]), ctx.wa_id, brief,
        status=(row or {}).get("status") or "quoted",
        missing=list((row or {}).get("missing_fields") or []))


# ---------------------------------------------------------------------------
# The steps
# ---------------------------------------------------------------------------

def _guard(ctx: "menu.MenuContext", quotation_id: str, now: float | None
           ) -> tuple[dict[str, Any] | None, "menu.MenuReply | None"]:
    """The customer's own quotation, or the reply that ends the step (refused / already ordered /
    what changed). ``(quotation, None)`` means: go on."""
    quotation = _own_quotation(ctx, quotation_id)
    if quotation is None:
        return None, _refused(now)
    existing = _existing(ctx, str(quotation["id"]))
    if existing is not None:
        return quotation, _already_reply(existing[0], existing[1], now)
    kind, problems = check(ctx, quotation)
    if kind != "ok":
        return quotation, _changed_reply(quotation, kind, problems, now)
    return quotation, None


def start(ctx: "menu.MenuContext", quotation_id: str, *, now: float | None = None
          ) -> "menu.MenuReply":
    """"Place order": check the quotation again, then ask Pick up or Delivery (two buttons)."""
    quotation, stop = _guard(ctx, quotation_id, now)
    if stop is not None:
        return stop
    qid = str(quotation["id"])
    return _buttons(
        f"Quotation {quotation.get('quotation_number')}: total "
        f"{_money(quotation.get('currency'), quotation.get('total'))}.\n\nWill you pick the parts "
        "up, or would you like delivery?",
        [{"id": menu.make_action("qof", f"p-{qid}", now=now), "title": "Pick up"},
         {"id": menu.make_action("qof", f"d-{qid}", now=now), "title": "Delivery"}])


def place(ctx: "menu.MenuContext", quotation_id: str, fulfilment: str, location: str | None,
          *, now: float | None = None) -> "menu.MenuReply":
    """Check once more, create ONE order, alert staff once and answer the customer."""
    quotation, stop = _guard(ctx, quotation_id, now)
    if stop is not None:
        _clear_pending(ctx)
        return stop
    try:
        order, items, created = _create_order(ctx, quotation, fulfilment, location)
    except Exception:  # noqa: BLE001 - nothing was committed; say so
        logger.exception("Order could not be created tenant=%s", ctx.tenant_id)
        return _buttons("I couldn't place your order just now and nothing was created. Please "
                        "try again in a moment, or talk to our team.",
                        [{"id": menu.make_action("qop", str(quotation["id"]), now=now),
                          "title": "Place order"}, _staff_button(now)])
    _clear_pending(ctx)
    if not created:
        return _already_reply(order, items, now)
    _alert_staff(ctx, order, quotation, items)
    import dataclasses  # noqa: PLC0415

    return dataclasses.replace(menu._text(received_text(order, items)),  # noqa: SLF001
                               consent_due=True)


def _clear_pending(ctx: "menu.MenuContext") -> None:
    try:
        _write_pending(ctx, None)
    except Exception:  # noqa: BLE001 - expires by itself
        logger.warning("Order question state not cleared tenant=%s", ctx.tenant_id)


def _ask_place(ctx: "menu.MenuContext", quotation_id: str, now: float | None) -> "menu.MenuReply":
    quotation, stop = _guard(ctx, quotation_id, now)
    if stop is not None:
        return stop
    try:
        _write_pending(ctx, {"quotation_id": str(quotation["id"]), "fulfilment": "delivery",
                             "at": int(_now())})
    except Exception:  # noqa: BLE001
        logger.exception("Order question not saved tenant=%s", ctx.tenant_id)
        return _buttons("I couldn't note your choice just now. Please tap Place order again.",
                        [_staff_button(now)])
    return menu._text(  # noqa: SLF001
        "Where should we deliver? Please reply with the place (for example the town and "
        "area). Our team will confirm the delivery details with you.")


def reopen(ctx: "menu.MenuContext", quotation_id: str, *, now: float | None = None
           ) -> "menu.MenuReply":
    """"Change list": the quoted items become the open list again (nothing is quoted or ordered)."""
    quotation = _own_quotation(ctx, quotation_id)
    if quotation is None:
        return _refused(now)
    index = _variant_index(ctx)
    if index is None:
        return _buttons("I can't load the catalogue right now. Please try again in a moment.",
                        [_staff_button(now)])
    items: list[dict[str, Any]] = []
    gone: list[str] = []
    for line in quotation.get("lines") or []:
        found = _live(index, line)
        if found is None:
            gone.append(str(line.get("description") or line.get("sku")))
            continue
        product, variant = found
        items.append({"product_name": str(product.get("name") or "Product")[:200],
                      "variant": str(variant.get("name") or "Option")[:100], "weight_kg": None,
                      "quantity": int(line.get("quantity") or 1), "menu": True,
                      "variant_id": str(variant.get("id"))})
    if not items:
        return _buttons("None of the parts on that quotation can be quoted right now. You can "
                        "browse our products or talk to our team.",
                        [menu.browse_button(ctx, now=now),
                         _staff_button(now)])
    previous = ((_brief(ctx) or {}).get("brief") or {})
    saas_quotations.start_brief(ctx.settings, ctx.tenant_id, str(ctx.conversation["id"]), ctx.wa_id)
    menu_quote._save(ctx, items, previous.get("customer_name"),  # noqa: SLF001
                     notes_override=previous.get("notes"))
    note = f"I've reopened the parts from quotation {quotation.get('quotation_number')}."
    if gone:
        note += " I left out what is no longer available: " + "; ".join(gone[:5]) + "."
    return menu_quote.summary_reply(ctx, now=now, note=note)


def handle(ctx: "menu.MenuContext", step: str, arg: str | None, *, now: float | None = None
           ) -> "menu.MenuReply | None":
    """Route one tap. Switch OFF (or quotations / sending off): "That isn't available right now"."""
    if not enabled(ctx):
        return _unavailable(ctx)
    if step in ("dop", "dof", "fso", "fsa", "fsm"):  # T1103: Find my part (no quotation)
        from . import single_order  # noqa: PLC0415 - single_order imports this module

        return single_order.handle(ctx, step, arg, now=now)
    try:
        if step == "qop":
            return start(ctx, arg or "", now=now)
        if step == "qcl":
            return reopen(ctx, arg or "", now=now)
        if step == "qof":
            match = _FULFIL_ARG_RE.match(arg or "")
            if not match:
                return _refused(now)
            if match.group(1) == "p":
                return place(ctx, match.group(2), "pickup", None, now=now)
            return _ask_place(ctx, match.group(2), now)
    except Exception:  # noqa: BLE001 - a storage failure must not look like success
        logger.exception("Order tap failed tenant=%s step=%s", ctx.tenant_id, step)
        return _buttons("I couldn't do that just now and nothing was ordered. Please try again, "
                        "or tap Talk to staff.", [_staff_button(now)])
    return None


def handle_text(ctx: "menu.MenuContext", text: str, *, now: float | None = None
                ) -> "menu.MenuReply | None":
    """Typed words. "place order" / "nataka kuorder" do what the button does for the customer's
    latest quotation; while the delivery place is awaited the next message is the place. A bare
    "yes" / "ok" never places an order. None = not ours (the message continues as today)."""
    if not enabled(ctx):
        return None
    try:
        state = pending(ctx)
        words = normalise(text)
        if is_place_order_text(text):
            from . import single_order  # noqa: PLC0415

            if single_order.mode(ctx):  # T1103: a live Find my part request is the newest
                live = single_order.live_direct(ctx)
                if live is not None:
                    return single_order.start(ctx, str(live["id"]), now=now)
            latest = saas_quotations.latest_quotation_for_customer(
                ctx.settings, ctx.tenant_id, str(ctx.wa_id))
            return start(ctx, str(latest["id"]), now=now) if latest else None
        if state is None:
            return None
        if words in _CANCEL_WORDS:
            _clear_pending(ctx)
            return menu._text("Okay, I haven't placed an order. Your quotation is still above; "  # noqa: SLF001
                              "reply \"place order\" whenever you're ready."
                              if not state.get("direct") else
                              "Okay, I haven't placed an order. Reply \"place order\" "
                              "whenever you're ready.")
        place_text = " ".join(str(text or "").split())
        if (len(words) < 2 or words in _NOT_A_PLACE or "?" in place_text
                or _NOT_PLACE_RE.search(words) or not re.search(r"[^\W\d_]", words)
                or menu.is_menu_word(text)):
            return None
        if state.get("direct"):  # T1103: a Find my part order (no quotation)
            from . import single_order  # noqa: PLC0415

            return single_order.place(ctx, str(state["quotation_id"]), "delivery",
                                      place_text[:MAX_LOCATION], now=now)
        return place(ctx, str(state["quotation_id"]), "delivery", place_text[:MAX_LOCATION],
                     now=now)
    except Exception:  # noqa: BLE001
        logger.exception("Typed order step failed tenant=%s", ctx.tenant_id)
        return None
