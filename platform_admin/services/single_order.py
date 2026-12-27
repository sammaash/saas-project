"""T1103: "Find my part" ends in Place order (no PDF), and an old unfinished list is never merged
silently.

Switch: ``configuration.menu.flow.single_part_ends_in`` = ``"order"`` (default / anything else:
``"quotation"``, exactly as before). It only takes effect when the Flow, quotations,
``quotations.place_order`` and WhatsApp sending are all on (:func:`mode`).

What this module owns (everything else reuses ``quote_order`` / ``menu`` / ``quotation_flow``):

* the reply after a Find my part request (:func:`list_reply`): the part, quantity, price each and
  total from the LIVE catalogue and three buttons (Place order / Talk to staff / Main menu). No
  quotation row, no PDF, no quotation number;
* Place order -> Pick up / Delivery -> ONE order (:func:`start`, :func:`place`), created with
  ``quote_order._create_order`` (the existing order functions, the same checks and the same staff
  alert) from a *snapshot* of the list, keyed ``quotation:<request id>`` so repeated taps, duplicate
  webhooks and an old button return the same order;
* the question when the open list already holds other items (:func:`before_save`, :func:`answer`).

State lives in the conversation's existing quotation request (``quotation_briefs.brief``), like the
pending order state of T1099: ``find_part`` (a Find my part request is being completed),
``direct`` (the snapshot the Place order button belongs to) and ``hold`` (the new part waiting for
the customer's answer about the old list). No migration.
"""

from __future__ import annotations

import dataclasses
import logging
import time
import uuid
from decimal import Decimal
from typing import Any, Mapping

from saas import quotations as saas_quotations

from . import menu, menu_quote, part_alert, quote_order

logger = logging.getLogger("platform_admin.single_order")

SETTING = "single_part_ends_in"
STEPS = frozenset({"dop", "dof", "fso", "fsa", "fsm"})
STATE_TTL_SECONDS = 1800
HEADER = "Your order"
READY_LINE = "Our team will confirm the fit and how to pay."
#: WhatsApp's limit for the body of a message with buttons, and a safe size for a plain text.
BODY_LIMIT = 1024
TEXT_LIMIT = 4000


def _now() -> float:
    return time.time()


def _conversation_id(ctx: "menu.MenuContext") -> str:
    return str((ctx.conversation or {}).get("id") or "")


# ---------------------------------------------------------------------------
# The switch
# ---------------------------------------------------------------------------

def setting_value(document: Mapping[str, Any] | None) -> str:
    """``"order"`` only for the exact stored string; anything else is ``"quotation"``."""
    raw = (((document or {}).get("configuration") or {}).get("menu") or {}).get("flow")
    value = raw.get(SETTING) if isinstance(raw, dict) else None
    return "order" if value == "order" else "quotation"


def mode(ctx: "menu.MenuContext") -> bool:
    """True when Find my part ends in Place order for this business right now."""
    try:
        return bool(
            setting_value(ctx.document) == "order"
            and menu.flow_config(ctx.document) is not None
            and quote_order.enabled(ctx)  # place_order + quotations + sending + a conversation
        )
    except Exception:  # noqa: BLE001 - never decide "order" from a settings document we cannot read
        return False


# ---------------------------------------------------------------------------
# The open request (read / write with the keys this module owns)
# ---------------------------------------------------------------------------

def _row(ctx: "menu.MenuContext") -> dict[str, Any] | None:
    return saas_quotations.load_brief(ctx.settings, ctx.tenant_id, _conversation_id(ctx))


def _mine(ctx: "menu.MenuContext", row: Mapping[str, Any] | None) -> bool:
    """The stored request belongs to THIS customer (the tenant is enforced by the query itself).

    A request saved for another customer key, or with no customer recorded, is never used."""
    stored = str((row or {}).get("customer_wa_id") or "")
    return bool(stored) and stored == str(ctx.wa_id or "")


def _open(ctx: "menu.MenuContext") -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """``(brief, items)`` of the open request (collecting / ready, recent); ``({}, [])`` if none."""
    row = saas_quotations.active_brief(ctx.settings, ctx.tenant_id, _conversation_id(ctx))
    brief = dict((row or {}).get("brief") or {})
    items = [dict(i) for i in brief.get("items") or []
             if isinstance(i, dict) and i.get("product_name")]
    return brief, items


