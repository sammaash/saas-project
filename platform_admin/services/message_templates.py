"""WhatsApp message templates for one tenant: drafting, validation, owner approval,
submission to Meta, Meta-confirmed status, and the customer-service-window rules.

Design: SAMMA_META_MISSION_20261201/MESSAGE_TEMPLATES/DESIGN.md (reviewed). Key rules:

* A template belongs to one of the tenant's own channels (WhatsApp account); it is
  submitted with that channel's credential only.
* Only an OWNER approves, and the exact approved content is pinned by hash: submission
  refuses content that changed after approval.
* Submission claims the row first (``submitting``), so a double click cannot submit twice.
  A lost response becomes ``submit_unknown``, whose only exit is "Check with Meta".
* ``approved`` is set only from Meta's own status (webhook or explicit refresh), and the
  database refuses ``approved`` without a Meta id and Meta status APPROVED.
* Category advice never chooses Utility for promotional wording (Meta's rules).
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from psycopg.types.json import Jsonb

from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import meta_graph, product_images
from .validation import ServiceError

NAME_RE = re.compile(r"^[a-z0-9_]{1,512}$")
PLACEHOLDER_RE = re.compile(r"\{\{\s*([^{}]*?)\s*\}\}")
VAR_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
LANGUAGE_RE = re.compile(r"^[a-z]{2,3}(_[A-Z]{2})?$")
SHORTENER_RE = re.compile(r"\b(bit\.ly|tinyurl\.com|t\.co|goo\.gl|ow\.ly|is\.gd|buff\.ly)/", re.I)
LANGUAGES = (("en", "English"), ("en_US", "English (US)"), ("en_GB", "English (UK)"), ("sw", "Swahili"))
CATEGORIES = ("UTILITY", "MARKETING")

# Wording Meta treats as promotional. Its presence in a Utility draft is a rejection /
# recategorisation risk (Meta: mixed content is Marketing).
PROMO_RE = re.compile(
    r"\b(discount|offer|offers|sale|% ?off|percent off|deal|deals|promo|promotion|coupon|"
    r"voucher|free gift|limited time|special price|buy now|shop now|order now|new arrivals?|"
    r"check out our|don'?t miss|exclusive|best price|cheapest|win|giveaway|subscribe|"
    r"we miss you|come back|it'?s been a while|recommend|you might like|upgrade)\b",
    re.I,
)
# Wording that ties a message to a specific customer request or transaction.
TRANSACTIONAL_RE = re.compile(
    r"\b(your (order|quotation|quote|booking|appointment|payment|invoice|delivery|request|"
    r"enquiry|inquiry|account|reservation)|order (number|no\.?|#)|quotation (number|no\.?)|"
    r"invoice (number|no\.?)|reference|scheduled|has been (shipped|dispatched|delivered|"
    r"confirmed|received|prepared|cancelled)|is (ready|on its way|confirmed)|reminder)\b",
    re.I,
)

EDITABLE = ("draft", "validated", "owner_approved")
REVISABLE = ("rejected", "paused", "approved")
STATUS_LABELS = {
    "draft": "Draft",
    "validated": "Validated",
    "owner_approved": "Ready to submit to Meta",
    "submitting": "Submitting to Meta",
    "submit_unknown": "Submission outcome unknown: check with Meta",
    "pending": "Pending Meta review",
    "approved": "Approved by Meta",
    "rejected": "Rejected by Meta",
    "paused": "Paused by Meta",
    "disabled": "Disabled by Meta",
    "archived_local": "Archived",
}
# Meta status -> local status. Anything else keeps the local status and is recorded.
META_STATUS_MAP = {
    "APPROVED": "approved",
    "PENDING": "pending",
    "IN_APPEAL": "pending",
    "REJECTED": "rejected",
    "PAUSED": "paused",
    "DISABLED": "disabled",
    "FLAGGED": "approved",       # still sendable; quality warning recorded
    "REINSTATED": "approved",
    "DELETED": "disabled",
    "PENDING_DELETION": "disabled",
    "ARCHIVED": "disabled",
    "LIMIT_EXCEEDED": "disabled",
}
SENDABLE_META = ("APPROVED", "FLAGGED", "REINSTATED")


def _local_status(meta_status: str, previous: str) -> str:
    """Local status for what Meta reported. An unknown Meta status never leaves a template
    sendable: an approved template becomes disabled until Meta reports it approved again."""
    if meta_status in META_STATUS_MAP:
        return META_STATUS_MAP[meta_status]
    if previous == "approved":
        return "disabled"
    return "pending" if previous in ("submitting", "submit_unknown") else previous


# --------------------------------------------------------------------------- media (T1054)
HEADER_FORMATS = ("NONE", "TEXT", "IMAGE")
TEMPLATE_TYPES = ("standard", "carousel")
MIN_CARDS, MAX_CARDS = 2, 10
MAX_CARD_BODY = 160          # Meta: a carousel card's body is at most 160 characters
MAX_CARD_BUTTONS = 2
MAX_BUTTON_TEXT = 25
#: Quick-reply button kinds on a card. Each one maps to a menu action (menu.parse_promo).
CARD_BUTTON_KINDS = {"order": "Order now", "ask": "Ask about this", "book": "Book"}
#: Extension columns added by migration 0074, in table order after the base columns.
MEDIA_COLUMNS = ("header_format", "header_image_url", "header_image_handle", "template_type", "cards")


def header_format(t: dict[str, Any]) -> str:
    """NONE / TEXT / IMAGE. A row without the 0074 column keeps its old meaning."""
    fmt = str(t.get("header_format") or "").upper()
    if fmt in HEADER_FORMATS:
        return fmt
    return "TEXT" if t.get("header_text") else "NONE"


def is_carousel(t: dict[str, Any]) -> bool:
    return t.get("template_type") == "carousel"


def cards_of(t: dict[str, Any]) -> list[dict[str, Any]]:
    cards = t.get("cards")
    return [c for c in cards if isinstance(c, dict)] if isinstance(cards, list) else []


def all_placeholders(t: dict[str, Any]) -> list[str]:
    """Variable names of the header, body and every card body, in first-seen order."""
    names = placeholders(t.get("header_text")) + placeholders(t.get("body_text"))
    for card in cards_of(t):
        names += placeholders(card.get("body_text"))
    return list(dict.fromkeys(names))


def card_button_payload(button: dict[str, Any], card: dict[str, Any]) -> str | None:
    """The payload a card's quick-reply button carries (see menu.make_promo_payload)."""
    from . import menu  # noqa: PLC0415 - avoid an import cycle at module load

    kind = str(button.get("kind") or "")
    if kind not in CARD_BUTTON_KINDS:
        return None
    try:
        return menu.make_promo_payload(kind, str(card.get("product_id") or "") or None)
    except ValueError:
        return None


# --------------------------------------------------------------------------- validation
@dataclass
class Validation:
    errors: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def placeholders(text: str | None) -> list[str]:
    return [m.group(1) for m in PLACEHOLDER_RE.finditer(text or "")]


def validate(t: dict[str, Any]) -> Validation:
    """Deterministic checks mirroring Meta's documented limits (+ common rejection causes)."""
    v = Validation()
    name = str(t.get("name") or "")
    if not NAME_RE.match(name):
        v.errors.append("Name may use only lowercase letters, numbers and underscores (max 512).")
    if not LANGUAGE_RE.match(str(t.get("language") or "")):
        v.errors.append("Choose a language.")
    if t.get("category") not in CATEGORIES:
        v.errors.append("Choose a category: Utility or Marketing.")

    header = t.get("header_text") or ""
    body = t.get("body_text") or ""
    footer = t.get("footer_text") or ""
    if not body.strip():
        v.errors.append("The message body is required.")
    if len(body) > 1024:
        v.errors.append(f"The body is {len(body)} characters; Meta allows 1,024.")
    if len(header) > 60:
        v.errors.append(f"The header is {len(header)} characters; Meta allows 60.")
    if len(footer) > 60:
        v.errors.append(f"The footer is {len(footer)} characters; Meta allows 60.")
    if "\n" in header or "\n" in footer:
        v.errors.append("The header and footer must be a single line.")
    if "\n\n\n" in body:
        v.errors.append("The body may not contain more than two line breaks in a row.")
    if placeholders(footer):
        v.errors.append("The footer may not contain variables.")
    if len(placeholders(header)) > 1:
        v.errors.append("The header may contain at most one variable.")

    fmt = header_format(t)
    if fmt == "IMAGE":
        if header.strip():
            v.errors.append("An image header cannot also have header text.")
        if not product_images.check_image_url(t.get("header_image_url")):
            v.errors.append("An image header needs an example image link (https) for Meta's review.")
    if is_carousel(t):
        v.errors.extend(_carousel_errors(t))
    used = placeholders(header) + placeholders(body)
    for card in cards_of(t):
        used += placeholders(card.get("body_text"))
    for raw in used:
        if not VAR_NAME_RE.match(raw):
            v.errors.append(f"Variable {{{{{raw}}}}} must be lowercase letters, numbers and "
                            "underscores, starting with a letter (named variables only).")
    if re.search(r"\}\}\s*\{\{", body) or re.search(r"\}\}\s*\{\{", header):
        v.errors.append("Two variables may not sit next to each other without text between them.")
    stripped = body.strip()
    if stripped.startswith("{{") or stripped.endswith("}}"):
        v.errors.append("The body may not start or end with a variable.")
    plain = PLACEHOLDER_RE.sub("", body)
    if used and len(plain.split()) < 3 * len(placeholders(body)):
        v.risks.append("The body is mostly variables; Meta often rejects that. Add more fixed text.")
    if SHORTENER_RE.search(header + " " + body):
        v.errors.append("Link shorteners are not allowed; use the full link.")

    variables = t.get("variables") or []
    declared = {}
    for item in variables if isinstance(variables, list) else []:
        if isinstance(item, dict) and item.get("name"):
            declared[str(item["name"])] = item
    for name_used in dict.fromkeys(used):
        example = str((declared.get(name_used) or {}).get("example") or "").strip()
        if not example:
            v.errors.append(f"Give an example value for {{{{{name_used}}}}} (Meta requires one).")
        elif "\n" in example or len(example) > 200:
            v.errors.append(f"The example for {{{{{name_used}}}}} must be one short line.")
    for extra in set(declared) - set(used):
        v.risks.append(f"Variable {extra} is defined but not used in the text.")

    if t.get("template_type") not in (None, *TEMPLATE_TYPES):
        v.errors.append("Choose a template type: standard or carousel.")
    if t.get("category") == "UTILITY":
        promo = PROMO_RE.search(" ".join((header, body, footer)))
        if promo:
            v.risks.append(f"'{promo.group(0)}' reads as promotional. Meta treats any promotional "
                           "content as Marketing and will approve or recategorise it as Marketing.")
        if not TRANSACTIONAL_RE.search(" ".join((header, body))):
            v.risks.append("Utility messages must relate to a specific customer request or "
                           "transaction (an order, quotation, booking or payment). Mention it.")
    return v


