"""T1094: build a quotation with taps only (WhatsApp menu path).

After a customer taps one exact option the menu asks "How many would you like?" as a list of
quantities. The tapped quantity carries the exact option, so it can only change that item.
The request so far is then shown (quantity, product, option, line total, total) with three
buttons: add another item, get the quotation, change the list.

State lives in the existing quotation request (``quotation_briefs.brief.items``); no schema
change. Every item added from the menu carries a few extra keys the quotation matcher ignores:

* ``menu`` -- the item came from a tap (the flow then shows the list, not a quotation, after
  a typed number);
* ``variant_id`` -- the exact option tapped;
* ``asked`` -- the item the customer was last asked "how many" about (at most one): a typed
  bare number answers THIS item, never an earlier one;
* ``recent`` -- the item tapped last, so "Add another item" reopens its category.

Prices are never stored: every screen re-reads the live catalogue (``evaluate_brief``).
Nothing here issues a quotation; "Get quotation" goes through ``quotation_flow.run`` so the
quotation is created exactly as for a typed request (catalogue prices, idempotency key).
"""

from __future__ import annotations

import dataclasses
import logging
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

from saas import quotations as saas_quotations

from . import menu, part_alert

logger = logging.getLogger("platform_admin.menu_quote")

#: Menu steps this module owns (registered in ``menu.STEPS``).
STEPS = frozenset({"qty", "qmore", "qadd", "qget", "qchg", "qrm", "qnew"})
QUANTITY_CHOICES = (1, 2, 3, 4, 5, 6, 10)
MAX_ITEMS = saas_quotations.MAX_BRIEF_ITEMS
#: Rows of the "Change list" screen that can be items (two rows are kept for the other choices).
MAX_REMOVE_ROWS = 8
#: The words the "Get quotation" tap is run as through the quotation flow.
GET_QUOTATION_TEXT = "Please send my quotation"
BODY_LIMIT = 1000
TEXT_LIMIT = 3800
_QTY_ARG_RE = re.compile(r"^(\d{1,2})-([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                         r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$")


# ---------------------------------------------------------------------------
# The request (stored items)
# ---------------------------------------------------------------------------

def _conversation_id(ctx: "menu.MenuContext") -> str | None:
    return str(ctx.conversation["id"]) if ctx.conversation and ctx.conversation.get("id") else None


def can_quote(ctx: "menu.MenuContext") -> bool:
    return bool(
        menu.quotations_offered(ctx)
        and getattr(ctx.settings, "whatsapp_send_enabled", False)
        and _conversation_id(ctx)
        and ctx.wa_id
    )


def _open_items(ctx: "menu.MenuContext") -> tuple[list[dict[str, Any]], str | None]:
    """The open request's items and the customer name typed so far (``([], None)`` if none)."""
    row = saas_quotations.active_brief(ctx.settings, ctx.tenant_id, _conversation_id(ctx))
    if not row:
        return [], None
    brief = row.get("brief") or {}
    items = [dict(i) for i in brief.get("items") or [] if isinstance(i, dict)]
    return items, brief.get("customer_name")


def _save(ctx: "menu.MenuContext", items: list[dict[str, Any]], name: str | None,
          *, status: str = "collecting", notes_override: str | None = None) -> None:
    try:
        missing = list(saas_quotations.evaluate_brief(
            ctx.settings, ctx.tenant_id, {"items": items}).get("missing") or [])
    except saas_quotations.QuotationError:
        missing = ["quantity"]
    # T1095: a note given in a Flow stays on the request while its list is changed.
    notes = notes_override or ((saas_quotations.active_brief(
        ctx.settings, ctx.tenant_id, _conversation_id(ctx)) or {}).get("brief") or {}).get("notes")
    saas_quotations.save_brief(
        ctx.settings, ctx.tenant_id, _conversation_id(ctx), ctx.wa_id,
        {"items": items, **({"customer_name": name} if name else {}),
         **({"notes": notes} if notes else {})},
        status=status, missing=missing if items else ["items"],
    )


