"""T1093: ask with a tap-to-choose list when a product request is missing a detail.

A customer who names a part but leaves out one detail ("Headlamp toyota axio 2013": which side?)
used to be handed to staff with "we will confirm whether we can make it", although the catalogue
lists the product. Now, when the AI is about to record a product handover (reason
``unlisted_product`` or ``unavailable_variant``) from an ordinary customer message, this module first
reads the customer's own words against the tenant's active catalogue (``catalogue_match``, no model
involved) and answers with the choices instead:

* one product, several options  -> that product's option list ("Which one do you need?");
* two to nine products          -> a list of those products ("Which part do you need?");
* more than nine                -> one short question for the missing detail;
* a year no option covers       -> says so, names the ranges that exist, offers the team;
* one product and one option    -> no handover: the AI is told the option and its price and answers;
* nothing fits (another car, "unicorn"), or anything else -> the handover is recorded exactly as
  before.

A message the AI can answer without a handover is never touched, and nothing is stored in a new
table. The question is recorded on the outbound message row (``payload.catalogue_ask``: the
customer's words, what was asked, the numbered choices), which is how the next message knows an
answer is awaited, remembers what was already said, and asks at most once: a further handover that
still does not settle the request becomes one handover with everything known.

The list is a WhatsApp list only when the tenant has the menu enabled; otherwise the same choices go
as numbered text and a bare number picks one. Tapping goes through the menu's own steps
(``prod`` -> ``opt`` -> quantity -> quotation); this module never chooses for the customer.
"""

from __future__ import annotations

import dataclasses
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable

from saas.tenant_context import tenant_transaction

from . import catalogue_match as match
from . import menu as menu_service

logger = logging.getLogger("platform_admin.catalogue_ask")

#: Key of ``messages.payload`` that marks an outbound question of this feature.
PAYLOAD_KEY = "catalogue_ask"
#: How long a question stays open for an answer.
OPEN_HOURS = 2
#: Longer messages are conversations, not product requests.
MAX_TEXT = 240
#: A message with more words than this that names nothing in the catalogue is not an answer to us.
MAX_ANSWER_WORDS = 8
#: A reply this short that names nothing the catalogue knows counts as an unclear answer.
MAX_UNCLEAR_WORDS = 3

QUESTION_OPTIONS = "Which one do you need?"
QUESTION_PRODUCTS = "Which part do you need?"
QUESTION_MORE_OPTIONS = (
    "Which one do you need? Please tell me more, for example the year, the side or the size."
)
LIST_FOOTER = "Reply STAFF to talk to our team"


@dataclass
class Plan:
    """What the webhook should do with this message.

    ``action``: ``pass`` (not ours: carry on as before), ``reply`` (send ``reply``), ``choose``
    (the customer typed the number of a choice: continue with ``step``/``arg``), ``handover``
    (the second message still does not settle it), ``answer`` (one product and one option fit: no
    handover, the AI answers with it) or ``duplicate`` (a redelivery of the message we already
    asked about).
    """

    action: str = "pass"
    reply: "menu_service.MenuReply | None" = None
    #: Stored on the outbound row so the next message can continue.
    marker: dict[str, Any] | None = None
    step: str | None = None
    arg: str | None = None
    handover: dict[str, Any] | None = None
    #: ``answer``: what the model is told so it answers with the one matching option (no handover).
    answer: str = ""
    #: The product when the customer picked one by number and the menu is off (numbered text).
    product_id: str | None = None
    years: tuple[int, ...] = ()
    words: str = ""


PASS = Plan("pass")


# --------------------------------------------------------------------------- wording