def _carousel_errors(t: dict[str, Any]) -> list[str]:
    """Meta's carousel rules: Marketing only, 2-10 cards, each with an image, a body of at most 160
    characters and up to two buttons, the same button layout on every card."""
    errors: list[str] = []
    if t.get("category") != "MARKETING":
        errors.append("A carousel can only be a Marketing template.")
    if header_format(t) != "NONE" or (t.get("footer_text") or "").strip():
        errors.append("A carousel template has a message body and cards only: no header or footer.")
    cards = cards_of(t)
    if not MIN_CARDS <= len(cards) <= MAX_CARDS:
        errors.append(f"A carousel needs {MIN_CARDS} to {MAX_CARDS} cards; this one has {len(cards)}.")
    layouts = set()
    for number, card in enumerate(cards, start=1):
        label = f"Card {number}"
        if not product_images.check_image_url(card.get("image_url")):
            errors.append(f"{label} needs an image link (https).")
        body = str(card.get("body_text") or "")
        if not body.strip():
            errors.append(f"{label} needs text.")
        elif len(body) > MAX_CARD_BODY:
            errors.append(f"{label} text is {len(body)} characters; Meta allows {MAX_CARD_BODY}.")
        if "\n" in body:
            errors.append(f"{label} text must be a single line.")
        buttons = card.get("buttons") if isinstance(card.get("buttons"), list) else []
        if len(buttons) > MAX_CARD_BUTTONS:
            errors.append(f"{label} has {len(buttons)} buttons; Meta allows {MAX_CARD_BUTTONS}.")
        for button in buttons:
            text = str(button.get("text") or "").strip() if isinstance(button, dict) else ""
            if not text or len(text) > MAX_BUTTON_TEXT:
                errors.append(f"{label}: every button needs text of at most {MAX_BUTTON_TEXT} characters.")
            if not isinstance(button, dict):
                errors.append(f"{label}: every button must be an object.")
                continue
            if button.get("type") == "URL":
                if not product_images.check_image_url(button.get("url")):
                    errors.append(f"{label}: a link button needs a full https link.")
            elif card_button_payload(button, card) is None:
                errors.append(f"{label}: a quick-reply button must open a product (order or ask) "
                              "or start a booking (book); product buttons need a product.")
        layouts.add(tuple(str(b.get("type")) for b in buttons if isinstance(b, dict)))
    if len(layouts) > 1:
        errors.append("Every card must have the same buttons (same number and type).")
    return errors


def recommend_category(header: str | None, body: str | None, footer: str | None = None) -> tuple[str, str]:
    """(category, reason). Conservative: Utility only for non-promotional transactional text."""
    text = " ".join(filter(None, (header, body, footer)))
    promo = PROMO_RE.search(text)
    if promo:
        return "MARKETING", (f"It contains promotional wording ('{promo.group(0)}'). Meta treats "
                             "any promotional content as Marketing.")
    if TRANSACTIONAL_RE.search(text):
        return "UTILITY", ("It follows up a specific customer request or transaction and does not "
                           "promote anything, which is what Meta's Utility category is for.")
    return "MARKETING", ("It is not clearly tied to a specific order, quotation, booking or payment. "
                         "Meta treats such messages as Marketing.")