def _norm(value: Any) -> str:
    return saas_quotations._normalize_name(value)  # noqa: SLF001 - shared helper


def _find(items: Sequence[Mapping[str, Any]], variant_id: str | None,
          product_name: Any = None, option_name: Any = None) -> int | None:
    """Index of the line for this exact option (never merged by product name alone)."""
    for index, item in enumerate(items):
        if variant_id and str(item.get("variant_id") or "") == str(variant_id):
            return index
    if product_name is not None:
        for index, item in enumerate(items):
            if (not item.get("variant_id") and _norm(item.get("product_name")) == _norm(product_name)
                    and _norm(item.get("variant")) == _norm(option_name)):
                return index
    return None


def _flag_only(items: list[dict[str, Any]], index: int, *flags: str) -> None:
    for item in items:
        for flag in flags:
            item.pop(flag, None)
    for flag in flags:
        items[index][flag] = True


def add_option(ctx: "menu.MenuContext", product: Mapping[str, Any],
               variant: Mapping[str, Any]) -> str:
    """Put the tapped option on the request. ``"added"``, ``"again"`` (already on it, no
    duplicate line) or ``"full"`` (20 items). It becomes the item the customer is asked about."""
    saas_quotations.start_brief(ctx.settings, ctx.tenant_id, _conversation_id(ctx), ctx.wa_id)
    items, name = _open_items(ctx)
    product_name = str(product.get("name") or "Product")[:200]
    option_name = str(variant.get("name") or "Option")[:100]
    index = _find(items, str(variant.get("id")), product_name, option_name)
    outcome = "again"
    if index is None:
        if len(items) >= MAX_ITEMS:
            return "full"
        items.append({"product_name": product_name, "variant": option_name,
                      "weight_kg": None, "quantity": None})
        index = len(items) - 1
        outcome = "added"
    items[index].update({"menu": True, "variant_id": str(variant.get("id"))})
    _flag_only(items, index, "asked", "recent")
    _save(ctx, items, name)
    return outcome


def set_quantity(ctx: "menu.MenuContext", variant_id: str, quantity: int) -> bool:
    """Set the quantity of the line of this exact option (and only that line)."""
    items, name = _open_items(ctx)
    index = _find(items, variant_id)
    if index is None:
        return False
    items[index]["quantity"] = int(quantity)
    items[index].pop("asked", None)
    _flag_only(items, index, "recent")
    _save(ctx, items, name)
    return True


def ask_for(ctx: "menu.MenuContext", variant_id: str) -> bool:
    items, name = _open_items(ctx)
    index = _find(items, variant_id)
    if index is None:
        return False
    _flag_only(items, index, "asked")
    _save(ctx, items, name)
    return True


def remove_index(ctx: "menu.MenuContext", index: int) -> dict[str, Any] | None:
    items, name = _open_items(ctx)
    if not 0 <= index < len(items):
        return None
    removed = items.pop(index)
    if items:
        _save(ctx, items, name)
    else:
        close(ctx)
    return removed