def _write(ctx: "menu.MenuContext", brief: dict[str, Any], *, status: str | None = None) -> None:
    row = _row(ctx)
    items = [i for i in brief.get("items") or [] if isinstance(i, dict)]
    try:
        missing = list(saas_quotations.evaluate_brief(
            ctx.settings, ctx.tenant_id, {"items": items}).get("missing") or [])
    except saas_quotations.QuotationError:
        missing = ["quantity"]
    saas_quotations.save_brief(
        ctx.settings, ctx.tenant_id, _conversation_id(ctx), ctx.wa_id, brief,
        status=status or (row or {}).get("status") or "collecting",
        missing=missing if items else ["items"])


def mark_find_part(ctx: "menu.MenuContext") -> None:
    """The open request is a Find my part request: its typed answers (missing option or quantity)
    end in the order reply, not in a PDF."""
    brief, _items = _open(ctx)
    if not brief:
        return
    brief["find_part"] = int(_now())
    brief.pop("direct", None)
    _write(ctx, brief)


def find_part_live(brief: Mapping[str, Any] | None) -> bool:
    stamp = (brief or {}).get("find_part")
    return (isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
            and 0 <= _now() - float(stamp) <= STATE_TTL_SECONDS)


def _fresh(state: Any) -> dict[str, Any] | None:
    if not isinstance(state, dict):
        return None
    stamp = state.get("at")
    if not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
        return None
    return state if 0 <= _now() - float(stamp) <= STATE_TTL_SECONDS else None


# ---------------------------------------------------------------------------
# Replies
# ---------------------------------------------------------------------------

def _staff(now: float | None) -> dict[str, str]:
    return {"id": menu.make_action("staff", now=now), "title": "Talk to staff"}


def _main(now: float | None) -> dict[str, str]:
    return {"id": menu.make_action("main", now=now), "title": "Main menu"}


def _escape(text: str, now: float | None, header: str = HEADER) -> "menu.MenuReply":
    return menu._buttons(text, [_staff(now), _main(now)], header=header)  # noqa: SLF001


def _unavailable_reply(now: float | None) -> "menu.MenuReply":
    return _escape("I couldn't do that just now and nothing was ordered. Please try again, or "
                   "tap Talk to staff.", now)


def _label(product: Mapping[str, Any], variant: Mapping[str, Any]) -> str:
    """"Product – Option"; a product with a single option is just the product (as in the form)."""
    name, option = str(product.get("name") or "Item"), str(variant.get("name") or "")
    if len(menu._active_variants(dict(product))) <= 1 and product.get("variants") is not None:  # noqa: SLF001
        return name[:200]
    if option and option.casefold() != name.casefold():
        return f"{name} – {option}"[:200]
    return name[:200]


def _money(ctx: "menu.MenuContext", amount: Any) -> str:
    return quote_order._money(menu._currency(ctx) or "KES", amount)  # noqa: SLF001


def _shorten(text: str, width: int) -> str:
    """At most ``width`` characters. The middle goes, so the start (the part) and the end (left /
    right, the years, an amount) stay readable."""
    if len(text) <= width:
        return text
    if width <= 1:
        return "…"[:width]
    tail = (width - 1) // 2
    return text[:width - 1 - tail].rstrip() + "…" + text[len(text) - tail:].lstrip()


def _compose(heads: tuple[str, ...], rows: list[tuple[str, str, str]], tail: list[str],
             limit: int) -> str:
    """The order message within ``limit`` characters WITHOUT ever losing a line, an amount, the
    total or the closing sentence: only part names are shortened (evenly, in the middle), then a
    shorter opening is used. ``rows`` are ``(before, part name, after)``; ``heads`` go from the
    fullest opening to the shortest."""
    def build(head: str, width: int) -> str:
        body = [f"{before}{_shorten(name, width)}{after}" for before, name, after in rows]
        return "\n".join(([head, ""] if head else []) + body + tail)

    longest = max((len(name) for _b, name, _a in rows), default=0)
    text = ""
    for smallest, openings in ((24, heads[:1]), (4, heads)):
        for head in openings:
            for width in range(longest, min(smallest, longest) - 1, -1):
                text = build(head, width)
                if len(text) <= limit:
                    return text
    return text