def _join(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _price_text(ctx: "menu_service.MenuContext", variant: dict[str, Any]) -> str:
    return menu_service._option_line(ctx, variant)  # noqa: SLF001 - same wording as the menu


def _years_text(years: tuple[int, ...]) -> str:
    return _join([str(y) for y in years])


def _numbered(header: str, question: str, lines: list[str], *, menu_on: bool) -> str:
    out = [header, question, ""] if header else [question, ""]
    out += [f"{i}. {line}" for i, line in enumerate(lines, 1)]
    out += ["", "Reply with the number of your choice, or STAFF to talk to our team."]
    return "\n".join(out)


def options_reply(
    ctx: "menu_service.MenuContext", product: dict[str, Any], options: list[dict[str, Any]],
    *, menu_on: bool, now: float | None = None,
) -> tuple["menu_service.MenuReply", list[dict[str, Any]]]:
    """The option list of one product (only ``options``): a tap goes through ``menu._option``."""
    name = str(product.get("name") or "Product")
    rows, lines, choices = [], [], []
    for variant in options:
        label = str(variant.get("name") or "Option")
        price = _price_text(ctx, variant)
        title = menu_service._short(label, menu_service.MAX_ROW_TITLE)  # noqa: SLF001
        detail = price if title == label else f"{label} · {price}"
        rows.append({
            "id": menu_service.make_action("opt", str(variant["id"]), now=now),
            "title": title,
            "description": menu_service._short(detail, menu_service.MAX_ROW_DESCRIPTION),  # noqa: SLF001
        })
        lines.append(f"{label}: {price}")
        choices.append({"k": "opt", "id": str(variant["id"])})
    text = _numbered(name, QUESTION_OPTIONS, lines, menu_on=menu_on)
    if not menu_on:
        return menu_service.MenuReply(text=text), choices
    reply = menu_service._list(  # noqa: SLF001
        text, [{"title": "Options", "rows": rows}], header=name[:60], body=QUESTION_OPTIONS,
        footer=LIST_FOOTER, button_text="Choose")
    return reply, choices


def products_reply(
    ctx: "menu_service.MenuContext", products: list[dict[str, Any]], years: tuple[int, ...],
    *, menu_on: bool, now: float | None = None,
) -> tuple["menu_service.MenuReply", list[dict[str, Any]]]:
    """A list of the fitting products. With a year, a tap shows only the options covering it."""
    rows, lines, choices = [], [], []
    for product in products:
        name = str(product.get("name") or "Product")
        covering = [v for v in match.active_variants(product) if match.option_covers_year(v, years)]
        price = menu_service._price_summary(ctx, {"variants": covering})  # noqa: SLF001
        year = years[0] if years and match.has_year_ranges(product) else None
        arg = f"{product['id']}_{year}" if year else str(product["id"])
        title = menu_service._short(name, menu_service.MAX_ROW_TITLE)  # noqa: SLF001
        detail = price if title == name else f"{name} · {price}"
        rows.append({
            "id": menu_service.make_action("prod", arg, now=now),
            "title": title,
            "description": menu_service._short(detail, menu_service.MAX_ROW_DESCRIPTION),  # noqa: SLF001
        })
        lines.append(f"{name}: {price}")
        choices.append({"k": "prod", "id": str(product["id"]), "y": year})
    text = _numbered("", QUESTION_PRODUCTS, lines, menu_on=menu_on)
    if not menu_on:
        return menu_service.MenuReply(text=text), choices
    reply = menu_service._list(  # noqa: SLF001
        text, [{"title": "Matches", "rows": rows}], body=QUESTION_PRODUCTS, footer=LIST_FOOTER,
        button_text="Choose")
    return reply, choices


def detail_reply(decision: match.Decision) -> "menu_service.MenuReply":
    """One short question when too many things fit for a list."""
    if decision.products and len(decision.products) == 1:
        return menu_service.MenuReply(text=QUESTION_MORE_OPTIONS)
    text = "I have a few of those. Which model or type is it for?"
    if decision.examples:
        text += f" For example: {_join(list(decision.examples))}."
    return menu_service.MenuReply(text=text)


def year_gap_reply(
    decision: match.Decision, *, menu_on: bool, now: float | None = None
) -> "menu_service.MenuReply":
    """The year is not covered: say so, name the ranges that exist, offer the team."""
    name = (str(decision.products[0].get("name") or "") if len(decision.products) == 1
            else "those")
    ranges = _join(list(decision.ranges))
    years = _years_text(decision.years)
    head = (f"We have the {name} for {ranges}, but none of those covers {years}."
            if ranges else f"I can't find the {name} for {years}.")
    if menu_on:
        text = f"{head} Tap Talk to staff and our team will check for you."
        return menu_service._buttons(  # noqa: SLF001
            text, [{"id": menu_service.make_action("staff", now=now), "title": "Talk to staff"}])
    return menu_service.MenuReply(text=f"{head} Reply STAFF and our team will check for you.")


# --------------------------------------------------------------------------- state

@dataclass(frozen=True)
class Pending:
    """The question of this feature that is still waiting for an answer."""

    words: str
    kind: str
    n: int
    choices: tuple[dict[str, Any], ...]
    reply_to: str | None


def read_pending(settings: Any, tenant_id: str, conversation_id: str) -> Pending | None:
    """The newest outbound message of this conversation, when it is an open question of ours."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select m.payload, m.reply_to_provider_message_id, "
            f"m.created_at > now() - interval '{int(OPEN_HOURS)} hours' "
            "from public.messages m "
            "where m.tenant_id = app.current_tenant_id() and m.conversation_id = %s "
            "and m.direction = 'outbound' order by m.created_at desc limit 1",
            (conversation_id,),
        )
        row = cursor.fetchone()
    if not row or not row[2] or not isinstance(row[0], dict):
        return None
    ask = row[0].get(PAYLOAD_KEY)
    if not isinstance(ask, dict):
        return None
    choices = tuple(c for c in (ask.get("choices") or []) if isinstance(c, dict))
    return Pending(str(ask.get("words") or "")[:MAX_TEXT * 2], str(ask.get("kind") or ""),
                   int(ask.get("n") or 1), choices, row[1])


def marker(words: str, kind: str, n: int, choices: list[dict[str, Any]]) -> dict[str, Any]:
    return {PAYLOAD_KEY: {"words": words[:MAX_TEXT * 2], "kind": kind, "n": n, "choices": choices}}


# --------------------------------------------------------------------------- the plan

_NUMBER_RE = re.compile(r"^\s*(\d{1,2})\s*[.)]?\s*$")


def is_number_reply(text: str) -> bool:
    """A bare number: possibly the pick of a numbered choice (never a request on its own)."""
    return bool(_NUMBER_RE.match(str(text or "")))


def eligible(text: str) -> bool:
    """Cheap gate before any database read: a short message with letters or a lone number."""
    value = str(text or "").strip()
    if not value or len(value) > MAX_TEXT:
        return False
    return bool(re.search(r"[A-Za-z]", value)) or bool(_NUMBER_RE.match(value))


def _unclear_answer(text: str) -> bool:
    """A very short reply that is not a question: possibly an answer that settles nothing."""
    return "?" not in text and len(text.split()) <= MAX_UNCLEAR_WORDS


def _staff_note(decision: match.Decision, said: list[str]) -> dict[str, Any]:
    names = [str(p.get("name") or "") for p in decision.products][:5]
    note = "Asked the customer once; their answer still did not settle it."
    if decision.missing:
        note += f" Still needed: {decision.missing}."
    details: dict[str, Any] = {"notes": note}
    if names:
        details["matches"] = ", ".join(names)
    if decision.years:
        details["year"] = _years_text(decision.years)
    details["customer_said"] = " | ".join(s[:150] for s in said)[:400]
    return details


def plan(
    ctx: "menu_service.MenuContext", text: str, *, message_id: str, conversation_id: str,
    load_document: Callable[[], dict[str, Any]], now: float | None = None,
    followup_only: bool = False,
) -> Plan:
    """Decide what to do with one ordinary customer message (see the module docstring).

    ``followup_only`` is the pre-model call: it acts only when a question of ours is open AND the
    message continues that request (a typed detail or an unclear answer); a new request, and
    anything the AI should answer, passes untouched.

    The tenant's settings are read (through ``load_document``, into ``ctx.document``) only once the
    message is known to be ours, so ordinary chat never reads them.
    """
    text = str(text or "").strip()
    if not eligible(text):
        return PASS
    settings = ctx.settings

    def menu_on() -> bool:
        if not ctx.document:
            ctx.document = load_document()
        return menu_service.is_enabled(ctx.document)

    number = _NUMBER_RE.match(text)
    if number:
        pending = read_pending(settings, ctx.tenant_id, conversation_id)
        if pending is None or not pending.choices:
            return PASS
        if pending.reply_to and pending.reply_to == message_id:
            return Plan("duplicate")
        index = int(number.group(1))
        if not 1 <= index <= len(pending.choices):
            return PASS
        choice = pending.choices[index - 1]
        years = (int(choice["y"]),) if choice.get("y") else ()
        enabled = menu_on()
        if choice.get("k") == "prod" and not enabled:
            return Plan("choose", step="prod", arg=str(choice.get("id")), years=years,
                        product_id=str(choice.get("id")), words=pending.words)
        arg = str(choice.get("id")) + (f"_{years[0]}" if choice.get("k") == "prod" and years else "")
        return Plan("choose", step=str(choice.get("k")), arg=arg, years=years, words=pending.words)

    if match.is_excluded(text):
        return PASS
    early: Pending | None = None
    if followup_only:
        early = read_pending(settings, ctx.tenant_id, conversation_id)
        if early is None or not early.words:
            return PASS
    products = menu_service._catalogue(ctx)  # noqa: SLF001
    if products is None:
        return PASS
    alone = match.decide(text, products)
    # An answer to our question is short and may name nothing ("left", "2013"); anything else that
    # names nothing in the catalogue is not ours and costs no further read.
    if alone.kind == "none" and len(text.split()) > MAX_ANSWER_WORDS:
        return PASS

    pending = early if followup_only else read_pending(settings, ctx.tenant_id, conversation_id)
    if pending is not None and pending.reply_to and pending.reply_to == message_id:
        return Plan("duplicate")  # a redelivery of the message we already asked about
    continuing = False
    decision = alone
    combined = text
    if pending is not None and pending.words:
        combined = f"{pending.words} {text}"
        decision = match.decide(combined, products)
        continuing = decision.kind != "none"
        if (not continuing and alone.kind == "none" and _unclear_answer(text)
                and match.decide(pending.words, products).asks):
            # "dunno", "any": a short reply that adds nothing the catalogue knows is still an
            # unsettled request, not a new one.
            decision = match.decide(pending.words, products)
            combined = pending.words
            continuing = True
            pending = dataclasses.replace(pending, kind="unclear")
    if not continuing:
        if followup_only:
            return PASS  # a new request: the AI answers, and the gate decides if it needs a handover
        combined = text
        decision = alone

    if decision.kind == "year_gap":
        return Plan("reply", reply=year_gap_reply(decision, menu_on=menu_on(), now=now))
    if decision.kind == "single" and decision.options and decision.options[0].get("price") is not None:
        # The catalogue lists exactly this, with a price: the model answers with it, no handover.
        product, option = decision.products[0], decision.options[0]
        return Plan("answer", answer=(
            f"The catalogue lists {product.get('name')} - {option.get('name')} at "
            f"{menu_service._option_line(ctx, option)}. Answer the customer with this "  # noqa: SLF001
            "option and its price; it needs no staff."))
    if not decision.asks:
        return PASS  # nothing fits (or no price to quote): handed over as before

    if continuing:
        # Already asked once for this request and it is still not settled: one handover.
        said = [pending.words, text]
        names = [str(p.get("name") or "") for p in decision.products]
        request = (names[0] if len(names) == 1 else combined)[:200]
        menu_on()  # the handover wording names the business
        return Plan("handover", handover={
            "request": request, "reason": "unavailable_variant",
            "details": _staff_note(decision, said), "product": names[0] if len(names) == 1 else ""})

    n = (pending.n + 1) if continuing else 1
    enabled = menu_on()
    if decision.kind == "options":
        reply, choices = options_reply(ctx, decision.products[0], list(decision.options),
                                       menu_on=enabled, now=now)
    elif decision.kind == "products":
        reply, choices = products_reply(ctx, list(decision.products), decision.years,
                                        menu_on=enabled, now=now)
    else:
        reply, choices = detail_reply(decision), []
    return Plan("reply", reply=reply, marker=marker(combined, decision.kind, n, choices),
                words=combined)


def narrowed_options(
    ctx: "menu_service.MenuContext", product_id: str, years: tuple[int, ...]
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """The product and its options covering ``years`` (for a numbered pick of a product)."""
    products = menu_service._catalogue(ctx) or []  # noqa: SLF001
    product = next((p for p in match.active_products(products) if str(p.get("id")) == product_id),
                   None)
    if product is None:
        return None, []
    options = [v for v in match.active_variants(product) if match.option_covers_year(v, years)]
    return product, options


def as_text(reply: "menu_service.MenuReply") -> "menu_service.MenuReply":
    """The same reply as plain text (a tenant without the WhatsApp menu gets no list or buttons)."""
    return dataclasses.replace(reply, kind="text", buttons=(), sections=(), header=None,
                               footer=None, image_url=None, commerce=None, flow=None,
                               fallback=None)
