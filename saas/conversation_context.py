"""Structured conversation context for the interpretation engine (Phase 1, S5).

S5 connects the S4 :class:`~saas.conversation_state.ConversationStateManager` to the
message-interpretation layer. This module is the bridge between the two:

* it turns the database-backed ``conversation_state`` document into a structured
  "open request" the interpretation layer and the AI can both use;
* it interprets each new message *against* that request so additions are merged and
  corrections update only the field the customer is changing, instead of restarting;
* it persists the result through the S4 manager (revision-checked, tenant-scoped).

It is deliberately separate from the deterministic quotation workflow
(``platform_admin.services.quotation_flow`` and ``public.quotation_briefs``), which
remains wired in at S6. Nothing here prices, sends, reserves or hands anything over.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

from . import interpretation, quotation_intent as intent, variant_resolver
from .conversation_state import ConversationState, ConversationStateManager

#: Reserved key the structured open request is stored under in ``conversation_state``.
RAW_KEY = "open_request"

DEFAULT_REQUEST_TYPE = "quotation"

#: Fields a quotation request must have before it is complete.
_REQUIRED_FIELDS = ("product", "quantity", "size")

#: Wording that marks a message as a correction of the open request rather than a new
#: piece of information.
_CORRECTION_RE = re.compile(
    r"\b(?:change|update|set|switch|actually|instead|make\s+it|not\s+that|"
    r"no[,.]?\s+(?:i\s+meant|i\s+want|make)|use\s+\w+\s+instead)\b",
    re.I,
)

#: A bare number counted as a quantity, used to detect the truly-bare-number case.
_BARE_NUMBER_RE = re.compile(r"^\s*\d{1,4}\s*$")


@dataclass(frozen=True)
class OpenRequest:
    """The customer's current open request, as structured, authoritative data."""

    request_type: str = DEFAULT_REQUEST_TYPE
    product: str | None = None
    quantity: int | None = None
    #: Canonical size text ("1", "2", "1.5"); ``None`` when not (yet) supplied.
    size: str | None = None
    variant: str | None = None
    notes: str | None = None

    def has_any(self) -> bool:
        return any(value is not None for value in (
            self.product, self.quantity, self.size, self.variant))

    def missing_fields(self) -> tuple[str, ...]:
        present = {
            "product": self.product is not None,
            "quantity": self.quantity is not None,
            "size": self.size is not None,
        }
        return tuple(field for field in _REQUIRED_FIELDS if not present[field])

    def as_dict(self) -> dict[str, Any]:
        return {
            "request_type": self.request_type,
            "product": self.product,
            "quantity": self.quantity,
            "size": self.size,
            "variant": self.variant,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class Interpretation:
    """The outcome of interpreting one message against the open request.

    ``action`` is one of ``started`` (no prior request), ``updated`` (added detail),
    ``corrected`` (changed an earlier value), ``ambiguous`` (needs a clarification),
    ``incomplete`` (started but detail still missing) or ``unchanged``.
    """

    request: OpenRequest
    action: str
    clarify: str | None = None
    unreadable_size: bool = False


@dataclass(frozen=True)
class _Parsed:
    product: str | None
    quantity: int | None
    size: str | None
    correcting: bool
    unreadable_size: bool


def _int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 1 else None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def open_request_from_dict(raw: Mapping[str, Any] | None) -> OpenRequest | None:
    """Build an :class:`OpenRequest` from a stored document, or ``None`` when absent."""
    if not isinstance(raw, Mapping):
        return None
    request_type = _text(raw.get("request_type")) or DEFAULT_REQUEST_TYPE
    if request_type != DEFAULT_REQUEST_TYPE:
        return None  # some other (future) structured sub-state is not an open request
    return OpenRequest(
        request_type=request_type,
        product=_text(raw.get("product")),
        quantity=_int(raw.get("quantity")),
        size=_text(raw.get("size")),
        variant=_text(raw.get("variant")),
        notes=_text(raw.get("notes")),
    )


def open_request_from_state(state: Mapping[str, Any] | None) -> OpenRequest | None:
    """Extract the open request from a ``conversation_state`` document."""
    if not isinstance(state, Mapping):
        return None
    return open_request_from_dict(state.get(RAW_KEY))


def open_request_to_state(request: OpenRequest) -> dict[str, Any]:
    """The ``conversation_state`` document fragment holding ``request``."""
    return {RAW_KEY: request.as_dict()}


def _size_label(value: Any) -> str | None:
    try:
        return variant_resolver.size_label(Decimal(str(value)))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _parsed(message: str, products: Sequence[Mapping[str, Any]]) -> _Parsed:
    """What the message states, read through the shared grammar (no catalogue needed)."""
    text = message or ""
    match = intent.match_items(text, list(products))
    item = match.items[0] if match.items else {}
    product = item.get("product_name") or None
    quantity = item.get("quantity") or None
    size = _size_label(item["weight_kg"]) if item.get("weight_kg") is not None else None
    if size is None and match.loose_weight_kg is not None:
        size = _size_label(match.loose_weight_kg)
    if quantity is None and match.loose_quantity is not None:
        quantity = match.loose_quantity
    corrected_qty = interpretation.correction_quantity(text)
    if corrected_qty is not None:
        quantity = corrected_qty
    correcting = bool(_CORRECTION_RE.search(text)) or corrected_qty is not None
    return _Parsed(
        product=product,
        quantity=quantity,
        size=size,
        correcting=correcting,
        unreadable_size=match.unreadable_size,
    )


def _clarify(request: OpenRequest) -> str | None:
    missing = request.missing_fields()
    if not missing:
        return None
    first = missing[0]
    questions = {
        "product": "Which product would you like a quotation for?",
        "size": "What size would you like?",
        "quantity": "How many would you like?",
    }
    return questions.get(first, "Could you tell me a little more?")


def interpret(message: str, current: OpenRequest | None, *, products=None) -> Interpretation:
    """Interpret ``message`` against ``current`` and return the updated open request.

    Additions are merged field-by-field; corrections (``change ... to``, ``actually``,
    ``instead``, ``make it ...``) update only the field the customer is changing. A truly
    bare number answers the single pending question, and is refused as ambiguous when it
    could mean either the quantity or the size. Nothing here touches a catalogue, price,
    or side effect -- it returns structured data for later stages.
    """
    products = list(products or [])
    parsed = _parsed(message, products)

    bare_number = None
    if (
        parsed.product is None
        and parsed.size is None
        and parsed.quantity is not None
        and not parsed.correcting
        and bool(_BARE_NUMBER_RE.match(message or ""))
    ):
        bare_number = parsed.quantity

    if current is None:
        if bare_number is not None:
            request = OpenRequest(quantity=bare_number)
            return Interpretation(request, "incomplete", _clarify(request))
        request = OpenRequest(
            product=parsed.product, quantity=parsed.quantity, size=parsed.size
        )
        action = "started" if request.has_any() else "incomplete"
        return Interpretation(
            request, action, _clarify(request) if action == "incomplete" else None,
            unreadable_size=parsed.unreadable_size,
        )

    if bare_number is not None:
        missing = current.missing_fields()
        if "size" in missing and "quantity" not in missing:
            return Interpretation(replace(current, size=str(bare_number)), "updated")
        if "quantity" in missing and "size" not in missing:
            return Interpretation(replace(current, quantity=bare_number), "updated")
        return Interpretation(
            current, "ambiguous", clarify="Did you mean the quantity or the size?"
        )

    updated = replace(
        current,
        product=parsed.product
        if parsed.product is not None and (current.product is None or parsed.correcting)
        else current.product,
        size=parsed.size
        if parsed.size is not None and (current.size is None or parsed.correcting)
        else current.size,
        quantity=parsed.quantity if parsed.quantity is not None else current.quantity,
    )
    changed = (
        updated.product != current.product
        or updated.size != current.size
        or updated.quantity != current.quantity
    )
    if not changed:
        return Interpretation(current, "unchanged")
    return Interpretation(
        updated,
        "corrected" if parsed.correcting else "updated",
        unreadable_size=parsed.unreadable_size,
    )


def prompt_context(request_or_brief: Any) -> str:
    """A short, labelled text describing the open request for the AI's system prompt.

    Accepts either an :class:`OpenRequest` or the legacy brief document shape (a dict
    with ``items``/``missing``) the webhook already passes, so both callers get the same
    authoritative summary. Returns ``""`` when there is nothing to describe.
    """
    if request_or_brief is None:
        return ""

    if isinstance(request_or_brief, OpenRequest):
        lines = ["OPEN REQUEST (authoritative, saved):"]
        lines.append(f"- type: {request_or_brief.request_type}")
        if request_or_brief.product:
            lines.append(f"- product: {request_or_brief.product}")
        if request_or_brief.quantity is not None:
            lines.append(f"- quantity: {request_or_brief.quantity}")
        if request_or_brief.size is not None:
            lines.append(f"- size: {request_or_brief.size} kg")
        if request_or_brief.variant:
            lines.append(f"- variant: {request_or_brief.variant}")
        missing = request_or_brief.missing_fields()
        lines.append(
            "- still needed: " + ", ".join(missing) if missing else "- complete"
        )
        return "\n".join(lines)

    if isinstance(request_or_brief, Mapping):
        items = request_or_brief.get("items") or []
        missing = request_or_brief.get("missing") or []
        lines = ["OPEN REQUEST (authoritative, saved):"]
        for item in items:
            if not isinstance(item, Mapping):
                continue
            name = item.get("product_name")
            if name:
                lines.append(f"- product: {name}")
            if item.get("quantity") is not None:
                lines.append(f"- quantity: {item['quantity']}")
            if item.get("weight_kg") is not None:
                lines.append(f"- size: {item['weight_kg']} kg")
        if missing:
            lines.append("- still needed: " + ", ".join(str(m) for m in missing))
        return "\n".join(lines) if len(lines) > 1 else ""

    return ""


def retrieve(tenant_id: str, conversation_id: str, database_url: str | None = None) -> "OpenRequest | None":
    """The open request stored in ``conversation_state``, or ``None`` when there is none.

    Read through the S4 manager, so it is tenant-scoped by construction and never
    returns a fabricated request when the database is unavailable (the manager raises
    :class:`~saas.conversation_state.StateUnavailableError` instead).
    """
    manager = ConversationStateManager(tenant_id, conversation_id, database_url)
    state = manager.get()
    if state is None:
        return None
    return open_request_from_state(state.state)


def persist(
    tenant_id: str,
    conversation_id: str,
    request: OpenRequest,
    *,
    database_url: str | None = None,
    expected_revision: int | None = None,
    quotation_settings: Any = None,
) -> ConversationState:
    """Persist ``request`` into ``conversation_state`` through the S4 manager.

    Existing fields in the state document (other than the open request) are preserved;
    the open request is replaced wholesale. Optimistic concurrency is enforced by the
    manager: pass ``expected_revision`` to make a stale write fail loudly.
    """
    manager = ConversationStateManager(tenant_id, conversation_id, database_url)
    fragment = open_request_to_state(request)
    current = manager.get()
    if current is None:
        return manager.create(fragment, quotation_settings=quotation_settings)
    document = dict(current.state)
    document.update(fragment)
    revision = expected_revision if expected_revision is not None else current.revision
    return manager.update(document, revision)