def _tax(ctx: "menu.MenuContext", subtotal: Decimal) -> Decimal:
    """The business's tax on the list, worked out as on its quotations (0 when it has none)."""
    rate, _treatment = saas_quotations._tax_configuration(  # noqa: SLF001
        (ctx.document or {}).get("configuration") or {})
    if rate is None:
        return Decimal("0")
    return saas_quotations._money(subtotal * rate / Decimal("100"))  # noqa: SLF001


def _total(direct: Mapping[str, Any]) -> Decimal:
    """The total the customer was shown for this snapshot, tax included."""
    return sum((Decimal(l["unit_price"]) * l["quantity"] for l in direct["lines"]),
               Decimal(str(direct.get("tax") or "0")))


def _names(items: list[Mapping[str, Any]], limit: int = 3) -> str:
    parts = []
    for item in items[:limit]:
        quantity = item.get("quantity")
        label = _shorten(menu_quote._item_label(item), 120)  # noqa: SLF001
        parts.append(f"{quantity} x {label}" if quantity else label)
    text = ", ".join(parts)
    return text + (f" and {len(items) - limit} more" if len(items) > limit else "")


# ---------------------------------------------------------------------------
# Step 2: the order reply for the open list
# ---------------------------------------------------------------------------

def list_reply(ctx: "menu.MenuContext", *, lead: str = "", allow_ask: bool = False,
               now: float | None = None) -> "menu.MenuReply | None":
    """The reply of step 2 for the whole open list, and the snapshot Place order belongs to.

    Prices, options and stock come from the live catalogue only. ``None`` means "not decided
    here" (nothing usable to read, or something the team must price): the caller carries on as
    before. A list that still lacks an option or a quantity is answered with the usual question
    when ``allow_ask``; otherwise ``None`` (the existing quotation path asks, and the answer ends
    here because of ``find_part``).
    """
    brief, items = _open(ctx)
    if not items:
        return None
    try:
        evaluation = saas_quotations.evaluate_brief(ctx.settings, ctx.tenant_id, {"items": items})
    except saas_quotations.QuotationError:
        return None
    if evaluation.get("needs_staff"):
        return None
    if evaluation.get("missing"):
        if not allow_ask:
            return None
        from . import quotation_flow  # noqa: PLC0415

        products = menu._catalogue(ctx) or []  # noqa: SLF001
        brief["find_part"] = int(_now())
        _write(ctx, brief, status="collecting")
        return menu._buttons(  # noqa: SLF001
            (lead + " " if lead else "") + quotation_flow._question(evaluation, items, products),  # noqa: SLF001
            [_staff(now), _main(now)], header=HEADER)
    lines: list[dict[str, Any]] = []
    unusable: list[str] = []
    for entry in evaluation.get("items") or []:
        product, variant = entry.get("product") or {}, entry.get("variant") or {}
        quantity = int(entry.get("quantity") or 0)
        label = _label(product, variant)
        problem = menu._flow_stock_problem(dict(variant), quantity, label)  # noqa: SLF001
        if problem or not quantity or variant.get("price") is None:
            unusable.append(problem or f"{label} is not available right now.")
            continue
        lines.append({
            "variant_id": str(variant.get("id")), "product_id": str(product.get("id") or "") or None,
            "sku": variant.get("sku"), "product_name": str(product.get("name") or ""),
            "variant_name": str(variant.get("name") or ""), "label": label,
            "quantity": quantity, "unit_price": str(variant.get("price"))})
    named = " ".join(unusable[:3])
    if len(unusable) > 3:
        named += f" {len(unusable) - 3} more on your list can't be ordered right now either."
    note = (named + (" I've left those out of your order." if lines else "") if unusable else "")
    head = " ".join(part for part in (lead, note) if part)
    if not lines:
        return _escape((_shorten(head, 800) + " " if head else "") +
                       "None of the parts on your list can be ordered right now. Our team can "
                       "help you.", now)
    try:
        tax = _tax(ctx, sum((Decimal(l["unit_price"]) * l["quantity"] for l in lines), Decimal("0")))
    except saas_quotations.QuotationError:
        return None  # the tax setting is unusable: never show a total we cannot stand behind
    request_id = str(uuid.uuid4())
    brief.pop("find_part", None)
    direct = {"id": request_id, "at": int(_now()), "lines": lines, "tax": str(tax)}
    brief["direct"] = direct
    try:
        _write(ctx, brief, status="ready")
    except Exception:  # noqa: BLE001 - never offer a button we could not tie to the list
        logger.exception("Order request not saved tenant=%s", ctx.tenant_id)
        return _unavailable_reply(now)
    if len(lines) == 1:
        only = lines[0]
        rows = [(f"{only['quantity']} x ", only["label"], "")]
        tail = [f"Price each: {_money(ctx, only['unit_price'])}"]
    else:
        rows = [(f"- {l['quantity']} x ", l["label"],
                 f": {_money(ctx, Decimal(l['unit_price']) * l['quantity'])}") for l in lines]
        tail = []
    if tax > 0:
        tail.append(f"Tax: {_money(ctx, tax)}")
    tail += [f"Total: {_money(ctx, _total(direct))}", "", READY_LINE]
    heads: tuple[str, ...] = (head,)
    if unusable:
        heads += ((f"{len(unusable)} part{'s' if len(unusable) > 1 else ''} on your list can't be "
                   "ordered right now, so I've left "
                   f"{'them' if len(unusable) > 1 else 'it'} out."),)
    return menu._buttons(_compose(heads, rows, tail, TEXT_LIMIT), [  # noqa: SLF001
        {"id": menu.make_action("dop", request_id, now=now), "title": "Place order"},
        _staff(now), _main(now)], header=HEADER, body=_compose(heads, rows, tail, BODY_LIMIT))