def content_hash(t: dict[str, Any]) -> str:
    media: dict[str, Any] = {}
    # Only media templates add keys, so every existing template keeps its approved hash.
    if header_format(t) == "IMAGE":
        media["header_image_url"] = t.get("header_image_url")
    if is_carousel(t):
        media["carousel"] = [{"image_url": c.get("image_url"), "body": c.get("body_text"),
                              "product_id": c.get("product_id"),
                              "buttons": [{k: b.get(k) for k in ("type", "text", "kind", "url")}
                                          for b in c.get("buttons") or [] if isinstance(b, dict)]}
                             for c in cards_of(t)]
    canonical = json.dumps({
        **media,
        "name": t.get("name"), "language": t.get("language"), "category": t.get("category"),
        "header": t.get("header_text") or None, "body": t.get("body_text"),
        "footer": t.get("footer_text") or None,
        "variables": [{"name": str(i.get("name")), "example": str(i.get("example") or "")}
                      for i in (t.get("variables") or []) if isinstance(i, dict)],
        "channel": str(t.get("channel_id")),
    }, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _handle(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise ServiceError("The example image has not been uploaded to Meta yet.", 409)
    return text


def _card_payload(card: dict[str, Any], examples: dict[str, str]) -> dict[str, Any]:
    """One carousel card in a template-creation request.

    Checked against Meta's guides on 21 Dec 2026 (Graph API v27.0): "Media card carousel
    templates" (creation), the template components reference and the template overview. Inside
    the carousel component the guide's lowercase spelling is used: a ``header`` with
    ``format: image`` and ``example.header_handle``, a ``body`` and ``buttons`` of ``quick_reply``
    or ``url`` (at most two per card, every card with the same layout). The templates outside the
    carousel component keep their existing uppercase spelling, which is already approved in
    production.
    """
    parts: list[dict[str, Any]] = [{"type": "header", "format": "image",
                                    "example": {"header_handle": [_handle(card.get("image_handle"))]}}]
    body: dict[str, Any] = {"type": "body", "text": card["body_text"]}
    names = list(dict.fromkeys(placeholders(card["body_text"])))
    if names:
        body["example"] = {"body_text_named_params": [
            {"param_name": n, "example": examples.get(n, "")} for n in names]}
    parts.append(body)
    buttons = []
    for button in card.get("buttons") or []:
        if button.get("type") == "URL":
            buttons.append({"type": "url", "text": button["text"], "url": button["url"]})
        else:
            buttons.append({"type": "quick_reply", "text": button["text"]})
    if buttons:
        parts.append({"type": "buttons", "buttons": buttons})
    return {"components": parts}


def meta_payload(t: dict[str, Any]) -> dict[str, Any]:
    """The POST /<WABA>/message_templates body (named parameters)."""
    examples = {str(i["name"]): str(i.get("example") or "")
                for i in (t.get("variables") or []) if isinstance(i, dict) and i.get("name")}
    components: list[dict[str, Any]] = []
    if header_format(t) == "IMAGE":
        # https://developers.facebook.com/docs/whatsapp/business-management-api/message-templates/components
        # (media header: format IMAGE, example.header_handle from the Resumable Upload API).
        components.append({"type": "HEADER", "format": "IMAGE",
                           "example": {"header_handle": [_handle(t.get("header_image_handle"))]}})
    elif t.get("header_text"):
        header: dict[str, Any] = {"type": "HEADER", "format": "TEXT", "text": t["header_text"]}
        names = placeholders(t["header_text"])
        if names:
            header["example"] = {"header_text_named_params": [
                {"param_name": n, "example": examples.get(n, "")} for n in names]}
        components.append(header)
    body: dict[str, Any] = {"type": "BODY", "text": t["body_text"]}
    names = list(dict.fromkeys(placeholders(t["body_text"])))
    if names:
        body["example"] = {"body_text_named_params": [
            {"param_name": n, "example": examples.get(n, "")} for n in names]}
    components.append(body)
    if t.get("footer_text"):
        components.append({"type": "FOOTER", "text": t["footer_text"]})
    if is_carousel(t):
        components.append({"type": "carousel", "cards": [_card_payload(c, examples)
                                                         for c in cards_of(t)]})
    # Meta's API reference lists the enum as NAMED / POSITIONAL (its guide's examples use
    # lowercase); the reference schema's value is sent.
    return {"name": t["name"], "language": t["language"], "category": t["category"],
            "parameter_format": "NAMED", "components": components}


def render_preview(t: dict[str, Any], values: dict[str, str] | None = None) -> dict[str, str]:
    """Fill variables with given values (or the examples) for the WhatsApp-style preview."""
    examples = {str(i["name"]): str(i.get("example") or "")
                for i in (t.get("variables") or []) if isinstance(i, dict) and i.get("name")}
    filled = {**examples, **(values or {})}

    def sub(text: str | None) -> str:
        return PLACEHOLDER_RE.sub(lambda m: filled.get(m.group(1), m.group(0)), text or "")

    return {"header": sub(t.get("header_text")), "body": sub(t.get("body_text")),
            "footer": t.get("footer_text") or "",
            "header_image_url": (t.get("header_image_url") or "") if header_format(t) == "IMAGE" else "",
            "cards": [{"image_url": c.get("image_url") or "", "body": sub(c.get("body_text")),
                       "buttons": [str(b.get("text") or "") for b in c.get("buttons") or []
                                   if isinstance(b, dict)]} for c in cards_of(t)]}


def plain_text(preview: dict[str, Any]) -> str:
    """The text kept in the conversation for a sent template (header, body, footer, card texts)."""
    lines = [preview.get("header"), preview.get("body"), preview.get("footer")]
    lines += [f"[{i}] {c['body']}" for i, c in enumerate(preview.get("cards") or [], start=1)]
    return "\n".join(x for x in lines if x)


# --------------------------------------------------------------------------- storage
_COLUMNS = ("id", "channel_id", "name", "language", "category", "meta_category", "header_text",
            "body_text", "footer_text", "variables", "status", "meta_template_id", "meta_status",
            "rejected_reason", "quality_score", "version", "content_hash", "approved_hash",
            "approved_by", "approved_at", "submitted_at", "last_synced_at", "created_at",
            "updated_at")
_ALL_COLUMNS = _COLUMNS + MEDIA_COLUMNS
_BASE_SELECT = "select " + ", ".join(_COLUMNS) + " from public.whatsapp_templates"
_MEDIA_SELECT = "select " + ", ".join(_ALL_COLUMNS) + " from public.whatsapp_templates"
_MEDIA_PROBE_SQL = ("select count(*) from information_schema.columns where table_schema = 'public' "
                    "and table_name = 'whatsapp_templates' and column_name = any(%s)")
_MEDIA_RECHECK_SECONDS = 60
_media_seen: dict[str, Any] = {"present": False, "checked_at": None}
_media_lock = threading.Lock()


def media_available(cursor: Any) -> bool:
    """Is migration 0074 applied? Probed at most once a minute per process (as 0065's marks
    table is), so the app works before and after the migration without a restart. While it is
    absent nothing here reads or writes a media column and the editor hides Image and Carousel."""
    now = time.monotonic()
    with _media_lock:
        checked = _media_seen["checked_at"]
        if checked is not None and now - checked < _MEDIA_RECHECK_SECONDS:
            return bool(_media_seen["present"])
    cursor.execute(_MEDIA_PROBE_SQL, (list(MEDIA_COLUMNS),))
    present = cursor.fetchone()[0] == len(MEDIA_COLUMNS)
    with _media_lock:
        _media_seen.update(present=present, checked_at=now)
    return present


def reset_media_probe() -> None:
    """Forget the cached probe (tests, and an operator who just applied 0074)."""
    with _media_lock:
        _media_seen.update(present=False, checked_at=None)


def _select(cursor: Any) -> str:
    return _MEDIA_SELECT if media_available(cursor) else _BASE_SELECT


def _row(values: Any) -> dict[str, Any] | None:
    # The row is as wide as the SELECT that produced it (base, or base + media columns).
    return dict(zip(_ALL_COLUMNS, values, strict=False)) if values else None


def _schema_missing(error: Exception) -> bool:
    return getattr(error, "sqlstate", None) in ("42P01", "42883", "42703")


def _event(cursor: Any, template_id: str, event: str, *, from_status: str | None = None,
           to_status: str | None = None, detail: dict[str, Any] | None = None,
           actor: str | None = None, dedupe_key: str | None = None) -> bool:
    cursor.execute(
        "insert into public.whatsapp_template_events (tenant_id, template_id, event, from_status, "
        "to_status, detail, actor_user_id, dedupe_key) values (app.current_tenant_id(), %s, %s, %s, "
        "%s, %s, %s, %s) on conflict (tenant_id, dedupe_key) where dedupe_key is not null do nothing "
        "returning id",
        (template_id, event, from_status, to_status, Jsonb(detail or {}), actor, dedupe_key),
    )
    return cursor.fetchone() is not None


def channels(settings: Settings, tenant_id: str) -> list[dict[str, Any]]:
    """The tenant's own channels that have an account id (templates live on an account)."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select id, phone_number_id, waba_id, display_phone_number, status, credentials_ref "
            "from public.tenant_channels where tenant_id = app.current_tenant_id() "
            "and waba_id is not null order by created_at")
        return [dict(zip(("id", "phone_number_id", "waba_id", "display_phone_number", "status",
                          "credentials_ref"), r, strict=True)) for r in cursor.fetchall()]


def media_options(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """What the template editor may offer: whether migration 0074 is applied (else Image and
    Carousel stay hidden) and the catalogue products that have a photo (for carousel cards)."""
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            available = media_available(cursor)
    except Exception:  # noqa: BLE001 - the editor simply behaves as before
        return {"available": False, "products": []}
    products: list[dict[str, str]] = []
    if available:
        from saas.tenant_admin import tenant_admin  # noqa: PLC0415

        try:
            with tenant_admin(tenant_id, settings.app_database_url) as admin:
                for p in admin.list_catalogue() or []:
                    image = product_images.product_image_url(p)
                    if image and p.get("is_active") is not False:
                        products.append({"id": str(p["id"]), "name": str(p.get("name") or ""),
                                         "image_url": image})
        except Exception:  # noqa: BLE001
            products = []
    return {"available": available, "products": products}


def list_templates(settings: Settings, tenant_id: str) -> dict[str, Any]:
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(_select(cursor) + " where tenant_id = app.current_tenant_id() "
                           "and status <> 'archived_local' order by updated_at desc")
            rows = [_row(r) for r in cursor.fetchall()]
    except Exception as error:  # noqa: BLE001
        if _schema_missing(error):
            return {"schema": False, "templates": []}
        raise
    return {"schema": True, "templates": rows}


def get_template(settings: Settings, tenant_id: str, template_id: str) -> dict[str, Any]:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(_select(cursor) + " where id = %s and tenant_id = app.current_tenant_id()",
                       (template_id,))
        row = _row(cursor.fetchone())
        if row is None:
            raise ServiceError("Template not found.", 404)
        cursor.execute(
            "select event, from_status, to_status, detail, actor_user_id, created_at "
            "from public.whatsapp_template_events where template_id = %s "
            "and tenant_id = app.current_tenant_id() order by created_at, id", (template_id,))
        row["history"] = [dict(zip(("event", "from_status", "to_status", "detail",
                                    "actor_user_id", "created_at"), r, strict=True))
                          for r in cursor.fetchall()]
    return row


def _form_fields(form: dict[str, Any]) -> dict[str, Any]:
    def text(key: str, limit: int) -> str | None:
        value = str(form.get(key) or "").replace("\r\n", "\n").strip()
        return value[:limit] or None

    names = form.get("var_name") or []
    examples = form.get("var_example") or []
    descriptions = form.get("var_description") or []
    variables = []
    for index, raw in enumerate(names):
        var = str(raw or "").strip()
        if not var:
            continue
        variables.append({
            "name": var[:64],
            "example": str(examples[index] if index < len(examples) else "").strip()[:200],
            "description": str(descriptions[index] if index < len(descriptions) else "").strip()[:200],
        })
    header_fmt = (text("header_format", 10) or "").upper()
    if header_fmt not in HEADER_FORMATS:
        header_fmt = ""
    template_type = (text("template_type", 20) or "standard").lower()
    media = {
        "header_format": header_fmt or None,
        "header_image_url": text("header_image_url", 2000),
        "template_type": template_type if template_type in TEMPLATE_TYPES else "standard",
        "cards": _form_cards(form) if template_type == "carousel" else [],
    }
    if header_fmt != "IMAGE":
        media["header_image_url"] = None
    return {
        **media,
        "name": (text("name", 512) or "").lower(),
        "language": text("language", 8) or "en",
        "category": (text("category", 20) or "").upper(),
        "header_text": (None if header_fmt in ("NONE", "IMAGE") or template_type == "carousel"
                        else text("header_text", 200)),
        "body_text": text("body_text", 2000) or "",
        "footer_text": text("footer_text", 200),
        "variables": variables,
    }


def _form_cards(form: dict[str, Any]) -> list[dict[str, Any]]:
    """Carousel cards from parallel form lists (card_image, card_body, card_product, card_button_kind,
    card_button_text, card_button_url and the card_button2_* second slot). A fully blank row is skipped."""
    def column(key: str) -> list[str]:
        raw = form.get(key) or []
        return [str(x or "").strip() for x in (raw if isinstance(raw, list) else [raw])]

    images, bodies, products = column("card_image"), column("card_body"), column("card_product")
    slots = [(column("card_button_kind"), column("card_button_text"), column("card_button_url")),
             (column("card_button2_kind"), column("card_button2_text"), column("card_button2_url"))]

    def at(items: list[str], i: int) -> str:
        return items[i] if i < len(items) else ""

    cards: list[dict[str, Any]] = []
    for i in range(max(len(images), len(bodies), len(products))):
        if not (at(images, i) or at(bodies, i) or at(products, i)):
            continue
        card: dict[str, Any] = {"image_url": at(images, i)[:2000], "body_text": at(bodies, i)[:400]}
        if at(products, i):
            card["product_id"] = at(products, i)[:64]
        buttons: list[dict[str, Any]] = []
        for kinds, texts, urls in slots:  # up to two buttons per card
            kind, text_, url = at(kinds, i), at(texts, i), at(urls, i)
            if kind == "url" and (text_ or url):
                buttons.append({"type": "URL", "text": text_[:40], "url": url[:2000]})
            elif kind in CARD_BUTTON_KINDS:
                buttons.append({"type": "QUICK_REPLY", "kind": kind,
                                "text": (text_ or CARD_BUTTON_KINDS[kind])[:40]})
        card["buttons"] = buttons
        cards.append(card)
    return cards


def cards_from_products(settings: Settings, tenant_id: str, product_ids: list[str],
                        kind: str = "order") -> list[dict[str, Any]]:
    """Carousel cards prefilled from catalogue products: the photo, the name and price, and a
    quick-reply "Order now" / "Ask about this" button that opens that product. Products without
    a sendable photo are refused (a card needs an image). Tenant-scoped through the catalogue."""
    from saas.tenant_admin import tenant_admin  # noqa: PLC0415

    if kind not in ("order", "ask"):
        raise ServiceError("Choose Order now or Ask about this.", 400)
    wanted = [str(p) for p in dict.fromkeys(product_ids)]
    with tenant_admin(tenant_id, settings.app_database_url) as admin:
        catalogue = {str(p["id"]): p for p in admin.list_catalogue() or []
                     if p.get("is_active") is not False}
    cards = []
    for pid in wanted:
        product = catalogue.get(pid)
        if product is None:
            raise ServiceError("One of the chosen products is not in your catalogue.", 400)
        image = product_images.product_image_url(product)
        if image is None:
            raise ServiceError(f"{product.get('name')} has no photo yet. Add an image link to it "
                               "in the catalogue first.", 400)
        prices = [Decimal(str(x["price"])) for x in product.get("variants") or []
                  if x.get("is_active") is not False and x.get("price") is not None]
        line = str(product.get("name") or "")[:100]
        if prices:
            line += f" - from {min(prices):,.2f}" if len(set(prices)) > 1 else f" - {prices[0]:,.2f}"
        cards.append({"image_url": image, "body_text": line[:MAX_CARD_BODY], "product_id": pid,
                      "buttons": [{"type": "QUICK_REPLY", "kind": kind,
                                   "text": CARD_BUTTON_KINDS[kind]}]})
    return cards


def _check_shape(fields: dict[str, Any]) -> None:
    """Reject what the database constraints would reject, with a readable message."""
    v = validate(fields)
    hard = [e for e in v.errors if "example value" not in e]  # drafts may lack examples
    length_or_name = [e for e in hard if "characters" in e or "Name" in e or "category" in e
                      or "language" in e.lower() or "body is required" in e]
    if fields.get("template_type") == "carousel" and fields.get("category") != "MARKETING":
        length_or_name.append("A carousel can only be a Marketing template.")
    if length_or_name:
        raise ServiceError(" ".join(length_or_name), 400)


def _uses_media(fields: dict[str, Any]) -> bool:
    return (fields.get("header_format") == "IMAGE" or fields.get("template_type") == "carousel")


def save_draft(settings: Settings, tenant_id: str, user_id: str, form: dict[str, Any],
               template_id: str | None = None) -> str:
    fields = _form_fields(form)
    if form.get("product_ids") and fields["template_type"] == "carousel" and not fields["cards"]:
        fields["cards"] = cards_from_products(settings, tenant_id, list(form["product_ids"]),
                                              str(form.get("card_kind") or "order"))
    channel_id = str(form.get("channel_id") or "")
    own = {str(c["id"]): c for c in channels(settings, tenant_id)}
    if template_id is None and channel_id not in own:
        raise ServiceError("Choose one of your WhatsApp numbers.", 400)
    _check_shape(fields)
    if _uses_media(fields):
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            if not media_available(cursor):
                raise ServiceError("Image and carousel templates are not available yet.", 409)
    try:
        return _save_draft(settings, tenant_id, user_id, fields, channel_id, template_id)
    except Exception as error:
        if _unique_violation(error):
            raise ServiceError("A template with this name and language already exists for this "
                               "WhatsApp number. Choose another name.", 409) from error
        raise


def _save_draft(settings: Settings, tenant_id: str, user_id: str, fields: dict[str, Any],
                channel_id: str, template_id: str | None) -> str:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        if template_id is None:
            fields["channel_id"] = channel_id
            cursor.execute(
                "insert into public.whatsapp_templates (tenant_id, channel_id, name, language, "
                "category, header_text, body_text, footer_text, variables, content_hash, created_by) "
                "values (app.current_tenant_id(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning id",
                (channel_id, fields["name"], fields["language"], fields["category"],
                 fields["header_text"], fields["body_text"], fields["footer_text"],
                 Jsonb(fields["variables"]), content_hash(fields), user_id),
            )
            new_id = str(cursor.fetchone()[0])
            if media_available(cursor):
                _write_media(cursor, new_id, fields, reset_handles=True)
            _event(cursor, new_id, "created", to_status="draft", actor=user_id)
            return new_id
        cursor.execute(_select(cursor) + " where id = %s and tenant_id = app.current_tenant_id() for update",
                       (template_id,))
        current = _row(cursor.fetchone())
        if current is None:
            raise ServiceError("Template not found.", 404)
        if current["status"] not in EDITABLE:
            raise ServiceError("This template was already submitted to Meta. Use Revise to change it.", 409)
        if current["meta_template_id"] and (fields["name"], fields["language"]) != (
                current["name"], current["language"]):
            # A revision edits the SAME Meta template, which keeps its name and language.
            raise ServiceError("A template already submitted to Meta keeps its name and language. "
                               "Create a new template to use a different name or language.", 409)
        fields["channel_id"] = current["channel_id"]
        cursor.execute(
            "update public.whatsapp_templates set name = %s, language = %s, category = %s, "
            "header_text = %s, body_text = %s, footer_text = %s, variables = %s, content_hash = %s, "
            "status = 'draft', approved_by = null, approved_at = null, approved_hash = null "
            "where id = %s and tenant_id = app.current_tenant_id()",
            (fields["name"], fields["language"], fields["category"], fields["header_text"],
             fields["body_text"], fields["footer_text"], Jsonb(fields["variables"]),
             content_hash(fields), template_id),
        )
        if media_available(cursor):
            _write_media(cursor, template_id, fields, reset_handles=_media_changed(current, fields))
        _event(cursor, template_id, "edited", from_status=current["status"], to_status="draft",
               actor=user_id)
        return template_id


def _media_changed(current: dict[str, Any], fields: dict[str, Any]) -> bool:
    """Did the pictures change? Then the handles Meta gave for the old ones are void."""
    return (current.get("header_image_url") != fields.get("header_image_url")
            or [c.get("image_url") for c in cards_of(current)]
            != [c.get("image_url") for c in cards_of(fields)])


def _write_media(cursor: Any, template_id: str, fields: dict[str, Any], *, reset_handles: bool) -> None:
    cards = fields.get("cards") or []
    cursor.execute(
        "update public.whatsapp_templates set header_format = %s, header_image_url = %s, "
        "template_type = %s, cards = %s"
        + (", header_image_handle = null" if reset_handles else "")
        + " where id = %s and tenant_id = app.current_tenant_id()",
        (fields.get("header_format"), fields.get("header_image_url"),
         fields.get("template_type") or "standard", Jsonb(cards), template_id))


def _unique_violation(error: Exception) -> bool:
    return getattr(error, "sqlstate", None) == "23505"


def validate_template(settings: Settings, tenant_id: str, user_id: str, template_id: str) -> Validation:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(_select(cursor) + " where id = %s and tenant_id = app.current_tenant_id() for update",
                       (template_id,))
        t = _row(cursor.fetchone())
        if t is None:
            raise ServiceError("Template not found.", 404)
        result = validate(t)
        if result.ok and t["status"] == "draft":
            cursor.execute("update public.whatsapp_templates set status = 'validated' where id = %s",
                           (template_id,))
            _event(cursor, template_id, "validated", from_status="draft", to_status="validated",
                   detail={"risks": result.risks}, actor=user_id)
    return result


def owner_approve(settings: Settings, tenant_id: str, user_id: str, template_id: str) -> None:
    """OWNER only (route-enforced). Pins the exact content that was approved."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(_select(cursor) + " where id = %s and tenant_id = app.current_tenant_id() for update",
                       (template_id,))
        t = _row(cursor.fetchone())
        if t is None:
            raise ServiceError("Template not found.", 404)
        if t["status"] != "validated":
            raise ServiceError("Validate the template before approving it.", 409)
        if not validate(t).ok:
            raise ServiceError("The template no longer passes validation.", 409)
        cursor.execute(
            "update public.whatsapp_templates set status = 'owner_approved', approved_by = %s, "
            "approved_at = now(), approved_hash = content_hash where id = %s", (user_id, template_id))
        _event(cursor, template_id, "approved", from_status="validated", to_status="owner_approved",
               actor=user_id)


def _token_for(settings: Settings, tenant_id: str, channel: dict[str, Any]) -> str:
    from . import whatsapp  # noqa: PLC0415 - avoid an import cycle at module load

    return whatsapp.access_token(settings, tenant_id, channel.get("credentials_ref"),
                                 channel.get("phone_number_id"))


def _channel(settings: Settings, tenant_id: str, channel_id: str) -> dict[str, Any]:
    found = next((c for c in channels(settings, tenant_id) if str(c["id"]) == str(channel_id)), None)
    if found is None:
        raise ServiceError("This template's WhatsApp number is no longer connected.", 409)
    return found


def submit(settings: Settings, tenant_id: str, user_id: str, template_id: str) -> dict[str, Any]:
    """Submit an owner-approved template to Meta under the tenant's own account."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(_select(cursor) + " where id = %s and tenant_id = app.current_tenant_id() for update",
                       (template_id,))
        t = _row(cursor.fetchone())
        if t is None:
            raise ServiceError("Template not found.", 404)
        if t["status"] != "owner_approved":
            raise ServiceError("Only an owner-approved template can be submitted.", 409)
        if t["approved_hash"] != content_hash(t) or t["content_hash"] != t["approved_hash"]:
            raise ServiceError("The template changed after it was approved. Approve it again.", 409)
        if not validate(t).ok:
            raise ServiceError("The template no longer passes validation.", 409)
        # Claim: a second click now finds 'submitting' and is refused above.
        cursor.execute("update public.whatsapp_templates set status = 'submitting', "
                       "submitted_at = now() where id = %s", (template_id,))
        _event(cursor, template_id, "submitted", from_status="owner_approved",
               to_status="submitting", actor=user_id)
    version = settings.whatsapp_graph_api_version
    try:
        channel = _channel(settings, tenant_id, str(t["channel_id"]))
        token = _token_for(settings, tenant_id, channel)
    except Exception as error:
        # Nothing reached Meta: release the claim so the owner can try again.
        reason = error.message if isinstance(error, ServiceError) else type(error).__name__
        _rollback_claim(settings, tenant_id, user_id, template_id, reason)
        raise
    try:
        if _uses_media(t):
            t = _upload_media(settings, tenant_id, template_id, t, token)
    except meta_graph.MetaGraphError as error:
        return _submission_failed(settings, tenant_id, user_id, template_id, error)
    except ServiceError as error:
        # Nothing was submitted (the picture could not be fetched or is not valid).
        _rollback_claim(settings, tenant_id, user_id, template_id, error.message)
        raise
    try:
        if t["meta_template_id"]:  # revision of a rejected/paused/approved template
            result = meta_graph.edit_template(version, token, t["meta_template_id"], {
                k: v for k, v in meta_payload(t).items() if k in ("category", "components")})
            result.setdefault("id", t["meta_template_id"])
            result.setdefault("status", "PENDING")
        else:
            result = meta_graph.create_template(version, token, channel["waba_id"], meta_payload(t))
    except meta_graph.MetaGraphError as error:
        return _submission_failed(settings, tenant_id, user_id, template_id, error)
    except Exception as error:  # noqa: BLE001 - the request may have reached Meta
        unknown = meta_graph.MetaGraphError(f"Unexpected {type(error).__name__}", 502, ambiguous=True)
        return _submission_failed(settings, tenant_id, user_id, template_id, unknown)
    return _submission_succeeded(settings, tenant_id, user_id, template_id, result)


def _upload_media(settings: Settings, tenant_id: str, template_id: str, t: dict[str, Any],
                  token: str) -> dict[str, Any]:
    """Upload the header / card example images to Meta (Resumable Upload API) and keep the
    handles. The images are the owner-approved links (their hash is pinned); the handles are
    Meta's receipt for them and are not part of the content hash."""
    cfg = meta_graph.config()
    if not cfg.app_id:
        raise ServiceError("Image templates are not configured on this server (no Meta app id).", 503)
    version = settings.whatsapp_graph_api_version

    def handle_for(url: Any, label: str) -> str:
        data, mime = product_images.fetch_image(str(url or ""))
        return meta_graph.upload_header_image(version, token, cfg.app_id, data, mime, label,
                                              context=f"tenant={tenant_id} template={template_id}")

    t = dict(t)
    if header_format(t) == "IMAGE":
        t["header_image_handle"] = handle_for(t.get("header_image_url"), "header")
    if is_carousel(t):
        t["cards"] = [{**c, "image_handle": handle_for(c.get("image_url"), f"card_{i}")}
                      for i, c in enumerate(cards_of(t), start=1)]
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "update public.whatsapp_templates set header_image_handle = %s, cards = %s "
            "where id = %s and tenant_id = app.current_tenant_id()",
            (t.get("header_image_handle"), Jsonb(cards_of(t) if is_carousel(t) else []), template_id))
    return t