def close(ctx: "menu.MenuContext") -> None:
    """Clear the open request (nothing is quoted and nothing is kept)."""
    saas_quotations.save_brief(ctx.settings, ctx.tenant_id, _conversation_id(ctx), ctx.wa_id,
                               {"items": []}, status="quoted", missing=[])


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _decimal(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _fmt(currency: str, amount: Decimal) -> str:
    return f"{currency + ' ' if currency else ''}{amount:,.2f}"


def _item_label(item: Mapping[str, Any]) -> str:
    product = str(item.get("product_name") or "Item")
    option = str(item.get("variant") or "").strip()
    return f"{product} – {option}" if option and _norm(option) != _norm(product) else product


def describe(settings: Any, tenant_id: str, items: Sequence[Mapping[str, Any]],
             currency: str = "") -> tuple[list[str], str | None]:
    """``(lines, total line)`` for the items, priced from the LIVE catalogue (no stored price)."""
    try:
        evaluation = saas_quotations.evaluate_brief(settings, tenant_id, {"items": list(items)})
        resolved = list(evaluation.get("items") or [])
    except saas_quotations.QuotationError:
        resolved = []
    lines: list[str] = []
    total = Decimal("0")
    complete = bool(items)
    for index, item in enumerate(items):
        label = _item_label(item)
        quantity = item.get("quantity")
        entry = resolved[index] if index < len(resolved) else {}
        variant = (entry or {}).get("variant") or {}
        price = _decimal(variant.get("price")) if variant else None
        if not quantity:
            lines.append(f"- {label}: how many?")
            complete = False
        elif price is None:
            lines.append(f"- {quantity} x {label}: not available right now")
            complete = False
        else:
            line_total = price * int(quantity)
            total += line_total
            lines.append(f"- {quantity} x {label}: {_fmt(currency, line_total)}")
    if not items:
        return lines, None
    return lines, f"{'Total' if complete else 'Total so far'}: {_fmt(currency, total)}"


def _fit(head: str, lines: list[str], tail: list[str], limit: int) -> str:
    """The list text within ``limit`` characters; long lists say how many lines were left out."""
    fixed = "\n".join([head, "", *tail]) if tail else head
    room = limit - len(fixed) - 40
    kept: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > room:
            break
        kept.append(line)
        used += len(line) + 1
    if len(kept) < len(lines):
        kept.append(f"...and {len(lines) - len(kept)} more")
    return "\n".join([head, *kept, *([""] + tail if tail else [])])


def summary_text(ctx: "menu.MenuContext", items: Sequence[Mapping[str, Any]], *,
                 limit: int = TEXT_LIMIT, note: str | None = None, ask: str | None = None) -> str:
    lines, total = describe(ctx.settings, ctx.tenant_id, items, menu._currency(ctx))  # noqa: SLF001
    tail = [total] if total else []
    if ((ctx.document or {}).get("configuration") or {}).get("tax_rate"):
        tail.append("Tax is added on your quotation.")
    if ask:
        tail += ["", ask]
    head = (f"{note}\n\n" if note else "") + "Your quotation request so far:"
    return _fit(head, lines, tail, limit)


def _with_line(reply: "menu.MenuReply", line: str | None) -> "menu.MenuReply":
    if not line:
        return reply
    body = f"{line}\n\n{reply.body}"[:1024] if reply.body else reply.body
    return dataclasses.replace(reply, text=f"{line}\n\n{reply.text}", body=body)


def _browse_reply(ctx: "menu.MenuContext", line: str | None, *, now: float | None) -> "menu.MenuReply":
    return _with_line(menu._browse(ctx, now=now), line)  # noqa: SLF001


def summary_reply(ctx: "menu.MenuContext", *, now: float | None = None,
                  note: str | None = None) -> "menu.MenuReply":
    """The request so far with Add another item / Get quotation / Change list.
    An empty request goes back to browsing."""
    items, _name = _open_items(ctx)
    if not items:
        return _browse_reply(ctx, note or "Your list is empty. Pick a category to start.", now=now)
    text = summary_text(ctx, items, note=note)
    body = summary_text(ctx, items, limit=BODY_LIMIT, note=note,
                        ask="What would you like to do next?")
    return menu._buttons(  # noqa: SLF001
        f"{text}\n\nTap Get quotation when you're ready (or reply \"quotation\").",
        [
            {"id": menu.make_action("qadd", now=now), "title": "Add another item"},
            {"id": menu.make_action("qget", now=now), "title": "Get quotation"},
            {"id": menu.make_action("qchg", now=now), "title": "Change list"},
        ],
        header="Your quotation",
        body=body,
    )


def quantity_reply(ctx: "menu.MenuContext", product: Mapping[str, Any],
                   variant: Mapping[str, Any], *, now: float | None = None,
                   note: str | None = None) -> "menu.MenuReply":
    """"How many would you like?": 1, 2, 3, 4, 5, 6, 10, Another number, Other options, Talk to
    staff (the ten-row WhatsApp limit). Each quantity carries the exact option."""
    product_name = str(product.get("name") or "Product")
    option_name = str(variant.get("name") or "Option")
    chosen = f"{product_name} – {option_name}\n{menu._option_line(ctx, variant)}"  # noqa: SLF001
    variant_id = str(variant["id"])
    rows = [{"id": menu.make_action("qty", f"{n}-{variant_id}", now=now), "title": str(n),
             "description": ""} for n in QUANTITY_CHOICES]
    rows.append({"id": menu.make_action("qmore", variant_id, now=now),
                 "title": "Another number", "description": "Type how many"})
    rows.append({"id": menu.make_action("prod", str(product["id"]), now=now),
                 "title": "Other options", "description": ""})
    rows.append({"id": menu.make_action("staff", now=now), "title": "Talk to staff",
                 "description": ""})
    question = f"You chose:\n{chosen}\n\nHow many would you like?"
    if note:
        question = f"{note}\n\n{question}"
    return menu._list(  # noqa: SLF001
        f"{question}\nTap a number, or reply with how many (for example 2).",
        [{"title": "How many?", "rows": rows}],
        header=product_name[:60],
        body=question[:1024],
        footer="Reply MENU for the main menu",
        button_text="How many?",
    )


def ask_quantity_reply(ctx: "menu.MenuContext", item: Mapping[str, Any], *,
                       now: float | None = None) -> "menu.MenuReply | None":
    """The quantity list for an item on the request, by name, from the live catalogue; None
    when that option can no longer be sold."""
    variant_id = str(item.get("variant_id") or "")
    if not variant_id:
        return None
    product, variant, refusal = menu._find_option(ctx, variant_id)  # noqa: SLF001
    if product is None or variant is None or refusal is not None:
        return None
    if str(variant.get("availability") or "") == "OUT_OF_STOCK":
        return None
    return quantity_reply(ctx, product, variant, now=now,
                          note=f"How many {item.get('product_name')} would you like?")


def change_reply(ctx: "menu.MenuContext", *, now: float | None = None,
                 note: str | None = None) -> "menu.MenuReply":
    """"Change list": one row per item (tap to remove it), Start again, Keep my list."""
    items, _name = _open_items(ctx)
    if not items:
        return _browse_reply(ctx, note or "Your list is empty. Pick a category to start.", now=now)
    rows = []
    for index, item in enumerate(items[:MAX_REMOVE_ROWS]):
        token = menu.index_token(index, str(item.get("variant_id") or _item_label(item)))
        quantity = item.get("quantity")
        rows.append({
            "id": menu.make_action("qrm", token, now=now),
            "title": menu._short(f"Remove {item.get('product_name')}", menu.MAX_ROW_TITLE),  # noqa: SLF001
            "description": menu._short(  # noqa: SLF001
                (f"{quantity} x " if quantity else "") + _item_label(item),
                menu.MAX_ROW_DESCRIPTION),
        })
    rows.append({"id": menu.make_action("qnew", now=now), "title": "Start again",
                 "description": "Clear the whole list"})
    rows.append({"id": menu.make_action("qadd", now=now), "title": "Add another item",
                 "description": ""})
    body = "Tap an item to remove it."
    if len(items) > MAX_REMOVE_ROWS:
        body += f" Showing the first {MAX_REMOVE_ROWS} of {len(items)}; remove some to see more."
    if note:
        body = f"{note}\n\n{body}"
    text = f"{body}\n" + "\n".join(f"- {_item_label(i)}" for i in items[:MAX_REMOVE_ROWS])
    return menu._list(  # noqa: SLF001
        text, [{"title": "Your list", "rows": rows}],
        header="Change list", body=body[:1024], footer="Reply MENU for the main menu",
        button_text="Items",
    )


def _category_token(ctx: "menu.MenuContext", item: Mapping[str, Any] | None) -> str | None:
    """The category token (as ``menu._category`` builds it) of the item's product, from the live
    catalogue; None when it cannot be found."""
    if not item:
        return None
    products = menu._catalogue(ctx)  # noqa: SLF001
    if products is None:
        return None
    active = menu._active_products(products)  # noqa: SLF001
    categories = sorted({str(p.get("category") or "").strip() for p in active
                         if str(p.get("category") or "").strip()}, key=str.lower)
    variant_id = str(item.get("variant_id") or "")
    for product in active:
        owns = any(str(v.get("id")) == variant_id for v in product.get("variants") or []) \
            if variant_id else _norm(product.get("name")) == _norm(item.get("product_name"))
        if not owns:
            continue
        category = str(product.get("category") or "").strip()
        if not category:
            return menu.OTHER_CATEGORY
        return menu.index_token(categories.index(category), category)
    return None


def add_another_reply(ctx: "menu.MenuContext", *, now: float | None = None) -> "menu.MenuReply":
    items, _name = _open_items(ctx)
    if len(items) >= MAX_ITEMS:
        return _full_reply(ctx, now=now)
    recent = next((i for i in items if i.get("recent")), items[-1] if items else None)
    token = _category_token(ctx, recent)
    if token is None:
        plain = menu._browse(ctx, now=now)  # noqa: SLF001
    else:
        plain = menu._category(ctx, token, now=now, back=True)  # noqa: SLF001
    # T1097: with a quotation Flow screen, "Add another item" opens the Flow (the reopened
    # category is sent if the Flow message cannot be).
    config = menu.quote_flow_config(ctx)
    if config is not None and can_quote(ctx):
        return menu._flow_reply(config, config.quote_screen, plain)  # noqa: SLF001
    return plain


def _full_reply(ctx: "menu.MenuContext", *, now: float | None = None) -> "menu.MenuReply":
    items, _name = _open_items(ctx)
    text = (f"Your list already has {MAX_ITEMS} items, the most one quotation can hold. "
            "Tap Get quotation to finish, or Change list to remove something.")
    return menu._buttons(  # noqa: SLF001
        text,
        [{"id": menu.make_action("qget", now=now), "title": "Get quotation"},
         {"id": menu.make_action("qchg", now=now), "title": "Change list"},
         {"id": menu.make_action("staff", now=now), "title": "Talk to staff"}],
        header="Your quotation",
    ) if items else menu._browse(ctx, now=now)  # noqa: SLF001


def render_for_flow(ctx: "menu.MenuContext", details: Mapping[str, Any], *,
                    now: float | None = None) -> "menu.MenuReply | None":
    """The screen ``quotation_flow`` asked for (``details["screen"]``): the list so far, the
    quantity list for one item, or the change list. None when it cannot be built."""
    screen = details.get("screen")
    note = details.get("note")
    if screen == "qty":
        items, _name = _open_items(ctx)
        index = details.get("index")
        if isinstance(index, int) and 0 <= index < len(items):
            reply = ask_quantity_reply(ctx, items[index], now=now)
            if reply is not None:
                return reply
            gone = remove_index(ctx, index)
            if gone is not None:
                return summary_reply(ctx, now=now, note=(
                    f"Sorry, {gone.get('product_name')} can't be quoted right now, so I "
                    "took it off your list."))
        return summary_reply(ctx, now=now, note=note)
    if screen == "change":
        return change_reply(ctx, now=now, note=note)
    return summary_reply(ctx, now=now, note=note)


# ---------------------------------------------------------------------------
# Taps
# ---------------------------------------------------------------------------

def handle(ctx: "menu.MenuContext", step: str, arg: str | None, *,
           now: float | None = None) -> "menu.MenuReply | None":
    """Route one of this module's taps. Never trusts the id: the option is re-read from the
    live catalogue, and a request that no longer exists is said so, never recreated."""
    if not can_quote(ctx):
        main = menu._render_step(ctx, menu.Selection("main", None), now=now)  # noqa: SLF001
        return _with_line(main, "That isn't available right now.") if main else None
    try:
        if step == "qty":
            return _qty(ctx, arg, now=now)
        if step == "qmore":
            return _qmore(ctx, arg, now=now)
        if step == "qadd":
            return add_another_reply(ctx, now=now)
        if step == "qchg":
            return change_reply(ctx, now=now)
        if step == "qrm":
            return _qrm(ctx, arg, now=now)
        if step == "qnew":
            close(ctx)
            return _browse_reply(ctx, "I've cleared your list. Pick a category to start again.",
                                 now=now)
        if step == "qget":
            # The webhook runs "Get quotation" through the quotation flow; this only answers
            # when it was not (nothing open to quote).
            items, _name = _open_items(ctx)
            if not items:
                return _browse_reply(
                    ctx, "There's nothing on your list to quote right now. A quotation we "
                         "already sent is in this chat. Pick a category to start a new one.",
                    now=now)
            return summary_reply(ctx, now=now, note='Reply "quotation" to get it.')
    except Exception:  # noqa: BLE001 - a storage failure must not look like success
        logger.exception("Quotation tap failed tenant=%s step=%s", ctx.tenant_id, step)
        return menu._buttons(  # noqa: SLF001
            "I couldn't update your list just now. Please try again, or tap Talk to staff.",
            [{"id": menu.make_action("staff", now=now), "title": "Talk to staff"},
             {"id": menu.make_action("main", now=now), "title": "Main menu"}],
            header="Your quotation",
        )
    return None


def _gone(ctx: "menu.MenuContext", variant_id: str, line: str, *,
          now: float | None) -> "menu.MenuReply":
    """The option cannot be sold any more: take it off the request, say so, show the rest."""
    items, _name = _open_items(ctx)
    index = _find(items, variant_id)
    if index is not None:
        remove_index(ctx, index)
    return summary_reply(ctx, now=now, note=line)


def _qty(ctx: "menu.MenuContext", arg: str | None, *, now: float | None) -> "menu.MenuReply":
    match = _QTY_ARG_RE.fullmatch(arg or "")
    if not match or int(match.group(1)) not in QUANTITY_CHOICES:
        return menu._text("That option is no longer available. Reply MENU to start again.")  # noqa: SLF001
    quantity, variant_id = int(match.group(1)), match.group(2)
    product, variant, refusal = menu._find_option(ctx, variant_id)  # noqa: SLF001
    if product is None or variant is None:
        return _gone(ctx, variant_id, "That option is no longer available, so I took it off "
                     "your list.", now=now)
    if str(variant.get("availability") or "") == "OUT_OF_STOCK":
        told = menu._part_unavailable(ctx, product, variant, quantity)  # noqa: SLF001 - T1099
        return _gone(ctx, variant_id, f"{told} I took it off your list." if told else (
            f"Sorry, {product.get('name')} – {variant.get('name')} is "
            "out of stock right now, so I took it off your list."), now=now)
    more = menu._part_unavailable(ctx, product, variant, quantity)  # noqa: SLF001 - T1099
    if more is not None:  # more than the stock: the team is told, the rest of the list stays
        return _gone(ctx, variant_id, f"{more} I took it off your list.", now=now)
    if not set_quantity(ctx, variant_id, quantity):
        return _browse_reply(ctx, "That list has changed. Please choose the product again.",
                             now=now)
    return summary_reply(ctx, now=now)


def _qmore(ctx: "menu.MenuContext", arg: str | None, *, now: float | None) -> "menu.MenuReply":
    product, variant, refusal = menu._find_option(ctx, arg)  # noqa: SLF001
    if product is None or variant is None:
        if arg:
            return _gone(ctx, arg, "That option is no longer available, so I took it off "
                         "your list.", now=now)
        return refusal  # type: ignore[return-value]
    if str(variant.get("availability") or "") == "OUT_OF_STOCK":
        return _gone(ctx, str(variant["id"]), f"Sorry, {product.get('name')} – "
                     f"{variant.get('name')} is out of stock right now, so I took it off "
                     "your list.", now=now)
    if not ask_for(ctx, str(variant["id"])):
        return _browse_reply(ctx, "That list has changed. Please choose the product again.",
                             now=now)
    text = (f"{product.get('name')} – {variant.get('name')}\n\nType how many you would like, "
            "for example 12.")
    return menu._buttons(  # noqa: SLF001
        text,
        [{"id": menu.make_action("prod", str(product["id"]), now=now), "title": "Other options"},
         {"id": menu.make_action("staff", now=now), "title": "Talk to staff"},
         {"id": menu.make_action("main", now=now), "title": "Main menu"}],
        header=str(product.get("name") or "Product")[:60],
    )


def _qrm(ctx: "menu.MenuContext", arg: str | None, *, now: float | None) -> "menu.MenuReply":
    items, _name = _open_items(ctx)
    index, digest = menu.split_index_token(arg)
    if not 0 <= index < len(items) or (
            digest and menu.index_token(index, str(items[index].get("variant_id")
                                                   or _item_label(items[index])))
            != f"{index}-{digest}"):
        # Stale (the list changed since the screen was sent): show the list as it is now.
        return change_reply(ctx, now=now, note="Your list has changed. Tap the item to remove.")
    removed = remove_index(ctx, index)
    label = _item_label(removed or {})
    if not _open_items(ctx)[0]:
        return _browse_reply(ctx, f"Removed {label}. Your list is empty, so pick a category "
                                  "to start again.", now=now)
    return summary_reply(ctx, now=now, note=f"Removed {label}.")


# ---------------------------------------------------------------------------
# T1097: several parts from one Flow form
# ---------------------------------------------------------------------------

def _flow_note(problems: list[str]) -> str:
    """One short note naming the lines that could not be used (within the body limit)."""
    note = "I couldn't add: " + "; ".join(problems) + "."
    return note if len(note) <= 300 else note[:297] + "..."


def flow_list(ctx: "menu.MenuContext", response: "menu.FlowResponse", *,
              now: float | None = None) -> "menu.MenuReply":
    """A ``quote_list`` Flow completion: every usable, in-stock part goes on the open request in
    ONE save, then the list with its three buttons is shown. Nothing is issued here.

    The form is untrusted: a code is matched exactly (case-insensitive) to one active option
    of THIS tenant's live catalogue, and the name, price and stock come from that catalogue only.
    A part with a missing or invalid quantity stays on the list and is asked for with the usual
    quantity list.
    """
    if not can_quote(ctx):
        return menu._request_quote(ctx)  # noqa: SLF001 - says why quotations are unavailable
    dead_end = [
        {"id": menu.make_action("browse", now=now), "title": "Browse products"},
        {"id": menu.make_action("staff", now=now), "title": "Talk to staff"},
        {"id": menu.make_action("main", now=now), "title": "Main menu"},
    ]
    if not response.parts:
        return menu._buttons(  # noqa: SLF001
            "I couldn't read any parts from your form, so I haven't changed your list. You can "
            "browse our products or talk to our team.", dead_end, header="Your quotation")
    try:
        products = menu._catalogue(ctx)  # noqa: SLF001 - tenant-scoped live catalogue
        if products is None:
            raise RuntimeError("catalogue unreadable")
        by_code: dict[str, list[tuple[Mapping[str, Any], Mapping[str, Any]]]] = {}
        for product in menu._active_products(products):  # noqa: SLF001
            for variant in menu._active_variants(product):  # noqa: SLF001
                for key in {str(variant.get(k) or "").strip().casefold() for k in ("code", "sku")}:
                    if key:
                        by_code.setdefault(key, []).append((product, variant))
        usable: list[tuple[Mapping[str, Any], Mapping[str, Any], int | None]] = []
        problems: list[str] = []
        unavailable: list[part_alert.Part] = []   # T1099: parts the team must hear about
        for code, raw_quantity in response.parts:
            found = {str(v.get("id")): (p, v) for p, v in by_code.get(code.casefold(), [])}
            if len(found) != 1:
                if not found:
                    unavailable.append(part_alert.Part(label=code[:60], kind=part_alert.NOT_FOUND))
                else:
                    problems.append(f"{code[:30]} (no longer listed)")
                continue
            product, variant = next(iter(found.values()))
            label = f"{product.get('name')} – {variant.get('name')}"
            quantity = menu._flow_quantity(raw_quantity)  # noqa: SLF001
            problem = menu._flow_stock_problem(dict(variant), quantity, label)  # noqa: SLF001
            if problem:
                unavailable.append(part_alert.part_for(
                    dict(product), dict(variant), quantity,
                    part_alert.OUT_OF_STOCK if 'out of stock' in problem
                    else part_alert.MORE_THAN_STOCK))
                continue
            usable.append((product, variant, quantity))
        # ONE request and ONE alert for every unavailable part of this form; the rest of the
        # list is built as usual and Samma is not silenced.
        told = (part_alert.report(ctx, unavailable, note=(response.fields.get("details") or None)).text
                if unavailable else None)
        if not usable:
            return menu._buttons(  # noqa: SLF001
                (f"{told} " if told else (f"{_flow_note(problems)} " if problems else ""))
                + (f"{_flow_note(problems)} " if told and problems else "")
                + "None of the parts on your form could be added, so I "
                "haven't changed your list.", dead_end, header="Your quotation")
        saas_quotations.start_brief(ctx.settings, ctx.tenant_id, _conversation_id(ctx), ctx.wa_id)
        items, name = _open_items(ctx)
        asked: dict[str, Any] | None = None
        changed = False   # T1100: was any submitted line added or updated?
        for product, variant, quantity in usable:
            variant_id = str(variant.get("id"))
            product_name = str(product.get("name") or "Product")[:200]
            option_name = str(variant.get("name") or "Option")[:100]
            index = _find(items, variant_id, product_name, option_name)
            if index is None:
                if len(items) >= MAX_ITEMS:
                    problems.append(f"{product_name} – {option_name} (the list is full)")
                    continue
                items.append({"product_name": product_name, "variant": option_name,
                              "weight_kg": None, "quantity": None})
                index = len(items) - 1
            changed = True
            items[index].update({"menu": True, "variant_id": variant_id})
            if quantity is not None:
                items[index]["quantity"] = quantity
            if not items[index].get("quantity") and asked is None:
                asked = items[index]
        if not changed:
            # T1100: the list is full and every part is new: nothing is saved, as when no part
            # is usable. The team alert (if any) was already sent once above.
            return menu._buttons(  # noqa: SLF001
                (f"{told} " if told else "") + f"{_flow_note(problems)} "
                f"Your list is full ({MAX_ITEMS} items), so none of the parts on your form could "
                "be added and I haven't changed your list.", dead_end, header="Your quotation")
        for item in items:
            item.pop("asked", None)
            item.pop("recent", None)
        if asked is not None:
            asked["asked"] = True
        else:
            for item in reversed(items):
                if item.get("variant_id") in {str(v.get("id")) for _p, v, _q in usable}:
                    item["recent"] = True
                    break
        details = response.fields.get("details")
        _save(ctx, items, name,
              notes_override=details[:menu.FLOW_LIST_NOTE_LIMIT] if details else None)
        note = " ".join(part for part in (
            told, _flow_note(problems) if problems else None,
            f"Your note was shortened to its first {menu.FLOW_LIST_NOTE_LIMIT} characters."
            if response.note_cut else None) if part) or None
        if asked is not None:
            reply = ask_quantity_reply(ctx, asked, now=now)
            if reply is not None:
                return _with_line(reply, note)
        return summary_reply(ctx, now=now, note=note)
    except Exception:  # noqa: BLE001 - a storage failure must not look like success
        logger.exception("Flow quotation list failed tenant=%s", ctx.tenant_id)
        return menu._buttons(  # noqa: SLF001
            "I couldn't update your list just now. Please try again, or tap Talk to staff.",
            [{"id": menu.make_action("staff", now=now), "title": "Talk to staff"},
             {"id": menu.make_action("main", now=now), "title": "Main menu"}],
            header="Your quotation",
        )