# ---------------------------------------------------------------------------
# The old unfinished list
# ---------------------------------------------------------------------------

def _same_part(item: Mapping[str, Any], entry: Mapping[str, Any]) -> bool:
    if menu_quote._norm(item.get("product_name")) != menu_quote._norm(entry.get("product_name")):  # noqa: SLF001
        return False
    option = entry.get("variant")
    # "The same part and option": a new request with no option, or one we could not match, is
    # NOT the same part, so it is held and the customer is asked first.
    return bool(option) and bool(item.get("variant")) and (
        menu_quote._norm(item.get("variant")) == menu_quote._norm(option))  # noqa: SLF001


def before_save(ctx: "menu.MenuContext", entry: dict[str, Any], patch: Mapping[str, Any], *,
                problem: bool, now: float | None = None) -> "menu.MenuReply | str":
    """Decide what happens to the new part before it touches the open list.

    Returns ``"save"`` (carry on as today), ``"skip"`` (the new part is not usable and an old list
    exists: say so as today, but do not put the part on that list) or the QUESTION reply (the new
    part is held, not on the list, until the customer answers).
    """
    _brief, items = _open(ctx)
    if not items or (len(items) == 1 and _same_part(items[0], entry)):
        return "save"
    if problem:
        return "skip"
    hold_id = str(uuid.uuid4())
    brief = dict(_brief)
    brief.pop("direct", None)
    brief.pop("find_part", None)
    brief["hold"] = {"id": hold_id, "at": int(_now()), "entry": entry,
                     "notes": patch.get("notes"), "name": patch.get("customer_name")}
    _write(ctx, brief)
    new = _shorten(menu_quote._item_label(entry), 120)  # noqa: SLF001
    text = (f"You still have an unfinished list: {_names(items)}.\n\nDo you want to order only "
            f"{new}, or add it to that list?")
    return menu._buttons(text, [  # noqa: SLF001
        {"id": menu.make_action("fso", hold_id, now=now), "title": "Only this part"},
        {"id": menu.make_action("fsa", hold_id, now=now), "title": "Add to my list"},
        {"id": menu.make_action("fsm", hold_id, now=now), "title": "Main menu"}],
        header="Your list")