def _rollback_claim(settings: Settings, tenant_id: str, user_id: str, template_id: str,
                    reason: str) -> None:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute("update public.whatsapp_templates set status = 'owner_approved' "
                       "where id = %s and status = 'submitting'", (template_id,))
        _event(cursor, template_id, "submit_failed", from_status="submitting",
               to_status="owner_approved", detail={"reason": reason[:300]}, actor=user_id)


def _submission_failed(settings: Settings, tenant_id: str, user_id: str, template_id: str,
                       error: meta_graph.MetaGraphError) -> dict[str, Any]:
    if error.ambiguous:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute("update public.whatsapp_templates set status = 'submit_unknown' "
                           "where id = %s and status = 'submitting'", (template_id,))
            _event(cursor, template_id, "submit_unknown", from_status="submitting",
                   to_status="submit_unknown", detail={"error": error.code_label}, actor=user_id)
        return {"status": "submit_unknown",
                "message": "Meta did not confirm the submission. Use 'Check with Meta' before trying again."}
    _rollback_claim(settings, tenant_id, user_id, template_id, f"{error.code_label}: {error.message}")
    if isinstance(error, meta_graph.UploadSessionError):
        message = ("The image upload step failed inside Samma. Nothing was sent to Meta. "
                   "Try again, or contact support if it keeps happening.")
    elif error.meta_subcode == 2388024:
        message = "Meta already has a template with this name and language. Choose another name."
    else:
        message = f"Meta refused the template: {error.message}"
    return {"status": "owner_approved", "message": message}


