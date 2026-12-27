"""Deterministic WhatsApp quotation workflow (portal redesign Stage 3).

The model no longer runs quotations. The webhook calls ``run`` for an AI-active
conversation of a tenant that has opted in (``configuration.quotations.enabled``) when
the customer explicitly asks for a quotation, or while a recent request is still being
collected. ``run`` decides the next step and returns a ``FlowStep``; the webhook owns
every send (through the dispatch boundary, so Stage 2's pause still applies).

Steps:

1. Read the request with the catalogue matcher (``saas.quotation_intent``). Only when
   the wording names something the matcher cannot read does one strict JSON extraction
   call run, and its product names are accepted only if they are exact catalogue names.
2. Persist the request (``quotation_briefs``) and let ``evaluate_brief`` resolve it
   against the live catalogue. Anything missing -> ask ONE question. Anything unlisted
   or unavailable -> staff handover (the AI is not paused for product handovers).
3. When complete and a customer name is known, ``create_quotation_from_brief`` issues
   the quotation (catalogue prices, snapshot lines, idempotency key = the inbound
   WhatsApp message id), and the PDF is rendered from the snapshot and stored once.

Nothing here states a price that ``create_quotation`` did not compute.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from saas import interpretation
from saas import quotation_intent as intent
from saas import quotations as saas_quotations
from saas.catalogue import CatalogueService

from ..config import Settings
from . import quotations as quotation_service

logger = logging.getLogger(__name__)

UNAVAILABLE_TEXT = (
    "Sorry, I can't prepare a quotation right now. Please try again in a little while, "
    "or reply \"talk to a person\" and a member of our team will help."
)
NAME_QUESTION = "Thanks. What name should I put on the quotation?"
#: Wording that adds to the request rather than replacing ("actually add a Vanilla too").
#: A bare "and" is deliberately absent: "and" joining two products already yields two
#: matched items (no replacement is attempted), while "make it Vanilla and 2 kg" adds a
#: detail to the one replacement product [review R1-F1].
_ADDITION_RE = re.compile(r"\b(?:add|also|too|plus|as\s+well|another|extra)\b", re.I)


_CANCEL_RE = re.compile(
    r"\b(?:cancel|scrap|discard|forget|clear|delete|remove|start\s+over|futa|ghairi|sitisha)\b"
    r"[^.!?]{0,25}?\b(?:quotations?|quotes?|nukuu|quote\s+request)\b", re.I)
_CANCEL_OTHER_RE = re.compile(r"\b(?:booking|appointment|reservation|order|oda|miadi)\b", re.I)
_SWAHILI_RE = re.compile(r"\b(?:futa|ghairi|sitisha|nukuu|ondoa|toa)\b", re.I)
_REMOVE_RE = re.compile(
    r"^\s*(?:please\s+|pls\s+)?(?:(?:can|could|would)\s+you\s+(?:please\s+)?)?"
    r"(?:remove|delete|take\s+out|take\s+off|ondoa)\s+(?:the\s+|my\s+|a\s+|an\s+)?"
    r"(?P<what>.+?)\s*(?:\s+(?:please|pls)|\s+from\s+(?:the\s+|my\s+)?"
    r"(?:list|request|quotation|quote|order))?\s*[.!?]*\s*$", re.I)
_REMOVE_STOP = frozenset({"the", "my", "a", "an", "item", "items", "one", "from", "list",
                          "request", "quotation", "quote", "please", "pls"})


def is_cancel_request(text: str) -> bool:
    """"cancel the quotation" / "futa quotation": clears the OPEN quotation request. Words about
    a booking or an order never match (those cancellations are handled elsewhere)."""
    value = text or ""
    return (len(value) <= 80 and bool(_CANCEL_RE.search(value))
            and not _CANCEL_OTHER_RE.search(value))


def _tokens(value: Any) -> list[str]:
    return [w for w in saas_quotations._normalize_name(value).split()  # noqa: SLF001
            if w not in _REMOVE_STOP]


def _token_hit(wanted: str, have: str) -> bool:
    return wanted == have or (len(wanted) >= 4 and len(have) >= 4 and (
        wanted.startswith(have) or have.startswith(wanted)))


def remove_matches(text: str, items: Sequence[Mapping[str, Any]]) -> tuple[str, list[int]] | None:
    """For "remove the oil filter": ``(what they named, indexes of the matching items)``, or
    None when the message is not a removal. Words must all appear in the item's product or
    option name ("filter" matches "Oil filters"); an item is never guessed."""
    found = _REMOVE_RE.match(text or "")
    if not found or len(text) > 120:
        return None
    what = found.group("what").strip()
    wanted = _tokens(what)
    if not wanted:
        return None
    hits = []
    for index, item in enumerate(items):
        have = _tokens(f"{item.get('product_name') or ''} {item.get('variant') or ''}")
        if have and all(any(_token_hit(w, h) for h in have) for w in wanted):
            hits.append(index)
    return what, hits


def _item_name(item: Mapping[str, Any]) -> str:
    return str(item.get("product_name") or "that item")


@dataclass
class FlowStep:
    """What the webhook should do next.

    ``kind``:
      * ``ask`` -- send ``text`` (one question); nothing else happens.
      * ``quotation`` -- the quotation was issued; send the summary then the PDF.
      * ``staff`` -- record a product handover (``reason``/``request``) and send ``text``.
      * ``unavailable`` -- the catalogue or quotation store failed; send ``text``.
      * ``menu`` (T1094) -- show a menu screen (``details["screen"]``: ``summary`` the list so
        far with its three buttons, ``qty`` the quantity list for ``details["index"]``,
        ``change`` the change list). ``text`` is the plain version, sent when the tenant's menu
        is off.
    """

    kind: str
    text: str
    quotation: dict[str, Any] | None = None
    pdf: bytes | None = None
    reason: str | None = None
    request: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


def _variants_text(product: Mapping[str, Any]) -> str:
    options = []
    for variant in product.get("variants") or []:
        weight = saas_quotations._weight_of(variant)  # noqa: SLF001 - shared helper
        options.append(f"{weight} kg" if weight else str(variant.get("name")))
    if len(options) <= 1:
        return "".join(options)
    return ", ".join(options[:-1]) + " or " + options[-1]


def _join_or(options: Sequence[str]) -> str:
    if len(options) <= 1:
        return "".join(options)
    return ", ".join(options[:-1]) + " or " + options[-1]


def _numbered(options: Sequence[str]) -> str:
    """Options one per line ("1) 1 kg – Fondant"); the customer may answer with the number."""
    lines = [f"{n}) {option}" for n, option in enumerate(options, start=1)]
    return "\n" + "\n".join(lines) + "\nReply with the number or the name."


#: Room for the product list in the first question (Audit fix D10). WhatsApp allows 4096
#: characters per text; the list stops well short of that and says how many it left out.
_LISTING_BUDGET = 1500


def _product_listing(products: Sequence[Mapping[str, Any]]) -> str:
    """Every active product name (D10); the whole returned text is at most
    ``_LISTING_BUDGET`` characters, including its prefix and "and N more" suffix
    [review R1-F2]."""
    names = [str(p.get("name")) for p in products if p.get("name")]

    def render(count: int) -> str:
        rest = len(names) - count
        more = f" and {rest} more" if rest else ""
        return " We can quote for: " + ", ".join(names[:count]) + more + "."

    count = len(names)
    while count > 0 and len(render(count)) > _LISTING_BUDGET:
        count -= 1
    return render(count) if count else ""


def _question(evaluation: Mapping[str, Any], items: Sequence[Mapping[str, Any]],
              products: Sequence[Mapping[str, Any]]) -> str:
    """One deterministic question for the FIRST missing detail."""
    missing = list(evaluation.get("missing") or [])
    if not missing or missing == ["items"]:
        return ("Which product would you like a quotation for, and how many?"
                + _product_listing(products))
    first = missing[0]
    index = int(first.split("[", 1)[1].split("]", 1)[0]) - 1 if "[" in first else 0
    resolved = (evaluation.get("items") or [])[index] if index < len(
        evaluation.get("items") or []) else {}
    product = (resolved or {}).get("product")
    name = str((product or {}).get("name") or (items[index] if index < len(items) else {})
               .get("product_name") or "this item")
    if first.endswith(".product"):
        return str(evaluation.get("message") or f"Which product did you mean by {name}?")
    offered = list((resolved or {}).get("options") or [])
    if first.endswith(".weight_kg"):
        sizes = _join_or([f"{o} kg" if str(o).isdigit() else str(o) for o in offered])             if offered else _variants_text(product or {})
        return f"What size would you like for the {name}: {sizes}?"
    if first.endswith(".variant"):
        choices = _numbered(offered) if offered else _variants_text(product or {})
        return f"Which option of {name} would you like? {choices}" if offered             else f"Which option of {name} would you like: {choices}?"
    if first.endswith(".quantity"):
        return f"How many {name} would you like?"
    return str(evaluation.get("message") or "Could you tell me a little more?")


def _apply_loose(items: list[dict[str, Any]], evaluation: Mapping[str, Any] | None,
                 *, weight: int | None, quantity: int | None, each: bool) -> bool:
    """Apply a size/quantity written without a product name. True when applied."""
    if not items or (weight is None and quantity is None):
        return False
    missing = list((evaluation or {}).get("missing") or [])

    def _targets(field_name: str) -> list[dict[str, Any]]:
        if each:
            return items
        if field_name == "quantity":
            # T1094: a bare number answers the item the customer was last asked "how many" about
            # (the menu marks it ``asked``), never an earlier item that is still missing one.
            asked = [i for i in items if i.get("asked")]
            if len(asked) == 1:
                return asked
        for entry in missing:
            if entry.endswith("." + field_name) and "[" in entry:
                index = int(entry.split("[", 1)[1].split("]", 1)[0]) - 1
                if 0 <= index < len(items):
                    return [items[index]]
        # A correction ("make it 3kg") is unambiguous only with a single item.
        return items if len(items) == 1 else []

    applied = False
    if weight is not None:
        for item in _targets("weight_kg"):
            item["weight_kg"] = weight
            applied = True
    if quantity is not None:
        for item in _targets("quantity"):
            item["quantity"] = quantity
            item.pop("asked", None)  # T1094: answered
            applied = True
    return applied


def _pending(evaluation: Mapping[str, Any] | None) -> tuple[int, str] | None:
    """``(item index, field)`` of the question the customer was last asked, if any.

    ``_question`` always asks about the first missing detail, so that is the pending one.
    """
    missing = list((evaluation or {}).get("missing") or [])
    if not missing or "[" not in missing[0]:
        return None
    first = missing[0]
    try:
        index = int(first.split("[", 1)[1].split("]", 1)[0]) - 1
    except ValueError:
        return None
    return index, first.rsplit(".", 1)[-1]


def _answer_pending_option(items: list[dict[str, Any]], evaluation: Mapping[str, Any] | None,
                           number: int | None, text: str | None = None) -> bool:
    """Audit fix D3: a bare number (or an option name) answers a pending size/option question.

    After "What size would you like for the Black Forest: 1 kg, 2 kg or 3 kg?", the reply
    "1" means that size, not "change the quantity to 1". A number that equals one of the
    offered sizes selects it; otherwise a number within the list selects that position.

    After "Which option of Carrot Cake would you like? 1) 1 kg – Fondant 2) 1 kg – Whipping
    Cream", a number picks that position in the OFFERED list (never a size, which would ask
    the same question again), and a name that matches exactly one offered option picks it.
    """
    pending = _pending(evaluation)
    if pending is None:
        return False
    index, field_name = pending
    if field_name not in ("weight_kg", "variant") or not 0 <= index < len(items):
        return False
    resolved = list((evaluation or {}).get("items") or [])
    entry = (resolved[index] or {}) if index < len(resolved) else {}
    product = entry.get("product")
    variants = [v for v in (product or {}).get("variants") or [] if isinstance(v, dict)]
    if not variants:
        return False
    offered = [str(o) for o in entry.get("options") or []]
    item = items[index]

    if field_name == "variant" and offered:
        choice: str | None = None
        if number is not None and 1 <= number <= len(offered):
            choice = offered[number - 1]
        elif number is None and text:
            wanted = saas_quotations._normalize_name(text)  # noqa: SLF001
            words = set(wanted.split())
            hits = [o for o in offered
                    if wanted == saas_quotations._normalize_name(o)  # noqa: SLF001
                    or (words and words <= set(saas_quotations._normalize_name(o).split()))]  # noqa: SLF001
            if len(hits) == 1:
                choice = hits[0]
        if choice is None:
            return False
        item["variant"] = choice[:100]
        return True

    if number is None:
        return False
    if field_name == "weight_kg" and offered:
        # Only the sizes just offered count (review catalogue-impl-backend r3): after
        # "Fondant: 1 kg or 3 kg?", "2" means the 2nd choice (3 kg), never the product-wide
        # 2 kg that exists only as another option. The offered sizes already fit any chosen
        # option name, so that name is kept.
        if str(number) in offered:
            picked = str(number)
        elif 1 <= number <= len(offered):
            picked = offered[number - 1]
        else:
            return False
        if not picked.isdigit():
            return False
        item["weight_kg"] = int(picked)
        return True
    sizes = [saas_quotations._weight_of(v) for v in variants]  # noqa: SLF001
    if str(number) in sizes:
        item["weight_kg"] = number
        # Keep a chosen option name ("fondant") only if it still names an option of that size.
        if item.get("variant"):
            same_size = [v for v in variants
                         if saas_quotations._weight_of(v) == str(number)]  # noqa: SLF001
            if not saas_quotations._label_matches(  # noqa: SLF001
                    same_size, saas_quotations._normalize_name(item["variant"])):  # noqa: SLF001
                item["variant"] = None
        return True
    if 1 <= number <= len(offered or variants):
        if offered and field_name == "weight_kg":
            picked = offered[number - 1]
            if picked.isdigit():
                item["weight_kg"] = int(picked)
                return True
        size = sizes[number - 1]
        if size is not None and size.isdigit():
            item["weight_kg"] = int(size)
            item["variant"] = None
        else:
            item["weight_kg"] = None
            item["variant"] = str(variants[number - 1].get("name") or "")[:100] or None
        return item["weight_kg"] is not None or item["variant"] is not None
    return False


def _replace_single(items: list[dict[str, Any]], new: Mapping[str, Any]) -> bool:
    """Audit fix D2: "Actually make it Vanilla" replaces the one open item.

    Only when exactly one item is open and the customer names exactly one different
    product in correction wording. The quantity and size carry over unless the message
    states new ones; a chosen option does not (it belonged to the old product).
    """
    if len(items) != 1:
        return False
    old = items[0]
    if (saas_quotations._normalize_name(old.get("product_name"))  # noqa: SLF001
            == saas_quotations._normalize_name(new.get("product_name"))):  # noqa: SLF001
        return False
    items[0] = {
        "product_name": new.get("product_name"),
        "weight_kg": new.get("weight_kg") if new.get("weight_kg") is not None
        else old.get("weight_kg"),
        "quantity": new.get("quantity") if new.get("quantity") is not None
        else old.get("quantity"),
        "variant": new.get("variant"),
    }
    return True


def _missing_of(settings: Settings, tenant_id: str, items: list[dict[str, Any]]) -> list[str]:
    try:
        return list(saas_quotations.evaluate_brief(
            settings, tenant_id, {"items": items}).get("missing") or [])
    except saas_quotations.QuotationError:
        return []


def _plain_list(settings: Settings, tenant_id: str, items: list[dict[str, Any]],
                note: str = "") -> str:
    """The request so far as plain text (live catalogue prices); used when the menu is off."""
    from . import menu_quote  # noqa: PLC0415 - menu_quote imports the menu, not this module

    lines, total = menu_quote.describe(settings, tenant_id, items)
    return "\n".join([*([note, ""] if note else []), "Your quotation request so far:", *lines,
                      *([total] if total else []),
                      "", 'Reply "quotation" when you want it, or tell me what to change.'])


def _cancel(settings: Settings, tenant_id: str, conversation_id: str, customer_key: str,
            text: str, was_open: bool) -> FlowStep:
    """T1094: "cancel the quotation" / "futa quotation" clears the open request and confirms."""
    swahili = bool(_SWAHILI_RE.search(text))
    if not was_open:
        return FlowStep("ask", (
            "Huna ombi la quotation lililo wazi sasa. Andika MENU kuona orodha." if swahili else
            "You don't have an open quotation request right now. To change one we already "
            "sent, reply \"talk to a person\"."))
    try:
        saas_quotations.save_brief(settings, tenant_id, conversation_id, customer_key,
                                   {"items": []}, status="quoted", missing=[])
    except Exception as error:  # noqa: BLE001 - never claim it was cancelled
        logger.error("Quotation request cancel failed tenant=%s error=%s",
                     tenant_id, type(error).__name__)
        return FlowStep("unavailable", UNAVAILABLE_TEXT)
    return FlowStep("ask", (
        "Sawa, nimefuta ombi lako la quotation. Hakuna kilichotumwa. Andika MENU kuona orodha."
        if swahili else
        "Done, I've cancelled your quotation request. Nothing was sent. Reply MENU whenever "
        "you'd like to start again."))


def _remove(settings: Settings, tenant_id: str, conversation_id: str, customer_key: str,
            typed_name: Any, items: list[dict[str, Any]],
            removal: tuple[str, list[int]]) -> FlowStep:
    """T1094: "remove the oil filter" takes that one item off the open request."""
    what, hits = removal
    if len(hits) > 1:
        note = f"More than one item matches {what}. Tap the one to remove."
        return FlowStep("menu", _plain_list(settings, tenant_id, items, note),
                        details={"screen": "change", "note": note})
    removed = items.pop(hits[0])
    label = _item_name(removed)
    try:
        if items:
            saas_quotations.save_brief(
                settings, tenant_id, conversation_id, customer_key,
                {"items": items, **({"customer_name": typed_name} if typed_name else {})},
                status="collecting", missing=_missing_of(settings, tenant_id, items))
        else:
            saas_quotations.save_brief(settings, tenant_id, conversation_id, customer_key,
                                       {"items": []}, status="quoted", missing=[])
    except Exception as error:  # noqa: BLE001 - never claim it was removed
        logger.error("Quotation item removal failed tenant=%s error=%s",
                     tenant_id, type(error).__name__)
        return FlowStep("unavailable", UNAVAILABLE_TEXT)
    if not items:
        return FlowStep("ask", f"Removed {label}. Your list is now empty. Reply MENU to browse, "
                               "or tell me what you need.")
    note = f"Removed {label}."
    return FlowStep("menu", _plain_list(settings, tenant_id, items, note),
                    details={"screen": "summary", "note": note})


def _menu_quantity_index(items: Sequence[Mapping[str, Any]],
                         evaluation: Mapping[str, Any]) -> int | None:
    """Index of the tapped (menu) item whose quantity is the first thing missing, else None."""
    missing = list(evaluation.get("missing") or [])
    pending = _pending(evaluation)
    if not missing or pending is None or pending[1] != "quantity":
        return None
    index = pending[0]
    if 0 <= index < len(items) and items[index].get("menu") and items[index].get("variant_id"):
        return index
    return None


def _recent_items(settings: Settings, tenant_id: str,
                  conversation_id: str) -> list[dict[str, Any]]:
    """Items of this conversation's latest request if it was recent (Audit fix D4).

    Used only when the customer refers back to it ("3 such cakes") with no request open.
    """
    try:
        row = saas_quotations.load_brief(settings, tenant_id, conversation_id)
    except Exception as error:  # noqa: BLE001 - context is optional
        logger.info("Quotation request lookup failed tenant=%s error=%s",
                    tenant_id, type(error).__name__)
        return []
    if not row:
        return []
    updated = row.get("updated_at")
    if updated is not None:
        if updated < datetime.now(timezone.utc) - timedelta(
                hours=saas_quotations.BRIEF_MAX_AGE_HOURS):
            return []
    items = []
    for item in (row.get("brief") or {}).get("items") or []:
        if isinstance(item, dict) and item.get("product_name") and (
                item.get("weight_kg") is not None or item.get("variant")
                or item.get("quantity") is not None):
            items.append({"product_name": item.get("product_name"),
                          "weight_kg": item.get("weight_kg"),
                          "quantity": item.get("quantity"),
                          "variant": item.get("variant")})
    return items


def _merge(items: list[dict[str, Any]], found: Sequence[Mapping[str, Any]]) -> None:
    for new in found:
        target = next(
            (i for i in items
             if saas_quotations._normalize_name(i.get("product_name"))  # noqa: SLF001
             == saas_quotations._normalize_name(new.get("product_name"))),  # noqa: SLF001
            None,
        )
        if target is None:
            target = {"product_name": new.get("product_name"), "weight_kg": None,
                      "quantity": None, "variant": None}
            items.append(target)
        for key in ("weight_kg", "quantity", "variant"):
            if new.get(key) is not None:
                target[key] = new.get(key)


def _extract(provider: Any, text: str, products: Sequence[Mapping[str, Any]],
             open_items: Sequence[Mapping[str, Any]] = ()):
    """The single strict extraction call. None on any failure (then we ask).

    Audit fix D4: the request collected so far is given to the call, so a follow-up such
    as "just one" or "such cakes" can be read against it instead of in isolation.
    """
    if provider is None:
        return None
    import json  # noqa: PLC0415

    from saas.bot import BotResponseRequest  # noqa: PLC0415

    system = intent.extraction_prompt(products)
    if open_items:
        summary = [{k: i.get(k) for k in ("product_name", "weight_kg", "quantity", "variant")}
                   for i in open_items[:10]]
        system += (
            "\nOPEN REQUEST (already collected in this conversation; a follow-up message "
            "usually changes or completes it, and words such as 'one', 'such' or 'them' "
            "refer to it -- never put them in \"unlisted\"): "
            + json.dumps(summary, ensure_ascii=True)
        )
    try:
        raw = provider.generate(
            BotResponseRequest(
                system_prompt=system,
                history=(),
                customer_message=text[:1000],
                channel="whatsapp",
                safe_test_mode=False,
                messages=(
                    {"role": "system", "content": system},
                    {"role": "user", "content": text[:1000]},
                ),
            )
        )
    except Exception as error:  # noqa: BLE001 - extraction is optional
        logger.warning("Quotation extraction call failed error=%s", type(error).__name__)
        return None
    parsed = intent.parse_extraction(str(raw or ""), products)
    if parsed is None:
        logger.warning("Quotation extraction returned an invalid shape; asking instead")
    return parsed


#: How far back "the product just discussed" and a waiting question are still alive.
CONTEXT_MAX_MESSAGES = 6
CONTEXT_MAX_AGE = timedelta(minutes=30)
STATE_MAX_AGE = timedelta(minutes=30)


def _live_state(state: Any, now: datetime) -> dict[str, Any] | None:
    """A waiting state (``pending_confirm`` / ``pending_choice``) if it is still fresh."""
    if not isinstance(state, dict):
        return None
    try:
        asked = datetime.fromisoformat(str(state.get("asked_at")))
    except (TypeError, ValueError):
        return None
    if asked.tzinfo is None:
        asked = asked.replace(tzinfo=timezone.utc)
    if asked < now - STATE_MAX_AGE:
        return None
    return dict(state)


def _discussed_products(settings: Settings, tenant_id: str, conversation_id: str,
                        message_id: str, products: Sequence[Mapping[str, Any]],
                        now: datetime) -> list[str]:
    """Product names in the most recent CUSTOMER message of this conversation that names one.

    Looks at the last ``CONTEXT_MAX_MESSAGES`` messages no older than 30 minutes, newest
    first, never past a staff reply (a takeover starts a fresh context). Assistant text
    never chooses a product: it can list many. More than one name means the customer's own
    message fits several products. Empty when nothing was named or the read fails.
    """
    try:
        rows = saas_quotations.recent_conversation_messages(
            settings, tenant_id, conversation_id, limit=CONTEXT_MAX_MESSAGES + 2)
    except Exception as error:  # noqa: BLE001 - context is optional
        logger.info("Quotation context lookup failed tenant=%s error=%s",
                    tenant_id, type(error).__name__)
        return []
    rows = [r for r in rows if str(r.get("provider_message_id") or "") != str(message_id)]
    for row in rows[:CONTEXT_MAX_MESSAGES]:
        received = row.get("received_at")
        if received is not None and received < now - CONTEXT_MAX_AGE:
            break
        if row.get("sender_type") == "staff":
            break
        if row.get("sender_type") != "customer" or row.get("direction") != "inbound":
            continue
        found = intent.match_items(str(row.get("body_text") or ""), products)
        names: list[str] = []
        for entry in [*found.items, *found.partial]:
            if entry["product_name"] not in names:
                names.append(str(entry["product_name"]))
        for group in found.ambiguous:
            names.extend(n for n in group if n not in names)
        if names:
            return names
    return []


def _pick_choice(text: str, products: Sequence[Mapping[str, Any]], choice: Mapping[str, Any],
                 match: intent.MatchResult) -> tuple[str, int | None] | None:
    """The product picked from the offered list: its number or its (short) name."""
    options = [str(o) for o in choice.get("options") or []]
    number = interpretation.bare_number(text)
    if number is not None:
        return (options[number - 1], None) if 1 <= number <= len(options) else None
    offered = [p for p in products if str(p.get("name")) in options]
    named = intent.match_items(text, offered)
    hits = [(i["product_name"], i.get("quantity")) for i in [*named.items, *named.partial]]
    if len({name for name, _ in hits}) == 1:
        return str(hits[0][0]), hits[0][1]
    return None


def _stock_problem(evaluation: Mapping[str, Any]) -> str | None:
    """Same stock rules as issuing, applied before asking the customer to confirm."""
    for entry in evaluation.get("items") or []:
        variant, product = entry.get("variant") or {}, entry.get("product") or {}
        quantity = entry.get("quantity") or 0
        label = f"{product.get('name')}" + (
            f" ({variant.get('name')})" if len(product.get("variants") or []) > 1 else "")
        if variant.get("availability") == "OUT_OF_STOCK":
            return f"Sorry, {label} is out of stock right now."
        stock = variant.get("stock_quantity")
        if variant.get("availability") == "IN_STOCK" and stock is not None and quantity > stock:
            return f"Sorry, {label} has only {stock} in stock."
    return None


def _check_question(evaluation: Mapping[str, Any], currency: str) -> str:
    """"4 x H4 headlamp bulb at KES 650.00 each. Shall I prepare the quotation?"

    Names and prices are read from the catalogue (the resolved variant), never from the
    chat or the model.
    """
    lines = []
    for entry in evaluation.get("items") or []:
        variant, product = entry.get("variant") or {}, entry.get("product") or {}
        label = str(product.get("name")) + (
            f" ({variant.get('name')})" if len(product.get("variants") or []) > 1 else "")
        lines.append(f"{entry.get('quantity')} x {label} at {currency} "
                     f"{saas_quotations._money_text(variant.get('price'))} each")  # noqa: SLF001
    if len(lines) == 1:
        return f"{lines[0]}. Shall I prepare the quotation?"
    return "Here is what I have:\n" + "\n".join(f"- {line}" for line in lines) + (
        "\nShall I prepare the quotation?")


UNLISTED_GENERIC_TEXT = (
    "Thanks. I couldn't match that to our price list, so I've passed your request to our "
    "team. They will confirm the price with you here."
)


def _unlisted_reply(unlisted: Sequence[str]) -> str:
    """Staff handover wording. The item is named only when it is a short name (at most five
    words) that is not a request phrase; the customer's whole sentence is never repeated
    as if it were a product."""
    names = [u.strip() for u in unlisted if u and u.strip()]
    short = [n for n in names if len(n.split()) <= 5 and not intent.has_request_words(n)]
    if len(short) != len(names) or not short:
        return UNLISTED_GENERIC_TEXT
    named = ", ".join(short)
    return (f"Thanks. {named[:1].upper() + named[1:]} is not on our price list, so I've "
            "passed your request to our team. They will confirm the price with you here.")


def _find_part_live(stored: Mapping[str, Any]) -> bool:
    from . import single_order  # noqa: PLC0415

    return single_order.find_part_live(stored)


def applies(text: str, brief: Mapping[str, Any] | None) -> bool:
    """Should this message enter the quotation flow at all?"""
    return intent.is_quote_request(text) or brief is not None


def run(
    settings: Settings,
    *,
    tenant_id: str,
    conversation_id: str,
    customer_key: str,
    customer_name: str | None,
    message_id: str,
    text: str,
    provider: Any = None,
    brief: Mapping[str, Any] | None = None,
    flow_request: bool = False,
    find_part_ok: bool = True,
) -> FlowStep | None:
    """Advance the conversation's quotation request by one customer message.

    Returns None when the message is not about the request (the AI answers it and the
    request stays open). ``brief`` is the active request (``active_brief``), if any.

    ``flow_request`` (T1095): a WhatsApp Flow "Get my quotation" completion. The items were
    already validated against the live catalogue and saved in the request, so this is an
    explicit request to quote it: the same evaluation, question and issue steps run, but no
    text is read and nothing is extracted from free text.
    """
    explicit = flow_request or intent.is_quote_request(text)
    try:
        products = CatalogueService(tenant_id, settings.app_database_url).list_active_products()
    except Exception as error:  # noqa: BLE001 - never price without the catalogue
        logger.error("Quotation catalogue read failed tenant=%s error=%s",
                     tenant_id, type(error).__name__)
        return FlowStep("unavailable", UNAVAILABLE_TEXT)

    stored = dict((brief or {}).get("brief") or {})
    items: list[dict[str, Any]] = [dict(i) for i in stored.get("items") or []
                                   if isinstance(i, dict)]
    now = datetime.now(timezone.utc)
    # T1092: waiting states live inside the request document (no new column).
    #   pending_confirm: a product the customer did not name in full; waits for a yes.
    #   pending_choice:  several products fit; waits for the customer's pick.
    pending_confirm = _live_state(stored.get("pending_confirm"), now)
    pending_choice = _live_state(stored.get("pending_choice"), now)
    if stored.get("pending_confirm") and pending_confirm is None:
        # An old guess is never kept: drop the unconfirmed products with it.
        guessed = {str(n) for n in (stored["pending_confirm"] or {}).get("names") or []}
        items = [i for i in items if str(i.get("product_name")) not in guessed]
    if flow_request:
        # T1095: an unconfirmed guess from the chat is never quoted along with the Flow's
        # explicit choice; the customer can ask for it again.
        guessed = {str(n) for n in ((pending_confirm or {}).get("names") or [])}
        items = [i for i in items if str(i.get("product_name")) not in guessed]
        pending_confirm = pending_choice = None
    confirmed = False
    # A name the customer typed is kept on the request; a profile/record name is not.
    typed_name = stored.get("customer_name")
    awaiting_name = bool(brief) and (brief or {}).get("status") == "ready" and not (
        typed_name or customer_name)

    if is_cancel_request(text):
        return _cancel(settings, tenant_id, conversation_id, customer_key, text,
                       brief is not None)
    removal = remove_matches(text, items) if items else None
    if removal is not None and removal[1]:  # names nothing on the list: not for this flow
        return _remove(settings, tenant_id, conversation_id, customer_key, typed_name, items,
                       removal)

    previous = None
    if items:
        try:
            previous = saas_quotations.evaluate_brief(settings, tenant_id, {"items": items})
        except saas_quotations.QuotationError:
            previous = None

    match = intent.match_items(text, products)
    progressed = False

    # T1092: "no" to the check question, or to the question which product was meant.
    if (pending_confirm or pending_choice) and intent.is_no(text):
        items = [i for i in items if str(i.get("product_name")) not in {
            str(n) for n in (pending_confirm or {}).get("names") or []}]
        document = {"items": items, **({"customer_name": typed_name} if typed_name else {})}
        try:
            saas_quotations.save_brief(settings, tenant_id, conversation_id, customer_key,
                                       document, status="collecting",
                                       missing=["items"] if not items else [])
        except Exception as error:  # noqa: BLE001
            logger.error("Quotation request save failed tenant=%s error=%s",
                         tenant_id, type(error).__name__)
            return FlowStep("unavailable", UNAVAILABLE_TEXT)
        if items:
            return FlowStep("ask", "No problem. Anything else to change, or send \"quote "
                            "please\" when you'd like the quotation.")
        return FlowStep("ask", "No problem. " + _question({"missing": ["items"]}, [], products))

    # T1092: the customer's pick after "which one did you mean?" ("2", "H7 bulbs").
    if pending_choice:
        picked = _pick_choice(text, products, pending_choice, match)
        if picked is None and match.items:
            pending_choice = None  # the customer named another product in full instead
        if picked is not None:
            match.items = []
            # "2" picks the second option; it is not a quantity. A quantity written with
            # the pick ("H7, 6") wins over the one asked about before.
            by_number = interpretation.bare_number(text) is not None
            written = picked[1] if picked[1] is not None else (
                None if by_number else match.loose_quantity)
            quantity = written if written is not None else pending_choice.get("quantity")
            _merge(items, [{"product_name": picked[0], "weight_kg": None, "quantity": quantity}])
            pending_confirm = {"names": [picked[0]], "asked_at": now.isoformat()}
            pending_choice = None
            match.loose_quantity = None
            progressed = True
    if pending_confirm and not progressed and intent.is_yes(text):
        confirmed = True
        progressed = True
    # An ordinary question about some product while the check question is open ("do you
    # have H7 bulbs?") is not a change to the request: the AI answers, the request stays.
    if (pending_confirm and not explicit and not confirmed and not progressed
            and (match.items or match.partial or match.ambiguous)
            and not (interpretation.is_correction(text) or _ADDITION_RE.search(text))):
        return None

    # Audit fix D4: "I wanted a quotation of 3 such cakes" with no request open refers to
    # the request just quoted; start from its items instead of from nothing.
    if (not items and not match.items
            and interpretation.referential_quantity(text) is not None):
        items = _recent_items(settings, tenant_id, conversation_id)
        if items:
            try:
                previous = saas_quotations.evaluate_brief(settings, tenant_id,
                                                          {"items": items})
            except saas_quotations.QuotationError:
                previous = None

    # T1092: a product the customer named only partly ("H4 bulbs") is a guess until they say
    # yes; a short name that fits several products asks which one.
    guessed_names: list[str] = []
    ask_which: list[str] | None = None
    ask_which_quantity: int | None = None
    named_short_here = False
    if (explicit or pending_confirm) and not match.items and not confirmed and not progressed:
        if match.partial:
            guessed_names = [str(i["product_name"]) for i in match.partial]
            named_short_here = True
        elif match.ambiguous:
            ask_which = list(match.ambiguous[0])
            ask_which_quantity = match.ambiguous_quantity
            named_short_here = True
    if (not named_short_here and explicit and not items and not match.items
            and not pending_choice and not progressed
            and not intent.mentions_unknown_item(text)):
        # T1092: "nataka nne, nitumie quotation" names no product: use the one the customer
        # just talked about, if the conversation says exactly which.
        discussed = _discussed_products(settings, tenant_id, conversation_id, message_id,
                                        products, now)
        if len(discussed) == 1:
            guessed_names = list(discussed)
            match.partial = [{"product_name": discussed[0], "weight_kg": None,
                              "quantity": match.loose_quantity}]
            match.loose_quantity = None
        elif len(discussed) > 1:
            ask_which = list(discussed)
            ask_which_quantity = match.loose_quantity
            match.loose_quantity = None
    if guessed_names:
        if pending_confirm and not _ADDITION_RE.search(text):
            replaced = {str(n) for n in pending_confirm.get("names") or []}
            items = [i for i in items if str(i.get("product_name")) not in replaced]
            previous = None
        _merge(items, match.partial)
        kept_names = [str(n) for n in (pending_confirm or {}).get("names") or []
                      if _ADDITION_RE.search(text)]
        pending_confirm = {"names": [*kept_names, *(n for n in guessed_names
                                                    if n not in kept_names)],
                           "asked_at": now.isoformat()}
        match.loose_quantity = None
        progressed = True

    if awaiting_name and not match.has_details:
        typed = intent.looks_like_name(text, products)
        if typed:
            typed_name = typed
            progressed = True

    # Audit fix D3: a bare number answers the pending size/option question.
    if (not match.items and match.loose_weight_kg is None
            and _answer_pending_option(items, previous, interpretation.bare_number(text),
                                       text)):
        match.loose_quantity = None
        progressed = True

    if match.items:
        # Audit fix D2: a correction naming one new product replaces the open item.
        if not (len(match.items) == 1 and interpretation.is_correction(text)
                and not _ADDITION_RE.search(text)
                and _replace_single(items, match.items[0])):
            _merge(items, match.items)
        progressed = True
    if _apply_loose(items, previous, weight=match.loose_weight_kg,
                    quantity=match.loose_quantity, each=match.applies_to_each):
        progressed = True
    # Audit fix D4: "Just one" / "3 such cakes" changes the quantity of the one open item.
    if (not match.items and match.loose_quantity is None and len(items) == 1):
        referential = interpretation.referential_quantity(text)
        if referential is not None:
            items[0]["quantity"] = referential
            progressed = True

    unlisted: list[str] = []
    # Review follow-up F1: a message that names catalogue products AND something else
    # ("2 Black Forest and a unicorn cake") also gets the extraction call, so the unknown
    # part goes to staff instead of being silently dropped.
    leftover = intent.unmatched_parts(text, products) if match.items else []
    # A clause read as a short product name is asked about, not handed to staff.
    leftover = [part for part in leftover
                if not (lambda m: m.partial or m.ambiguous)(intent.match_items(part, products))]
    named_short = bool(guessed_names or ask_which or pending_choice or confirmed)
    if explicit and not flow_request and not named_short and (
            (not match.items and intent.mentions_unknown_item(text)) or leftover):
        extraction = _extract(provider, text, products, items)
        if extraction is not None:
            if extraction.items and not match.items:
                # The catalogue matcher already read matched products; its reading wins.
                _merge(items, extraction.items)
                progressed = True
            # Audit fix D4: a fragment of the message is never an unlisted product.
            unlisted = [u for u in extraction.unlisted if not intent.is_fragment(u)]
            if match.items:
                # F1: only names taken from the unmatched part of the message count.
                leftover_words = {w.lower() for part in leftover
                                  for w in re.findall(r"[A-Za-z]{3,}", part)}
                unlisted = [u for u in unlisted
                            if leftover_words & {w.lower() for w in
                                                 re.findall(r"[A-Za-z]{3,}", u)}]

    if not explicit and not progressed:
        # Not about the open request: let the AI answer; the request stays open.
        return None

    extra: dict[str, Any] = {}
    if pending_choice:
        extra["pending_choice"] = pending_choice
    if pending_confirm:
        extra["pending_confirm"] = pending_confirm

    if ask_which:
        # Several products fit: list them and wait for the pick. Nothing is guessed.
        choice = {"options": ask_which, "quantity": ask_which_quantity,
                  "asked_at": now.isoformat()}
        try:
            saas_quotations.save_brief(
                settings, tenant_id, conversation_id, customer_key,
                {"items": items, "pending_choice": choice,
                 **({"customer_name": typed_name} if typed_name else {})},
                status="collecting", missing=["choice"])
        except Exception as error:  # noqa: BLE001
            logger.error("Quotation request save failed tenant=%s error=%s",
                         tenant_id, type(error).__name__)
            return FlowStep("unavailable", UNAVAILABLE_TEXT)
        return FlowStep("ask", "Which one would you like a quotation for?"
                        + _numbered(ask_which))

    if unlisted:
        request = ", ".join(unlisted)[:200]
        # Audit fix D5: the valid part of the request stays open (resumable) while staff
        # handle the unlisted part; with nothing valid it is closed as before.
        resumable = bool(items)
        missing: list[str] = []
        pending: Mapping[str, Any] | None = None
        if resumable:
            try:
                pending = saas_quotations.evaluate_brief(settings, tenant_id, {"items": items})
                missing = list(pending.get("missing") or [])
            except saas_quotations.QuotationError:
                missing = ["items"]
        try:
            saas_quotations.save_brief(
                settings, tenant_id, conversation_id, customer_key,
                {"items": items if resumable else [{"product_name": u} for u in unlisted],
                 **({"customer_name": typed_name} if typed_name else {}),
                 **(extra if resumable else {})},
                status="collecting" if resumable else "handed_over", missing=missing,
            )
        except Exception as error:  # noqa: BLE001 - the handover itself still happens
            logger.error("Quotation request save failed tenant=%s error=%s",
                         tenant_id, type(error).__name__)
        text_out = _unlisted_reply(unlisted)
        if resumable:
            # F1/D5: say what is kept, and ask for whatever it still needs.
            kept = ", ".join(
                (f"{i['quantity']} x {i['product_name']}" if i.get("quantity")
                 else str(i.get("product_name")))
                for i in items[:10] if i.get("product_name"))
            text_out += f" I've kept the rest of your request ({kept})."
            if pending is not None and missing:
                text_out += " " + _question(pending, items, products)
            elif pending is not None:
                text_out += " Send \"quote please\" when you'd like its quotation."
        return FlowStep(
            "staff",
            text_out,
            reason="unlisted_product",
            request=f"Quotation request: {request}",
            details={"source": "quotation_flow", "items": items, "unlisted": unlisted},
        )

    try:
        evaluation = saas_quotations.evaluate_brief(settings, tenant_id, {"items": items})
    except saas_quotations.QuotationError as error:
        logger.error("Quotation evaluation failed tenant=%s error=%s", tenant_id, error)
        return FlowStep("unavailable", UNAVAILABLE_TEXT)

    name = typed_name or customer_name
    # T1103: a Find my part request (only set when the business uses "ends in Place order")
    # stays one until its reply is sent; only the customer asking for a quotation in words
    # takes it to the quotation path.
    # ``find_part_ok`` is False when the business no longer ends Find my part in an order (the
    # switch, place_order or sending was turned off meanwhile): the marker is then ignored and
    # dropped, and the request finishes on the quotation path exactly as before T1103.
    find_part = (find_part_ok and _find_part_live(stored)
                 and not intent.is_quote_request(text))
    document = {"items": items, **({"customer_name": typed_name} if typed_name else {}),
                # T1095: the Flow's "details" note stays on the request for the team.
                **({"notes": stored["notes"]} if stored.get("notes") else {}),
                **({"find_part": stored["find_part"]} if find_part else {}),
                **extra}
    if evaluation["needs_staff"]:
        request = ", ".join(str(i.get("product_name")) for i in items if i.get("product_name"))
        try:
            saas_quotations.save_brief(settings, tenant_id, conversation_id, customer_key,
                                       document, status="handed_over", missing=[])
        except Exception as error:  # noqa: BLE001
            logger.error("Quotation request save failed tenant=%s error=%s",
                         tenant_id, type(error).__name__)
        return FlowStep(
            "staff",
            f"Thanks. {evaluation.get('message') or 'Our team needs to price this request.'} "
            "I've passed it to our team and they will confirm the price with you here.",
            reason=evaluation.get("reason") or "custom_order",
            request=f"Quotation request: {request or text[:150]}",
            details={"source": "quotation_flow", "items": items},
        )

    # T1094: a tapped item with no quantity (the customer tapped "Get quotation" first) is asked
    # for by name, with the same quantity list as after a tap.
    ask_index = None if match.unreadable_size else _menu_quantity_index(items, evaluation)
    if ask_index is not None:
        for entry in items:
            entry.pop("asked", None)
        items[ask_index]["asked"] = True
    if evaluation["missing"] or match.unreadable_size:
        try:
            saas_quotations.save_brief(settings, tenant_id, conversation_id, customer_key,
                                       document, status="collecting",
                                       missing=evaluation["missing"] or ["size"])
        except Exception as error:  # noqa: BLE001
            logger.error("Quotation request save failed tenant=%s error=%s",
                         tenant_id, type(error).__name__)
            return FlowStep("unavailable", UNAVAILABLE_TEXT)
        if match.unreadable_size and not evaluation["missing"]:
            product = (evaluation["items"][0] or {}).get("product") or {}
            return FlowStep(
                "ask",
                f"We quote whole sizes only. Which size would you like for the "
                f"{product.get('name') or 'cake'}: {_variants_text(product)}?",
            )
        if ask_index is not None:
            return FlowStep("menu", _question(evaluation, items, products),
                            details={"screen": "qty", "index": ask_index})
        return FlowStep("ask", _question(evaluation, items, products))

    if pending_confirm and not confirmed:
        # T1092: never issue for a product the customer did not name in full without a yes.
        # The price shown is the catalogue's, read from the resolved variant.
        try:
            currency = saas_quotations.tenant_currency(settings, tenant_id)
        except Exception as error:  # noqa: BLE001
            logger.error("Quotation currency read failed tenant=%s error=%s",
                         tenant_id, type(error).__name__)
            return FlowStep("unavailable", UNAVAILABLE_TEXT)
        problem = _stock_problem(evaluation)
        if problem:
            guessed = {str(n) for n in pending_confirm.get("names") or []}
            kept = [i for i in items if str(i.get("product_name")) not in guessed]
            try:
                saas_quotations.save_brief(
                    settings, tenant_id, conversation_id, customer_key,
                    {"items": kept, **({"customer_name": typed_name} if typed_name else {})},
                    status="collecting", missing=["items"] if not kept else [])
            except Exception as error:  # noqa: BLE001
                logger.error("Quotation request save failed tenant=%s error=%s",
                             tenant_id, type(error).__name__)
                return FlowStep("unavailable", UNAVAILABLE_TEXT)
            return FlowStep("ask", problem + " Would you like a different product?")
        pending_confirm = {**pending_confirm, "asked_at": now.isoformat()}
        try:
            saas_quotations.save_brief(
                settings, tenant_id, conversation_id, customer_key,
                {**document, "pending_confirm": pending_confirm},
                status="collecting", missing=["confirm"])
        except Exception as error:  # noqa: BLE001
            logger.error("Quotation request save failed tenant=%s error=%s",
                         tenant_id, type(error).__name__)
            return FlowStep("unavailable", UNAVAILABLE_TEXT)
        return FlowStep("ask", _check_question(evaluation, currency))
    # Confirmed (or never a guess): the waiting state ends here.
    document.pop("pending_confirm", None)

    if find_part:
        # T1103: no name question, no quotation, no PDF: the webhook sends the order reply.
        try:
            saas_quotations.save_brief(settings, tenant_id, conversation_id, customer_key,
                                       document, status="ready", missing=[])
        except Exception as error:  # noqa: BLE001
            logger.error("Quotation request save failed tenant=%s error=%s",
                         tenant_id, type(error).__name__)
            return FlowStep("unavailable", UNAVAILABLE_TEXT)
        return FlowStep("single_order", "Thanks, I've noted your part.")

    # T1094: on the menu path nothing is quoted until the customer taps "Get quotation" or asks
    # for it in words; a typed number only completes the list, which is then shown.
    if not explicit and not awaiting_name and any(i.get("menu") for i in items):
        try:
            saas_quotations.save_brief(settings, tenant_id, conversation_id, customer_key,
                                       document, status="collecting", missing=[])
        except Exception as error:  # noqa: BLE001
            logger.error("Quotation request save failed tenant=%s error=%s",
                         tenant_id, type(error).__name__)
            return FlowStep("unavailable", UNAVAILABLE_TEXT)
        return FlowStep("menu", _plain_list(settings, tenant_id, items),
                        details={"screen": "summary"})

    if not name:
        try:
            saas_quotations.save_brief(settings, tenant_id, conversation_id, customer_key,
                                       document, status="ready", missing=[])
        except Exception as error:  # noqa: BLE001
            logger.error("Quotation request save failed tenant=%s error=%s",
                         tenant_id, type(error).__name__)
            return FlowStep("unavailable", UNAVAILABLE_TEXT)
        return FlowStep("ask", NAME_QUESTION)

    try:
        saas_quotations.save_brief(settings, tenant_id, conversation_id, customer_key,
                                   document, status="ready",
                                   missing=[])
        quotation = saas_quotations.create_quotation_from_brief(
            settings,
            tenant_id,
            conversation_id=conversation_id,
            customer_wa_id=customer_key,
            customer_name=name,
            message_id=message_id,
        )
    except saas_quotations.QuotationNeedsStaff as error:
        return FlowStep(
            "staff",
            f"Thanks. {error} I've passed it to our team and they will confirm the price "
            "with you here.",
            reason=error.reason,
            request=f"Quotation request: {text[:150]}",
            details={"source": "quotation_flow", "items": items},
        )
    except saas_quotations.QuotationConflictError:
        logger.error("Quotation idempotency conflict tenant=%s", tenant_id)
        return FlowStep("unavailable", UNAVAILABLE_TEXT)
    except saas_quotations.QuotationError as error:
        # A user-correctable catalogue problem (e.g. that size is out of stock). The
        # request stays open so the customer can change it.
        try:
            saas_quotations.save_brief(settings, tenant_id, conversation_id, customer_key,
                                       document, status="collecting", missing=["items"])
        except Exception:  # noqa: BLE001
            pass
        return FlowStep("ask", f"{error} Would you like a different size or product?")
    except Exception as error:  # noqa: BLE001
        logger.error("Quotation creation failed tenant=%s error=%s",
                     tenant_id, type(error).__name__)
        return FlowStep("unavailable", UNAVAILABLE_TEXT)

    pdf = None
    try:
        pdf = quotation_service.store_pdf(settings, tenant_id, quotation)
    except Exception as error:  # noqa: BLE001 - generation succeeded; sending will fail honestly
        logger.error("Quotation PDF render/store failed tenant=%s quotation=%s error=%s",
                     tenant_id, quotation.get("quotation_number"), type(error).__name__)
    return FlowStep(
        "quotation",
        saas_quotations.format_customer_summary(quotation),
        quotation=quotation,
        pdf=pdf,
    )


def has_active_request(settings: Settings, tenant_id: str, conversation_id: str | None):
    try:
        return saas_quotations.active_brief(settings, tenant_id, conversation_id)
    except Exception as error:  # noqa: BLE001 - treat as no request
        logger.info("Quotation request lookup failed tenant=%s error=%s",
                    tenant_id, type(error).__name__)
        return None