def _expired(ctx: "menu.MenuContext", now: float | None) -> "menu.MenuReply":
    return menu._buttons(  # noqa: SLF001
        "That question has expired, so I haven't changed your list or ordered anything. "
        "Tap Find my part to start again, or talk to our team.",
        [menu.browse_button(ctx, now=now), _staff(now), _main(now)], header="Your list")


def answer(ctx: "menu.MenuContext", step: str, hold_id: str | None, *,
           now: float | None = None) -> "menu.MenuReply":
    """The customer's answer to the old-list question."""
    row = _row(ctx) or {}
    if row and not _mine(ctx, row):  # another customer's button: change nothing, reveal nothing
        return quote_order._refused(now)  # noqa: SLF001
    brief = dict(row.get("brief") or {})
    hold = brief.get("hold")
    if not isinstance(hold, dict) or hold.get("id") != hold_id or _fresh(hold) is None:
        if isinstance(hold, dict) and hold.get("id") == hold_id:
            brief.pop("hold", None)  # expired: forget it, nothing was merged
            try:
                _write(ctx, brief)
            except Exception:  # noqa: BLE001
                logger.warning("Expired hold not cleared tenant=%s", ctx.tenant_id)
        return _expired(ctx, now)
    entry = dict(hold.get("entry") or {})
    brief.pop("hold", None)
    if step == "fsm":  # keep the old list as it was; the new part is dropped
        _write(ctx, brief)
        main = menu._render_step(ctx, menu.Selection("main", None), now=now)  # noqa: SLF001
        line = "Okay, I've kept your list as it was and haven't added the new part."
        return menu_quote._with_line(main, line) if main else menu._text(line)  # noqa: SLF001
    old = [dict(i) for i in brief.get("items") or [] if isinstance(i, dict) and i.get("product_name")]
    notes, name = hold.get("notes"), hold.get("name")
    if step == "fso":  # only this part: the old items are cleared first
        new_items = [entry]
        brief["notes"] = notes
        lead = ""
    else:  # fsa: the whole list
        same = next((i for i in old if _same_part(i, entry)), None)
        if same is not None:
            same.update({k: v for k, v in entry.items() if v is not None})
            new_items = old
        elif len(old) >= menu_quote.MAX_ITEMS:
            _write(ctx, brief)
            return _escape(f"Your list is full ({menu_quote.MAX_ITEMS} items), so I couldn't add "
                           f"{menu_quote._item_label(entry)}. I haven't changed your list.", now)  # noqa: SLF001
        else:
            new_items = [*old, entry]
        if notes:
            brief["notes"] = str(notes)[:1000]
        lead = ""
    brief["items"] = new_items
    if name:
        brief["customer_name"] = str(name)[:200]
    brief.pop("direct", None)
    _write(ctx, brief, status="collecting")
    reply = list_reply(ctx, lead=lead, allow_ask=True, now=now)
    if reply is None:
        return _escape("I couldn't prepare your order from that list. Our team can help.", now)
    return reply


# ---------------------------------------------------------------------------
# Place order
# ---------------------------------------------------------------------------

def _direct(ctx: "menu.MenuContext", request_id: str) -> dict[str, Any] | None:
    """The snapshot of THIS request, only while it is still the open, unquoted list of this
    customer's conversation (another customer / tenant has a different row; a quoted list is the
    quotation's own Place order)."""
    if not quote_order._UUID_RE.match(str(request_id or "")):  # noqa: SLF001
        return None
    row = _row(ctx) or {}
    if row.get("status") not in ("collecting", "ready") or not _mine(ctx, row):
        return None
    direct = _fresh(((row.get("brief") or {}).get("direct")))
    return direct if direct and direct.get("id") == request_id and direct.get("lines") else None


def live_direct(ctx: "menu.MenuContext") -> dict[str, Any] | None:
    row = _row(ctx) or {}
    if row.get("status") not in ("collecting", "ready") or not _mine(ctx, row):
        return None
    direct = _fresh(((row.get("brief") or {}).get("direct")))
    return direct if direct and direct.get("lines") else None