def _submission_succeeded(settings: Settings, tenant_id: str, user_id: str, template_id: str,
                          result: dict[str, Any]) -> dict[str, Any]:
    meta_id = str(result.get("id") or "")
    if not re.fullmatch(r"[0-9]{1,32}", meta_id):
        error = meta_graph.MetaGraphError("Meta returned no template id.", 502, ambiguous=True)
        return _submission_failed(settings, tenant_id, user_id, template_id, error)
    meta_status = str(result.get("status") or "PENDING").upper()
    meta_category = str(result.get("category") or "").upper() or None
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute("update public.whatsapp_templates set meta_template_id = %s where id = %s",
                       (meta_id, template_id))
        _apply_meta(cursor, template_id, meta_status, meta_category, None, source="submit",
                    actor=user_id)
    return {"status": META_STATUS_MAP.get(meta_status, "pending"), "message": None}


def _apply_meta(cursor: Any, template_id: str, meta_status: str, meta_category: str | None,
                reason: str | None, *, source: str, actor: str | None = None,
                quality: str | None = None, dedupe_key: str | None = None) -> bool:
    """Record what Meta reported. Returns False for a duplicate webhook delivery."""
    cursor.execute("select status, meta_category from public.whatsapp_templates "
                   "where id = %s and tenant_id = app.current_tenant_id() for update", (template_id,))
    row = cursor.fetchone()
    if row is None:
        return False
    previous, previous_category = row
    if not meta_status:
        return False
    if previous == "archived_local":
        # Archived here is final: Meta's news is kept in the history, nothing else changes,
        # so an archived template can never become sendable again.
        return _event(cursor, template_id, "meta_status", from_status=previous, to_status=previous,
                      detail={"meta_status": meta_status, "category": meta_category,
                              "source": source, "ignored": "archived"},
                      actor=actor, dedupe_key=dedupe_key)
    if previous in EDITABLE:
        # A revision is in progress: Meta's status describes the version Meta holds, not the
        # local edit, which must still be validated, owner-approved and submitted. Record it,
        # but never move the local status (so Meta can never approve unapproved content).
        local = previous
    else:
        local = _local_status(meta_status, previous)
    if not _event(cursor, template_id, "meta_status", from_status=previous, to_status=local,
                  detail={"meta_status": meta_status, "category": meta_category, "reason": reason,
                          "source": source}, actor=actor, dedupe_key=dedupe_key):
        return False
    cursor.execute(
        "update public.whatsapp_templates set meta_status = %s, status = %s, "
        "meta_category = coalesce(%s, meta_category), rejected_reason = %s, "
        "quality_score = coalesce(%s, quality_score), last_synced_at = now() "
        "where id = %s and tenant_id = app.current_tenant_id()",
        (meta_status, local, meta_category if meta_category in ("UTILITY", "MARKETING", "AUTHENTICATION") else None,
         reason if local == "rejected" else None, quality, template_id),
    )
    if meta_category and previous_category and meta_category != previous_category:
        _event(cursor, template_id, "category_changed",
               detail={"from": previous_category, "to": meta_category, "source": source}, actor=actor)
    return True


STUCK_SUBMITTING_SECONDS = 120


def _recover_stuck_submission(settings: Settings, tenant_id: str, user_id: str,
                              template_id: str) -> None:
    """A 'submitting' row whose request outcome was never recorded (for example the process
    stopped mid-request) becomes 'submit_unknown' after two minutes, so "Check with Meta"
    can resolve it. A recent claim is left alone: that request may still be in flight."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "update public.whatsapp_templates set status = 'submit_unknown' where id = %s "
            "and tenant_id = app.current_tenant_id() and status = 'submitting' "
            "and submitted_at < now() - make_interval(secs => %s) returning id",
            (template_id, STUCK_SUBMITTING_SECONDS))
        if cursor.fetchone() is None:
            raise ServiceError("The submission is still in progress. Try again in a minute.", 409)
        _event(cursor, template_id, "submit_unknown", from_status="submitting",
               to_status="submit_unknown", detail={"recovered": True}, actor=user_id)


def refresh_status(settings: Settings, tenant_id: str, user_id: str, template_id: str) -> dict[str, Any]:
    t = get_template(settings, tenant_id, template_id)
    if t["status"] == "archived_local":
        raise ServiceError("This template is archived.", 409)
    if t["status"] == "submitting":
        _recover_stuck_submission(settings, tenant_id, user_id, template_id)
        t = get_template(settings, tenant_id, template_id)
    channel = _channel(settings, tenant_id, str(t["channel_id"]))
    token = _token_for(settings, tenant_id, channel)
    version = settings.whatsapp_graph_api_version
    if t["status"] == "submit_unknown" and not t["meta_template_id"]:
        found = [r for r in meta_graph.find_templates(version, token, channel["waba_id"], t["name"])
                 if r.get("name") == t["name"] and r.get("language") == t["language"]]
        if not found:
            with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
                cursor.execute("update public.whatsapp_templates set status = 'owner_approved' "
                               "where id = %s and status = 'submit_unknown'", (template_id,))
                _event(cursor, template_id, "submit_resolved", from_status="submit_unknown",
                       to_status="owner_approved", detail={"found": False}, actor=user_id)
            return {"status": "owner_approved",
                    "message": "Meta has no such template, so it was not submitted. You can submit it now."}
        result = found[0]
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            _event(cursor, template_id, "submit_resolved", from_status="submit_unknown",
                   detail={"found": True, "meta_template_id": str(result.get("id"))}, actor=user_id)
        return _submission_succeeded(settings, tenant_id, user_id, template_id, result)
    if not t["meta_template_id"]:
        raise ServiceError("This template has not been submitted to Meta.", 409)
    result = meta_graph.get_template(version, token, t["meta_template_id"])
    quality = result.get("quality_score")
    quality = str(quality.get("score")) if isinstance(quality, dict) and quality.get("score") else None
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        _apply_meta(cursor, template_id, str(result.get("status") or "").upper() or "PENDING",
                    str(result.get("category") or "").upper() or None,
                    str(result.get("rejected_reason") or "") or None, source="refresh",
                    actor=user_id, quality=quality)
    return {"status": "refreshed", "message": None}


def revise(settings: Settings, tenant_id: str, user_id: str, template_id: str) -> None:
    """Rejected / paused / approved -> a new draft version (history kept; Meta id kept for edit)."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(_select(cursor) + " where id = %s and tenant_id = app.current_tenant_id() for update",
                       (template_id,))
        t = _row(cursor.fetchone())
        if t is None:
            raise ServiceError("Template not found.", 404)
        if t["status"] not in REVISABLE:
            raise ServiceError("Only a rejected, paused or approved template can be revised.", 409)
        cursor.execute("update public.whatsapp_templates set status = 'draft', version = version + 1, "
                       "approved_by = null, approved_at = null, approved_hash = null where id = %s",
                       (template_id,))
        _event(cursor, template_id, "revised", from_status=t["status"], to_status="draft",
               detail={"version": t["version"] + 1}, actor=user_id)


def archive(settings: Settings, tenant_id: str, user_id: str, template_id: str) -> None:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute("select status from public.whatsapp_templates where id = %s "
                       "and tenant_id = app.current_tenant_id() for update", (template_id,))
        row = cursor.fetchone()
        if row is None:
            raise ServiceError("Template not found.", 404)
        if row[0] in ("submitting", "submit_unknown"):
            raise ServiceError("Resolve the submission with Meta before archiving.", 409)
        cursor.execute("update public.whatsapp_templates set status = 'archived_local' where id = %s",
                       (template_id,))
        _event(cursor, template_id, "archived", from_status=row[0], to_status="archived_local",
               actor=user_id)


# --------------------------------------------------------------------------- webhook
def handle_webhook(settings: Settings, payload: Any) -> int:
    """Apply message_template_status_update / template_category_update. Returns rows changed.

    The account id (``entry[].id``) resolves to a tenant only when exactly one tenant has it;
    only that tenant's templates with the reported Meta id are touched. Never infers status.
    """
    changed = 0
    entries = payload.get("entry") if isinstance(payload, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        waba_id = str(entry.get("id") or "")
        for change in entry.get("changes") or []:
            if not isinstance(change, dict):
                continue
            field_name = change.get("field")
            value = change.get("value") if isinstance(change.get("value"), dict) else {}
            if field_name not in ("message_template_status_update", "template_category_update"):
                continue
            meta_id = str(value.get("message_template_id") or "")
            if not re.fullmatch(r"[0-9]{1,32}", meta_id) or not re.fullmatch(r"[0-9]{1,32}", waba_id):
                continue
            tenant_id = _tenant_for_waba(settings, waba_id)
            if tenant_id is None:
                continue
            dedupe = hashlib.sha256(json.dumps({"w": waba_id, "f": field_name, "v": value},
                                               sort_keys=True).encode()).hexdigest()
            approved_now = False
            confirmed_category: str | None = None
            with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
                cursor.execute(
                    "select t.id, c.waba_id from public.whatsapp_templates t join public.tenant_channels c "
                    "on c.id = t.channel_id and c.tenant_id = t.tenant_id "
                    "where t.meta_template_id = %s and t.tenant_id = app.current_tenant_id()", (meta_id,))
                found = cursor.fetchone()
                if found is None or str(found[1]) != waba_id:
                    continue
                template_id = str(found[0])
                if field_name == "message_template_status_update":
                    event = str(value.get("event") or "").upper()
                    if _apply_meta(cursor, template_id, event,
                                   str(value.get("message_template_category") or "").upper() or None,
                                   str(value.get("reason") or "") or None, source="webhook",
                                   dedupe_key=dedupe):
                        changed += 1
                        approved_now = event == "APPROVED"
                        # Only a category carried by this very webhook counts as Meta's answer;
                        # the one stored at submit time is not a confirmation.
                        confirmed_category = (str(value.get("message_template_category") or "").upper()
                                              or None)
                else:
                    new_category = str(value.get("new_category") or "").upper()
                    if new_category in ("UTILITY", "MARKETING", "AUTHENTICATION"):
                        cursor.execute("select meta_category, status from public.whatsapp_templates "
                                       "where id = %s", (template_id,))
                        before, current_status = cursor.fetchone()
                        if current_status == "archived_local":  # history only (see _apply_meta)
                            _event(cursor, template_id, "category_changed", detail={
                                "from": before, "to": new_category, "source": "webhook",
                                "ignored": "archived"}, dedupe_key=dedupe)
                            continue
                        if _event(cursor, template_id, "category_changed", detail={
                                "from": before, "to": new_category,
                                "correct_category": value.get("correct_category"), "source": "webhook"},
                                dedupe_key=dedupe):
                            cursor.execute("update public.whatsapp_templates set meta_category = %s, "
                                           "last_synced_at = now() where id = %s", (new_category, template_id))
                            changed += 1
                            confirmed_category = new_category
            if approved_now or confirmed_category:
                # Committed above. An approved starter template (T1042) whose category is known and
                # unchanged is handed to its automation (auto_assign re-checks everything); this
                # never raises and never changes whether the webhook is acknowledged.
                from . import starter_templates  # noqa: PLC0415 - avoid an import cycle

                starter_templates.auto_assign(settings, tenant_id, template_id,
                                              confirmed_category=confirmed_category)
                # T1061: a "Run a promotion" waiting on this template starts through the broadcast
                # pipeline now that Meta approved it (never raises).
                from . import promotions  # noqa: PLC0415

                promotions.advance_for_template(settings, tenant_id, template_id)
    return changed


def _tenant_for_waba(settings: Settings, waba_id: str) -> str | None:
    from saas.db import connect  # noqa: PLC0415

    try:
        conn = connect(settings.app_database_url)
    except Exception:  # noqa: BLE001
        return None
    try:
        with conn.cursor() as cursor:
            cursor.execute("select app.resolve_tenant_by_waba(%s)", (waba_id,))
            row = cursor.fetchone()
        conn.commit()
    except Exception:  # noqa: BLE001 - 0055 missing or DB error: ignore the event
        conn.rollback()
        return None
    finally:
        conn.close()
    return str(row[0]) if row and row[0] else None


# --------------------------------------------------------------------------- window + consent
WINDOW_HOURS = 24


def window_state(settings: Settings, tenant_id: str, conversation_id: str) -> dict[str, Any]:
    """Customer-service window: open for 24h after the customer's LAST inbound message.

    Inside it any message may be sent; outside it only an approved template.
    """
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select max(created_at), now() from public.messages where conversation_id = %s "
            "and tenant_id = app.current_tenant_id() and direction = 'inbound' "
            "and (payload ->> 'imported_from') is distinct from 'history'", (conversation_id,))
        last_inbound, now = cursor.fetchone()
    return window_from(last_inbound, now)