def _pseudo(ctx: "menu.MenuContext", direct: Mapping[str, Any]) -> dict[str, Any]:
    """The snapshot in the shape ``quote_order`` reads a quotation in. It is never stored."""
    lines = [{"sku": l.get("sku"), "description": l["label"], "quantity": l["quantity"],
              "unit_price": l["unit_price"], "source_variant_id": l["variant_id"],
              "source_product_id": l.get("product_id")} for l in direct["lines"]]
    return {"id": direct["id"], "quotation_number": None, "status": "issued", "lines": lines,
            "currency": menu._currency(ctx) or "KES",  # noqa: SLF001
            "tax_amount": str(direct.get("tax") or "0"), "total": str(_total(direct)), "expiry_date": None,
            "customer_name": (ctx.customer or {}).get("name")}


def _already(ctx: "menu.MenuContext", request_id: str, now: float | None
             ) -> tuple[bool, "menu.MenuReply | None"]:
    """``(found, reply)``: the order of this request, if any. Only the sender's own order is shown."""
    found = quote_order._existing(ctx, request_id)  # noqa: SLF001
    if found is None:
        return False, None
    order, items = found
    if str(order.get("whatsapp_wa_id") or "") != str(ctx.wa_id or ""):
        return True, quote_order._refused(now)  # noqa: SLF001 - not this customer's: leak nothing
    text = (f"Order {order['order_number']} was already received: "
            f"{quote_order._items_text(items)}, total "  # noqa: SLF001
            f"{quote_order._money(order.get('currency'), order.get('total'))}. "  # noqa: SLF001
            "I haven't created another one. " + READY_LINE)
    return True, quote_order._buttons(text, [_staff(now), _main(now)])  # noqa: SLF001


def _guard(ctx: "menu.MenuContext", request_id: str, now: float | None
           ) -> tuple[dict[str, Any] | None, "menu.MenuReply | None"]:
    """``(snapshot, None)`` to go on, or ``(None, the reply that ends the step)``."""
    if not mode(ctx):
        return None, quote_order._unavailable(ctx)  # noqa: SLF001
    found, reply = _already(ctx, request_id, now)
    if found:
        return None, reply
    direct = _direct(ctx, request_id)
    if direct is None:
        return None, _escape(
            "That order request is no longer open, so I haven't placed an order. Tap Find my "
            "part to start again, or talk to our team.", now)
    kind, problems = quote_order.check(ctx, _pseudo(ctx, direct))
    if kind != "ok":
        if kind == "unreadable":
            return None, _escape("I can't check the catalogue right now, so I haven't placed an "
                                 "order. Please try again in a moment.", now)
        body = "Since I showed you the price:\n" + "\n".join(
            f"- {_shorten(p, 140)}" for p in problems[:5])
        if len(problems) > 5:
            body += f"\n- and {len(problems) - 5} more changes"
        return None, menu._buttons(  # noqa: SLF001
            f"{body}\n\nI haven't placed an order. Tap Find my part to look again, or talk to "
            "our team.", [menu.browse_button(ctx, now=now), _staff(now), _main(now)],
            header=HEADER)
    return direct, None


def start(ctx: "menu.MenuContext", request_id: str, *, now: float | None = None
          ) -> "menu.MenuReply":
    """"Place order": check again, then ask Pick up or Delivery."""
    direct, stop = _guard(ctx, request_id, now)
    if stop is not None:
        return stop
    rid = str(direct["id"])
    return quote_order._buttons(  # noqa: SLF001
        f"Total {_money(ctx, _total(direct))}.\n\nWill you pick the parts up, or would you like delivery?",
        [{"id": menu.make_action("dof", f"p-{rid}", now=now), "title": "Pick up"},
         {"id": menu.make_action("dof", f"d-{rid}", now=now), "title": "Delivery"}])