def window_from(last_inbound: Any, now: Any) -> dict[str, Any]:
    """Pure rule: open until exactly 24 hours after the last inbound message."""
    if last_inbound is None:
        return {"open": False, "last_inbound_at": None, "closes_at": None}
    from datetime import timedelta  # noqa: PLC0415

    closes = last_inbound + timedelta(hours=WINDOW_HOURS)
    return {"open": now < closes, "last_inbound_at": last_inbound, "closes_at": closes}


def consent_state(settings: Settings, tenant_id: str, customer_id: str) -> dict[str, str | None]:
    """Latest recorded consent per category (None = nothing recorded)."""
    state: dict[str, str | None] = {"UTILITY": None, "MARKETING": None}
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(
                "select distinct on (category) category, status from public.customer_messaging_consents "
                "where customer_id = %s and tenant_id = app.current_tenant_id() "
                "order by category, recorded_at desc, (status = 'opted_out') desc, id", (customer_id,))
            for category, status in cursor.fetchall():
                state[category] = status
    except Exception as error:  # noqa: BLE001
        if not _schema_missing(error):
            raise
    return state


def record_consent(settings: Settings, tenant_id: str, user_id: str, customer_id: str,
                   category: str, status: str, source: str) -> None:
    if category not in CATEGORIES or status not in ("opted_in", "opted_out"):
        raise ServiceError("Invalid consent choice.", 400)
    source = (source or "").strip()
    if not 3 <= len(source) <= 300:
        raise ServiceError("Say how the customer gave or withdrew consent (3-300 characters).", 400)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        # Bookings D-3 / D-10: a phone-only contact (added by staff, never messaged us on
        # WhatsApp) cannot have consent recorded; it is asked for after their first message.
        cursor.execute("select identity_kind from public.customers where id = %s "
                       "and tenant_id = app.current_tenant_id()", (customer_id,))
        found = cursor.fetchone()
        if found is not None and found[0] != "whatsapp":
            raise ServiceError("This contact has not messaged you on WhatsApp yet, so consent "
                               "cannot be recorded for them.", 409)
        cursor.execute(
            "insert into public.customer_messaging_consents (tenant_id, customer_id, category, status, "
            "source, recorded_by) values (app.current_tenant_id(), %s, %s, %s, %s, %s)",
            (customer_id, category, status, source, user_id))


def send_blocker(template: dict[str, Any], *, conversation_channel_id: str,
                 consent: dict[str, str | None]) -> str | None:
    """Why this template may not be sent to this customer now (None = allowed)."""
    if template["status"] != "approved" or template.get("meta_status") not in SENDABLE_META:
        return "Only a template Meta has approved can be sent."
    if str(template["channel_id"]) != str(conversation_channel_id):
        return "This template belongs to a different WhatsApp number than this conversation."
    # Any recorded opt-out (for any category) blocks every template: the customer said stop.
    if any(value == "opted_out" for value in consent.values()):
        return "The customer opted out of these messages."
    category = template.get("meta_category") or template["category"]
    if category == "MARKETING":
        if consent.get("MARKETING") != "opted_in":
            return "Marketing messages need the customer's recorded opt-in."
        return None
    # Every other category (utility, or one Meta re-categorised, e.g. AUTHENTICATION) needs the
    # customer's recorded opt-in to updates: Meta's opt-in policy covers all business-initiated
    # messages (owner decision CONSENT-3).
    if consent.get("UTILITY") != "opted_in":
        return "Order updates need the customer's recorded opt-in."
    return None


def send_values(template: dict[str, Any], form: dict[str, Any]) -> dict[str, str]:
    names = all_placeholders(template)
    values = {}
    for name in names:
        value = str(form.get(f"var_{name}") or "").strip()
        if not value:
            raise ServiceError(f"Fill in {name}.", 400)
        if "\n" in value or len(value) > 1024:
            raise ServiceError(f"{name} must be a single line.", 400)
        values[name] = value
    return values


def record_template_send(settings: Settings, *, tenant_id: str, channel_id: str,
                         conversation_id: str, actor_user_id: str, template: dict[str, Any],
                         values: dict[str, str]) -> dict[str, Any]:
    """Record the outbound template row (staff takes over, as for a staff reply)."""
    from . import customers  # noqa: PLC0415

    preview = render_preview(template, values)
    text = plain_text(preview)
    return customers.add_staff_reply(
        settings, tenant_id=tenant_id, channel_id=channel_id, conversation_id=conversation_id,
        actor_user_id=actor_user_id, body_text=text, message_type="template",
        payload={"template": {"id": str(template["id"]), "name": template["name"],
                              "language": template["language"], "values": values}})


# --------------------------------------------------------------------------- drafting
STARTERS: dict[str, dict[str, Any]] = {
    "order_update": {
        "label": "Order update",
        "name": "order_update",
        "category": "UTILITY",
        "header_text": "Order update",
        "body_text": ("Hello {{customer_name}}, your order {{order_reference}} is ready. "
                      "Reply to this message if you have any questions about your order."),
        "footer_text": None,
        "variables": [{"name": "customer_name", "example": "Amina", "description": "Customer's first name"},
                      {"name": "order_reference", "example": "ORD-1042", "description": "Order number"}],
    },
    "quotation_follow_up": {
        "label": "Quotation follow-up",
        "name": "quotation_follow_up",
        "category": "UTILITY",
        "header_text": None,
        "body_text": ("Hello {{customer_name}}, your quotation {{quotation_number}} is still available. "
                      "Reply here if you would like to confirm it or change anything."),
        "footer_text": None,
        "variables": [{"name": "customer_name", "example": "Amina", "description": "Customer's first name"},
                      {"name": "quotation_number", "example": "Q-2026-118", "description": "Quotation number"}],
    },
    "payment_reminder": {
        "label": "Payment reminder",
        "name": "payment_reminder",
        "category": "UTILITY",
        "header_text": None,
        "body_text": ("Hello {{customer_name}}, this is a reminder that payment for your order "
                      "{{order_reference}} is due on {{due_date}}. Reply here if you have already paid."),
        "footer_text": None,
        "variables": [{"name": "customer_name", "example": "Amina", "description": "Customer's first name"},
                      {"name": "order_reference", "example": "ORD-1042", "description": "Order number"},
                      {"name": "due_date", "example": "12 December", "description": "Payment due date"}],
    },
    "appointment_reminder": {
        "label": "Appointment reminder",
        "name": "appointment_reminder",
        "category": "UTILITY",
        "header_text": None,
        "body_text": ("Hello {{customer_name}}, this is a reminder of your appointment on "
                      "{{appointment_date}} at {{appointment_time}}. Reply here if you need to change it."),
        "footer_text": None,
        "variables": [{"name": "customer_name", "example": "Amina", "description": "Customer's first name"},
                      {"name": "appointment_date", "example": "12 December", "description": "Date"},
                      {"name": "appointment_time", "example": "10:00", "description": "Time"}],
    },
    "restock_notification": {
        "label": "Back in stock (marketing)",
        "name": "back_in_stock",
        # Meta treats alerts about items a customer asked to track as MARKETING "even if
        # requested by users" (template categorization guidelines). Sent only to customers who
        # tapped "Yes, notify me" for that product (automations: restock).
        "category": "MARKETING",
        "header_text": None,
        "body_text": ("Hello {{customer_name}}, good news: {{product_name}} is available again at "
                      "{{business_name}}. Reply to this message if you would like to order."),
        "footer_text": "Reply STOP to opt out",
        "variables": [{"name": "customer_name", "example": "Amina", "description": "Customer's first name"},
                      {"name": "product_name", "example": "Chocolate Fudge Cake", "description": "Product"},
                      {"name": "business_name", "example": "Amani Crafts", "description": "Your business name"}],
    },
    "seasonal_offer": {
        "label": "Seasonal offer (marketing)",
        "name": "seasonal_offer",
        "category": "MARKETING",
        "header_text": "This week's offer",
        "body_text": ("Hello {{customer_name}}, this week we have a special offer: {{offer_details}}. "
                      "Reply to this message to order."),
        "footer_text": "Reply STOP to opt out",
        "variables": [{"name": "customer_name", "example": "Amina", "description": "Customer's first name"},
                      {"name": "offer_details", "example": "10% off all orders above 2,000", "description": "The offer"}],
    },
}

#: Not a gallery starter and not tied to an automation: the standard UTILITY template Samma uses
#: to reach a business's OWN staff phone when that phone's 24-hour window is closed (handover and
#: hot lead alerts). Set up behind the scenes by ``starter_templates.ensure_staff_alert``.
STAFF_ALERT_STARTER: dict[str, Any] = {
    "label": "Staff alert",
    "name": "staff_alert",
    "category": "UTILITY",
    "header_text": None,
    "body_text": ("A customer {{customer_name}} asked for help: {{reason}}. "
                  "Open Samma to reply."),
    "footer_text": None,
    "variables": [{"name": "customer_name", "example": "Amina", "description": "Customer's name"},
                  {"name": "reason", "example": "wants to speak to a person",
                   "description": "Why the customer needs the team"}],
}

_BOOKING_EXAMPLES = {
    "customer_name": ("Amina", "Customer's first name"),
    "business_name": ("Amani Salon", "Your business name"),
    "service_name": ("Haircut", "Service booked"),
    "staff_name": ("Tina", "Specialist"),
    "appointment_date": ("Sat 14 Dec", "Appointment date"),
    "appointment_time": ("2:30 PM", "Appointment time"),
    "booking_reference": ("BK-7Q2M4X", "Booking reference"),
    "booking_count": ("4", "Bookings that day"),
    "schedule": ("9:00 AM Haircut (Amina); 11:30 AM Braids (Wanjiru)", "The day's bookings"),
}


def _booking_variables(*names: str) -> list[dict[str, str]]:
    return [{"name": n, "example": _BOOKING_EXAMPLES[n][0], "description": _BOOKING_EXAMPLES[n][1]}
            for n in names]


#: Bookings Phase 3a starters (offered only to tenants whose Bookings area is on). They follow up
#: a specific booking and promote nothing, so they are UTILITY. Sent only to customers who opted in.
#: (The Phase 5b follow-up and rebook starters at the end are the exception: MARKETING.)
BOOKING_STARTERS: dict[str, dict[str, Any]] = {
    "booking_confirmation": {
        "label": "Booking confirmation",
        "name": "booking_confirmation",
        "category": "UTILITY",
        "header_text": None,
        "body_text": ("Hello {{customer_name}}, your booking at {{business_name}} is confirmed: "
                      "{{service_name}} on {{appointment_date}} at {{appointment_time}}. "
                      "Your reference is {{booking_reference}}. Reply here if you need to change it."),
        "footer_text": None,
        "variables": _booking_variables("customer_name", "business_name", "service_name",
                                        "appointment_date", "appointment_time", "booking_reference"),
    },
    "booking_reminder": {
        "label": "Booking reminder",
        "name": "booking_reminder",
        "category": "UTILITY",
        "header_text": None,
        "body_text": ("Hello {{customer_name}}, this is a reminder of your {{service_name}} "
                      "appointment at {{business_name}} on {{appointment_date}} at "
                      "{{appointment_time}}. Reply here if you need to change it."),
        "footer_text": None,
        "variables": _booking_variables("customer_name", "service_name", "business_name",
                                        "appointment_date", "appointment_time"),
    },
    "booking_cancelled": {
        "label": "Booking cancelled",
        "name": "booking_cancelled",
        "category": "UTILITY",
        "header_text": None,
        "body_text": ("Hello {{customer_name}}, your {{service_name}} booking on {{appointment_date}} "
                      "at {{appointment_time}} (reference {{booking_reference}}) has been cancelled. "
                      "Reply here if you would like to book another time."),
        "footer_text": None,
        "variables": _booking_variables("customer_name", "service_name", "appointment_date",
                                        "appointment_time", "booking_reference"),
    },
    "booking_rescheduled": {
        "label": "Booking moved",
        "name": "booking_rescheduled",
        "category": "UTILITY",
        "header_text": None,
        "body_text": ("Hello {{customer_name}}, your {{service_name}} booking has moved to "
                      "{{appointment_date}} at {{appointment_time}}. Your reference is still "
                      "{{booking_reference}}. Reply here if this time does not suit you."),
        "footer_text": None,
        "variables": _booking_variables("customer_name", "service_name", "appointment_date",
                                        "appointment_time", "booking_reference"),
    },
    # Phase 3b (0061): to the business's own specialists, at their verified numbers.
    "booking_staff_new_booking": {
        "label": "New booking (to staff)",
        "name": "booking_staff_new_booking",
        "category": "UTILITY",
        "header_text": None,
        "body_text": ("Hello {{staff_name}}, you have a new booking at {{business_name}}: "
                      "{{service_name}} for {{customer_name}} on {{appointment_date}} at "
                      "{{appointment_time}}. Reference {{booking_reference}}."),
        "footer_text": None,
        "variables": _booking_variables("staff_name", "business_name", "service_name",
                                        "customer_name", "appointment_date", "appointment_time",
                                        "booking_reference"),
    },
    "booking_staff_daily_schedule": {
        "label": "Daily schedule (to staff)",
        "name": "booking_staff_daily_schedule",
        "category": "UTILITY",
        "header_text": None,
        "body_text": ("Good morning {{staff_name}}, your {{business_name}} schedule for "
                      "{{appointment_date}} has {{booking_count}} bookings: {{schedule}}. "
                      "Check the dashboard for any changes."),
        "footer_text": None,
        "variables": _booking_variables("staff_name", "business_name", "appointment_date",
                                        "booking_count", "schedule"),
    },
    # Phase 5b (0063): marketing messages after a completed appointment. MARKETING category: sent
    # only to customers with a recorded MARKETING opt-in, always as an approved template.
    "booking_followup": {
        "label": "Post-appointment follow-up",
        "name": "booking_followup",
        "category": "MARKETING",
        "header_text": None,
        "body_text": ("Hello {{customer_name}}, thank you for visiting {{business_name}} for your "
                      "{{service_name}}. We hope you enjoyed it. Reply here if you have any "
                      "feedback or would like to book again."),
        "footer_text": "Reply STOP to opt out",
        "variables": _booking_variables("customer_name", "business_name", "service_name"),
    },
    "booking_rebook": {
        "label": "Rebooking reminder",
        "name": "booking_rebook",
        "category": "MARKETING",
        "header_text": None,
        "body_text": ("Hello {{customer_name}}, it has been a while since your {{service_name}} at "
                      "{{business_name}}. Reply here when you would like to book your next "
                      "appointment."),
        "footer_text": "Reply STOP to opt out",
        "variables": _booking_variables("customer_name", "service_name", "business_name"),
    },
}


DRAFT_PROMPT = """You draft WhatsApp Business message templates for a small business.
Return ONLY a JSON object with keys: name, header_text, body_text, footer_text, variables.
Rules (Meta's):
- name: lowercase letters, numbers and underscores only.
- header_text: optional, at most 60 characters, plain text, at most one variable.
- body_text: at most 1024 characters; may not start or end with a variable; no two variables
  side by side; no link shorteners; clear, polite, specific.
- footer_text: optional, at most 60 characters, no variables.
- Variables are NAMED: {{customer_name}} style, lowercase with underscores.
- variables: list of {"name", "example", "description"}; every variable used needs a
  realistic, fictional example.
- A UTILITY message must follow up a specific order, quotation, booking or payment and must not
  promote anything. If the purpose is promotional, write it as MARKETING and add an opt-out footer.
Never invent prices, discounts or facts that the owner did not give you."""


def draft_with_ai(provider: Any, purpose: str, business_name: str, category_hint: str) -> dict[str, Any]:
    """AI proposal -> fields; the caller still validates and recommends the category itself."""
    from saas.bot import BotResponseRequest  # noqa: PLC0415

    purpose = (purpose or "").strip()[:600]
    if len(purpose) < 5:
        raise ServiceError("Describe what the message is for.", 400)
    if provider is None:
        raise ServiceError("The AI drafting assistant is not configured. Start from a starter draft.", 503)
    request = BotResponseRequest(
        system_prompt=DRAFT_PROMPT, history=(), channel="template_drafting", safe_test_mode=True,
        customer_message=json.dumps({"business": business_name[:120], "purpose": purpose,
                                     "preferred_category": category_hint}),
    )
    try:
        raw = provider.generate(request)
    except Exception as error:  # noqa: BLE001
        raise ServiceError("The AI assistant is unavailable right now. Start from a starter draft.", 503) from error
    match = re.search(r"\{.*\}", raw or "", re.S)
    try:
        data = json.loads(match.group(0)) if match else None
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("body_text"), str):
        raise ServiceError("The AI assistant returned an unusable draft. Try again or use a starter.", 502)

    def text(key: str, limit: int) -> str | None:
        value = data.get(key)
        return str(value).strip()[:limit] or None if isinstance(value, str) else None

    variables = []
    for item in data.get("variables") or []:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            variables.append({"name": item["name"][:64], "example": str(item.get("example") or "")[:200],
                              "description": str(item.get("description") or "")[:200]})
    name = re.sub(r"[^a-z0-9_]", "_", (text("name", 512) or "new_template").lower()).strip("_") or "new_template"
    fields = {"name": name, "header_text": text("header_text", 200), "body_text": text("body_text", 2000) or "",
              "footer_text": text("footer_text", 200), "variables": variables}
    fields["category"], fields["category_reason"] = recommend_category(
        fields["header_text"], fields["body_text"], fields["footer_text"])
    return fields


TEMPLATE_FIELDS = ("message_template_status_update", "template_category_update")


def is_template_webhook(payload: Any) -> bool:
    entries = payload.get("entry") if isinstance(payload, dict) else None
    return any(isinstance(change, dict) and change.get("field") in TEMPLATE_FIELDS
               for entry in (entries if isinstance(entries, list) else []) if isinstance(entry, dict)
               for change in (entry.get("changes") or []))