def ask_place(ctx: "menu.MenuContext", request_id: str, now: float | None) -> "menu.MenuReply":
    direct, stop = _guard(ctx, request_id, now)
    if stop is not None:
        return stop
    try:
        quote_order._write_pending(ctx, {  # noqa: SLF001
            "quotation_id": str(direct["id"]), "fulfilment": "delivery", "direct": True,
            "at": int(_now())})
    except Exception:  # noqa: BLE001
        logger.exception("Order question not saved tenant=%s", ctx.tenant_id)
        return quote_order._buttons("I couldn't note your choice just now. Please tap Place "  # noqa: SLF001
                                    "order again.", [_staff(now)])
    return menu._text(  # noqa: SLF001
        "Where should we deliver? Please reply with the place (for example the town and "
        "area). Our team will confirm the delivery details with you.")


def _clear_ordered(ctx: "menu.MenuContext", direct: Mapping[str, Any]) -> None:
    """The ordered items leave the open list so they are never quoted or ordered again."""
    row = _row(ctx) or {}
    brief = dict(row.get("brief") or {})
    ordered_ids = {str(l["variant_id"]) for l in direct["lines"]}
    ordered_names = {(menu_quote._norm(l["product_name"]), menu_quote._norm(l["variant_name"]))  # noqa: SLF001
                     for l in direct["lines"]}
    kept = [i for i in brief.get("items") or [] if isinstance(i, dict) and not (
        str(i.get("variant_id") or "") in ordered_ids
        or (menu_quote._norm(i.get("product_name")), menu_quote._norm(i.get("variant"))) in ordered_names)]  # noqa: SLF001
    for key in ("direct", "find_part", quote_order.PENDING_KEY):
        brief.pop(key, None)
    brief["items"] = kept
    if not kept:
        brief.pop("notes", None)
    _write(ctx, brief, status="collecting")


def place(ctx: "menu.MenuContext", request_id: str, fulfilment: str, location: str | None, *,
          now: float | None = None) -> "menu.MenuReply":
    """Check once more, create ONE order, alert staff once, answer the customer."""
    direct, stop = _guard(ctx, request_id, now)
    if stop is not None:
        quote_order._clear_pending(ctx)  # noqa: SLF001
        return stop
    pseudo = _pseudo(ctx, direct)
    try:
        order, items, created = quote_order._create_order(ctx, pseudo, fulfilment, location)  # noqa: SLF001
    except Exception:  # noqa: BLE001 - nothing was committed; say so
        logger.exception("Order could not be created tenant=%s", ctx.tenant_id)
        return quote_order._buttons(  # noqa: SLF001
            "I couldn't place your order just now and nothing was created. Please try again in a "
            "moment, or talk to our team.",
            [{"id": menu.make_action("dop", str(direct["id"]), now=now), "title": "Place order"},
             _staff(now)])
    if not created:
        quote_order._clear_pending(ctx)  # noqa: SLF001
        return _already(ctx, request_id, now)[1] or quote_order._already_reply(order, items, now)  # noqa: SLF001
    quote_order._alert_staff(ctx, order, pseudo, items)  # noqa: SLF001 - reads the note first
    try:
        _clear_ordered(ctx, direct)
    except Exception:  # noqa: BLE001 - the order exists; the idempotency key guards a repeat
        logger.exception("Ordered items not cleared tenant=%s", ctx.tenant_id)
    return dataclasses.replace(menu._text(quote_order.received_text(order, items)),  # noqa: SLF001
                               consent_due=True)


def handle(ctx: "menu.MenuContext", step: str, arg: str | None, *, now: float | None = None
           ) -> "menu.MenuReply | None":
    """Route one tap of this module (the switch is re-read on every tap)."""
    try:
        if step in ("fso", "fsa", "fsm"):
            if not mode(ctx):
                return quote_order._unavailable(ctx)  # noqa: SLF001
            return answer(ctx, step, arg, now=now)
        if step == "dop":
            return start(ctx, arg or "", now=now)
        if step == "dof":
            match = quote_order._FULFIL_ARG_RE.match(arg or "")  # noqa: SLF001
            if not match:
                return quote_order._refused(now)  # noqa: SLF001
            if match.group(1) == "p":
                return place(ctx, match.group(2), "pickup", None, now=now)
            return ask_place(ctx, match.group(2), now)
    except Exception:  # noqa: BLE001 - a storage failure must not look like success
        logger.exception("Find my part tap failed tenant=%s step=%s", ctx.tenant_id, step)
        return _unavailable_reply(now)
    return None
