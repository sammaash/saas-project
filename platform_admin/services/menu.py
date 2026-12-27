"""Tenant-scoped WhatsApp menu for customer self-service.

The menu is a thin layer over the services that already exist:

* catalogue data comes from ``TenantAdmin.list_catalogue()``;
* order status is looked up by order number *and* the sender's WhatsApp identity;
* FAQs come from ``tenant_settings.configuration.knowledge_base.faqs``;
* staff assistance reuses the durable handover store.

**State is carried in the action id, not persisted.** Every tap is
``m1.<step>.<arg>.<expiry>``. Nothing is written per conversation, so the menu works on a
database that has not applied migration 0035 and one conversation's menu cannot leak into
another. The tenant always comes from the resolved channel, and every argument is
re-validated against the current tenant's data before use.

The menu is disabled unless ``tenant_settings.configuration.menu.enabled`` is ``true``.
``configuration`` is the documented catch-all JSONB for new settings (0006), so enabling it
needs no schema change.

``Request a Quotation`` is advertised only when the tenant has *also* set
``configuration.quotations.enabled`` to ``true`` (section I of the rules tab). A tenant
without that opt-in gets the six other options, because the quotation handler would only
have to refuse the request.
"""

from __future__ import annotations

import json
import logging
import hashlib
import copy
import dataclasses
import re
import time
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from saas import plans as plan_service
from saas import quotations as quotation_service
from saas.catalogue import CatalogueService
from saas.tenant_admin import tenant_admin

from ..config import Settings
from . import booking_flow
from . import catalogue_match
from . import conversation_control
from . import handover as handover_service
from . import whatsapp_catalogue
from . import product_images

logger = logging.getLogger("platform_admin.menu")

MENU_TTL_SECONDS = 1800
CLOCK_SKEW_SECONDS = 60
ACTION_PREFIX = "m1"
MAX_LIST_ROWS = 10

STEPS = frozenset(
    {
        "main",
        "option",
        "browse",
        "cat",
        "prod",
        "opt",
        "order",
        "my_order",
        "quote",
        "book",
        "my_booking",
        "delivery",
        "faqs",
        "faq",
        "staff",
        "more",
        "similar",
        "flow",
        # T1102: "look for products" button of a Flow business: opens the Flow, old list as fallback.
        "fbrowse",
        # T1094: build a quotation with taps (see menu_quote.py).
        "qty",
        "qmore",
        "qadd",
        "qget",
        "qchg",
        "qrm",
        "qnew",
        # T1099: Place order after a quotation (see quote_order.py).
        "qop",
        "qof",
        "qcl",
        # T1103: Find my part ends in Place order; the old-list question (see single_order.py).
        "dop",
        "dof",
        "fso",
        "fsa",
        "fsm",
    }
)

#: T1094: the taps owned by ``menu_quote`` (kept in step with ``menu_quote.STEPS``).
_QUOTE_STEPS = frozenset({"qty", "qmore", "qadd", "qget", "qchg", "qrm", "qnew"})
#: T1099: the taps owned by ``quote_order`` (kept in step with ``quote_order.STEPS``).
_ORDER_STEPS = frozenset({"qop", "qof", "qcl", "dop", "dof", "fso", "fsa", "fsm"})
OTHER_CATEGORY = "other-products"
PAGE_SIZE = 9

ORDER_COMMAND_RE = re.compile(r"^order\s+([A-Za-z0-9][A-Za-z0-9-]{0,39})$", re.IGNORECASE)
ARG_RE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

#: Exact option names accepted as a text fallback. Bare numbers are deliberately absent:
#: "1" is ordinary conversation, not a menu command.
OPTION_ALIASES: dict[str, str] = {
    "browse": "browse",
    "browse products": "browse",
    "products": "browse",
    "place an order": "order",
    "place order": "order",
    "order": "order",
    "order something": "order",
    "my order": "my_order",
    "my orders": "my_order",
    "check my order": "my_order",
    "request a quotation": "quote",
    "request quotation": "quote",
    "request a quote": "quote",
    "get a quotation": "quote",
    "get a quote": "quote",
    "quotation": "quote",
    "quote": "quote",
    "delivery": "delivery",
    "collection": "delivery",
    "delivery & collection": "delivery",
    "delivery and collection": "delivery",
    "faq": "faqs",
    "faqs": "faqs",
    "talk to staff": "staff",
    "staff": "staff",
    "human": "staff",
    "speak to staff": "staff",
}

STATUS_LABELS = {
    "draft": "Draft (not confirmed yet)",
    "pending_payment": "Awaiting payment",
    "confirmed": "Confirmed",
    "in_progress": "In progress",
    "ready": "Ready",
    "completed": "Completed",
    "cancelled": "Cancelled",
}

AVAILABILITY_LABELS = {
    "IN_STOCK": "in stock",
    "MADE_TO_ORDER": "made to order",
    "OUT_OF_STOCK": "out of stock",
}

#: Stable action types understood by the configurable menu. These map to the existing
#: menu implementations; configuration never contains executable code.
MENU_ACTIONS: tuple[str, ...] = (
    "browse_products",
    "place_order",
    "my_order",
    "delivery_collection",
    "faqs",
    "handover",
    "book_appointment",
    "my_booking",
)
ACTION_STEPS: dict[str, str] = {
    "browse_products": "browse",
    "place_order": "order",
    "my_order": "my_order",
    "delivery_collection": "delivery",
    "faqs": "faqs",
    "handover": "staff",
    "book_appointment": "book",
    "my_booking": "my_booking",
}
#: Steps that start the booking flow. They are offered only to tenants that enabled bookings.
BOOKING_STEPS = frozenset({"book", "my_booking"})
BOOKING_ACTIONS = frozenset({"book_appointment", "my_booking"})
#: Older/provisioning documents may use the internal step name as the action.
ACTION_ALIASES: dict[str, str] = {
    "browse": "browse_products",
    "order": "place_order",
    "delivery": "delivery_collection",
    "staff": "handover",
}
OPTION_DESCRIPTIONS: dict[str, str] = {
    "browse_products": "See what we have",
    "place_order": "How to order",
    "my_order": "Check your order",
    "delivery_collection": "Fees and hours",
    "faqs": "Common questions",
    "handover": "Reach a person",
    "book_appointment": "Pick a time that suits you",
    "my_booking": "See, move or cancel",
}
#: Default labels of the booking actions (the builder pre-fills these; never auto-added).
BOOKING_LABELS = {"book_appointment": "Book an appointment", "my_booking": "My booking"}
DEFAULT_WELCOME_MESSAGE = "Main menu:"
#: Lead line of the first-contact menu sent AFTER the reply to a customer's first real message.
FIRST_CONTACT_LEAD = "Here's what else I can help with:"
#: Appended to a long or non-interactive AI reply when the "Menu button" setting is on.
MENU_HINT_LINE = "Reply *Menu* anytime to see options."
MENU_BUTTON_TITLE = "Menu"
MAIN_MENU_HEADER = "Main menu"
#: The "Menu" reply button id. Unlike list/option ids it never expires: it only opens the main
#: menu, and a button on an old reply must still work ("expiry 0" is reserved for this id).
PERMANENT_MAIN_ACTION = "m1.main.-.0"
#: The "Talk to staff" reply button on the honest handover offer (T1056). Like the Menu button it never
#: expires, and it works for a tenant whose menu is switched off: it only starts the staff handover.
PERMANENT_STAFF_ACTION = "m1.staff.-.0"
STAFF_BUTTON_TITLE = "Talk to staff"
MENU_BUTTON_BODY_LIMIT = 1024
#: Exact words (after trim, case and punctuation) that open the main menu. "help me with my
#: order" is NOT one of them: only the whole message counts.
MENU_WORDS: frozenset[str] = frozenset(
    {"menu", "main menu", "options", "start", "help", "msaada", "orodha"}
)
#: Greeting-only messages (first-contact menu without an AI call). Keep this list short and exact.
GREETINGS: frozenset[str] = frozenset(
    {
        "hi", "hello", "hey", "good morning", "good afternoon", "good evening",
        "habari", "niaje", "sasa", "mambo", "hujambo", "jambo",
    }
)
_NON_WORD_RE = re.compile(r"[\W_]+", re.UNICODE)
_REPEAT_RE = re.compile(r"(.)\1{2,}")
MAX_COMMAND_LENGTH = 40


def command_key(text: Any) -> str:
    """Lower-case the text and drop punctuation/emoji and repeated spaces ("Menu!" -> "menu")."""
    value = text if isinstance(text, str) else ""
    if not value or len(value) > MAX_COMMAND_LENGTH * 3:
        return ""
    return _NON_WORD_RE.sub(" ", value.casefold()).strip()


def is_menu_word(text: Any) -> bool:
    """True for the exact menu words (menu, main menu, options, start, help, msaada, orodha)."""
    return command_key(text) in MENU_WORDS


def is_greeting(text: Any) -> bool:
    """True when the whole message is only a greeting ("Hi!", "Good morning", "Habari 👋")."""
    key = command_key(text)
    return bool(key) and _REPEAT_RE.sub(r"\1", key) in GREETINGS
DEFAULT_LANGUAGE = "en"
MAX_MENU_OPTIONS = 10
MAX_MENU_LABEL = 24
MAX_MENU_WELCOME = 300
MENU_OPTION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MENU_LANGUAGE_RE = re.compile(r"^[a-z]{2,3}(?:-[A-Za-z]{2,8})?$")

#: The six historical options, in their historical order. This is both the compatibility
#: default and the initial state exposed by the dashboard builder.
DEFAULT_MENU_OPTIONS: tuple[dict[str, Any], ...] = (
    {"id": "browse_products", "label": "Browse Products",
     "action": "browse_products", "enabled": True, "position": 1},
    {"id": "place_order", "label": "Place an Order",
     "action": "place_order", "enabled": True, "position": 2},
    {"id": "my_order", "label": "My Order",
     "action": "my_order", "enabled": True, "position": 3},
    {"id": "delivery_collection", "label": "Delivery & Collection",
     "action": "delivery_collection", "enabled": True, "position": 4},
    {"id": "faqs", "label": "FAQs",
     "action": "faqs", "enabled": True, "position": 5},
    {"id": "handover", "label": "Talk to Staff",
     "action": "handover", "enabled": True, "position": 6},
)


@dataclass(frozen=True)
class MenuOption:
    id: str
    label: str
    action: str
    enabled: bool
    position: int


@dataclass(frozen=True)
class MenuConfig:
    enabled: bool
    welcome_message: str
    language: str
    options: tuple[MenuOption, ...]
    valid: bool = True
    #: T1052: show the main menu on a customer's first message ever (default off).
    first_contact: bool = False
    #: T1052: add a "Menu" reply button to automated AI text replies (default off).
    menu_button: bool = False


@dataclass(frozen=True)
class Selection:
    step: str
    arg: str | None


@dataclass(frozen=True)
class ParsedAction:
    selection: Selection | None
    expired: bool = False


@dataclass(frozen=True)
class MenuReply:
    """A customer-facing reply plus the native shape to try first.

    ``text`` is always sendable and is the fallback when interactive sending is
    unavailable. ``body`` is the shorter native body (the list/button UI already shows
    the rows), so the fallback text can be complete without duplicating it in the body.
    """

    text: str
    kind: str = "text"
    header: str | None = None
    body: str | None = None
    footer: str | None = None
    buttons: tuple[dict[str, str], ...] = ()
    button_text: str = "Choose"
    sections: tuple[dict[str, Any], ...] = ()
    #: Platform-owned acknowledgement of a request for a person: sent even though
    #: that request has just paused automation (``outbound_dispatch`` ``notice``).
    notice: bool = False
    #: T1055: for ``kind`` "mpm" / "spm" (WhatsApp catalogue messages): what the send needs
    #: (``link``, ``header``, ``sections`` / ``retailer``). ``text`` stays the text fallback.
    commerce: dict[str, Any] | None = None
    #: A product photo (https link) for the header of a ``buttons`` reply. Always ``None``
    #: unless the tenant turned ``configuration.menu.product_photos`` on. Lists cannot carry
    #: an image, so it is ignored for them; ``text`` stays the complete fallback.
    image_url: str | None = None
    #: T1063: extra plain-text messages sent BEFORE this reply (every FAQ at once, or the FAQ
    #: answer followed by the question list). The reply itself is always the last message.
    parts: tuple[str, ...] = ()
    #: T1063: for ``kind == "flow"``: ``{"flow_id": ..., "screen": ...}``. The send path adds an
    #: opaque per-send token; ``button_text`` is the call-to-action and ``body`` the message text.
    flow: dict[str, str] | None = None
    #: T1063: what to send instead when a Flow message is definitely rejected.
    fallback: "MenuReply | None" = None
    #: T1095: the open quotation request is complete enough to continue through the normal
    #: quotation path (``quotation_flow.run``), which prices from the live catalogue and issues
    #: the PDF. ``quote_lead`` is a short sentence put before the question if one is still needed.
    issue_quotation: bool = False
    quote_lead: str = ""
    #: T1099: this reply confirms a placed order, so the marketing consent question is due after it.
    consent_due: bool = False

    @property
    def full_text(self) -> str:
        """Everything the customer receives as text, in order (for the stored conversation)."""
        return "\n\n".join((*self.parts, self.text))


@dataclass(frozen=True)
class MenuSendResult:
    """The outcome of one menu delivery attempt.

    ``uncertain`` means the provider may or may not have accepted the message; it must
    never be reported as sent and must never be retried automatically.
    """

    outcome: str
    wamid: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    #: T1063: set only when a Flow could not be sent and this text/list fallback went instead,
    #: so conversation history records what the customer actually received.
    fallback_reply: "MenuReply | None" = None


@dataclass
class MenuContext:
    settings: Settings
    tenant_id: str
    wa_id: str | None
    document: dict[str, Any]
    channel: dict[str, Any] | None = None
    phone_number_id: str | None = None
    customer: dict[str, Any] | None = None
    conversation: dict[str, Any] | None = None
    message_id: str | None = None


def is_enabled(document: dict[str, Any] | None) -> bool:
    """True only for the explicit ``configuration.menu.enabled: true`` opt-in."""
    if not isinstance(document, dict):
        return False
    configuration = document.get("configuration")
    if not isinstance(configuration, dict):
        return False
    menu = configuration.get("menu")
    return isinstance(menu, dict) and menu.get("enabled") is True


def photos_enabled(document: dict[str, Any] | None) -> bool:
    """True only for the explicit ``configuration.menu.product_photos: true`` opt-in."""
    if not isinstance(document, dict):
        return False
    configuration = document.get("configuration")
    menu = configuration.get("menu") if isinstance(configuration, dict) else None
    return isinstance(menu, dict) and menu.get("product_photos") is True


def _with_photo(ctx: MenuContext, product: dict[str, Any] | None, reply: MenuReply) -> MenuReply:
    """Put the product's photo in the header of a button reply (opt-in; otherwise unchanged)."""
    if reply.kind != "buttons" or not photos_enabled(ctx.document):
        return reply
    url = product_images.product_image_url(product)
    return dataclasses.replace(reply, image_url=url) if url else reply


def first_contact_enabled(document: dict[str, Any] | None) -> bool:
    """True when the menu is enabled, valid and the owner switched on the first-contact menu."""
    config = menu_config(document)
    return config.enabled and config.valid and config.first_contact


def menu_button_enabled(document: dict[str, Any] | None) -> bool:
    """True when the menu is enabled, valid and the owner switched on the "Menu" reply button."""
    config = menu_config(document)
    return config.enabled and config.valid and config.menu_button


FAQ_STYLES = ("one_by_one", "all_at_once")
DEFAULT_FAQ_STYLE = "one_by_one"
FLOW_ID_RE = re.compile(r"^[0-9]{5,32}$")
FLOW_SCREEN_RE = re.compile(r"^[A-Za-z_]{1,40}$")
DEFAULT_FLOW_CTA = "Open"
MAX_FLOW_CTA = 20
DEFAULT_FLOW_BODY = "Explore everything in one place. Tap the button below."
MAX_FLOW_BODY = 1024
DEFAULT_FLOW_LABEL = "Explore"
DEFAULT_FLOW_FIRST_SCREEN = "HOME"
DEFAULT_FLOW_FAQ_SCREEN = "FAQ"
TEXT_LIMIT = 4096


def _raw_menu(document: dict[str, Any] | None) -> dict[str, Any]:
    configuration = document.get("configuration") if isinstance(document, dict) else None
    raw = configuration.get("menu") if isinstance(configuration, dict) else None
    return raw if isinstance(raw, dict) else {}


def faq_style(document: dict[str, Any] | None) -> str:
    """``configuration.menu.faq_style``: ``one_by_one`` (default) or ``all_at_once``.

    Anything else, including a missing key, is the historical one-by-one behaviour.
    """
    value = _raw_menu(document).get("faq_style")
    return value if value in FAQ_STYLES else DEFAULT_FAQ_STYLE


@dataclass(frozen=True)
class FlowConfig:
    flow_id: str
    cta: str
    body: str
    first_screen: str
    faq_screen: str | None
    label: str
    #: T1097: optional Flow screen for "Request a Quotation" / "Add another item" (None = unset).
    quote_screen: str | None = None


def _clean_str(value: Any, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def flow_config(document: dict[str, Any] | None) -> FlowConfig | None:
    """The tenant's WhatsApp Flow settings, or None unless it is switched on with a flow id.

    ``configuration.menu.flow = {enabled, flow_id, cta, body, first_screen, faq_screen, quote_screen,
    label}``.
    Only a stored JSON ``true`` enables it; a flow id must be digits. ``faq_screen`` defaults to
    ``FAQ``; an explicitly blank (or invalid) value means the Flow has no FAQ screen.
    """
    raw = _raw_menu(document).get("flow")
    if not isinstance(raw, dict) or raw.get("enabled") is not True:
        return None
    flow_id = raw.get("flow_id")
    flow_id = flow_id.strip() if isinstance(flow_id, str) else (
        str(flow_id) if isinstance(flow_id, int) and not isinstance(flow_id, bool) else "")
    if not FLOW_ID_RE.fullmatch(flow_id):
        return None
    first = _clean_str(raw.get("first_screen"), 40)
    if not FLOW_SCREEN_RE.fullmatch(first):
        first = DEFAULT_FLOW_FIRST_SCREEN
    if "faq_screen" in raw:
        faq = _clean_str(raw.get("faq_screen"), 40)
        faq_screen = faq if FLOW_SCREEN_RE.fullmatch(faq) else None
    else:
        faq_screen = DEFAULT_FLOW_FAQ_SCREEN
    quote = _clean_str(raw.get("quote_screen"), 40)
    quote_screen = quote if FLOW_SCREEN_RE.fullmatch(quote) else None
    return FlowConfig(
        flow_id=flow_id,
        cta=_clean_str(raw.get("cta"), MAX_FLOW_CTA) or DEFAULT_FLOW_CTA,
        body=_clean_str(raw.get("body"), MAX_FLOW_BODY) or DEFAULT_FLOW_BODY,
        first_screen=first,
        faq_screen=faq_screen,
        label=_clean_str(raw.get("label"), MAX_MENU_LABEL) or DEFAULT_FLOW_LABEL,
        quote_screen=quote_screen,
    )


def quotations_offered(ctx: MenuContext) -> bool:
    """True when this tenant has enabled customer quotations.

    Read from the same settings document the menu gate uses, so the option is only
    advertised when the handler behind it could actually issue a quotation.
    """
    return quotation_service.quotations_enabled((ctx.document or {}).get("configuration"))


def bookings_offered(document: dict[str, Any] | None) -> bool:
    """True when this tenant has enabled bookings (``configuration.bookings.enabled``).

    The booking menu rows are advertised only then, because the flow behind them would
    otherwise have to refuse the customer's tap.
    """
    return booking_flow.enabled((document or {}).get("configuration"))


def booking_step_offered(document: dict[str, Any] | None, step: str) -> bool:
    """True when ``step`` (``book`` / ``my_booking``) is a saved, enabled option of a tenant
    that has bookings on. Anything else is a stale or hidden row."""
    if step not in BOOKING_STEPS or not bookings_offered(document):
        return False
    config = menu_config(document)
    return config.valid and action_enabled(config, step)


def with_menu_enabled(
    document: dict[str, Any] | None, enabled: bool = True
) -> dict[str, Any]:
    """Return a copy of the settings document with only ``menu.enabled`` changed.

    ``update_settings(configuration=...)`` replaces the whole JSONB document, so callers
    must never hand-build a partial one: doing so can erase ``knowledge_base`` or any
    other tenant configuration. This helper preserves every other key.
    """
    merged = copy.deepcopy(document if isinstance(document, dict) else {})
    configuration = merged.get("configuration")
    configuration = dict(configuration) if isinstance(configuration, dict) else {}
    menu = configuration.get("menu")
    menu = dict(menu) if isinstance(menu, dict) else {}
    menu["enabled"] = bool(enabled)
    configuration["menu"] = menu
    merged["configuration"] = configuration
    return merged


def set_enabled(settings: Settings, tenant_id: str, enabled: bool = True) -> dict[str, Any]:
    """Atomically merge ``menu.enabled`` into the tenant's settings document.

    Reading and writing happen in one tenant transaction, so a transient read failure
    cannot turn into a partial write that erases ``knowledge_base`` or other keys.
    """
    with tenant_admin(tenant_id, settings.app_database_url) as admin:
        document = admin.get_settings() or {}
        if not document:
            raise ValueError(
                "Tenant settings are not initialized; refusing to write a menu-only "
                "configuration that could erase other settings."
            )
        merged = with_menu_enabled(document, enabled)
        admin.update_settings(configuration=merged["configuration"])
    return merged


def normalize_menu_option_id(value: str) -> str:
    """Normalize a label-derived id to the persisted lowercase id alphabet.

    Explicit ids from stored documents are never passed through this helper: existing
    valid ids must remain byte-for-byte stable so outstanding taps keep working.
    """
    ascii_value = (
        unicodedata.normalize("NFKD", str(value or ""))
        .encode("ascii", "ignore")
        .decode("ascii")
        .lower()
    )
    normalized = re.sub(r"[^a-z0-9]+", "_", ascii_value)
    normalized = re.sub(r"_+", "_", normalized).strip("_")
    return normalized[:32].rstrip("_")


def menu_option_id_from_label(
    label: str, *, position: int, existing: set[str] | None = None
) -> str:
    """Build a unique, lowercase stable id when an operator leaves the id blank."""
    base = normalize_menu_option_id(label) or f"option_{max(1, int(position))}"
    base = base[:32].rstrip("_") or f"option_{max(1, int(position))}"
    used = existing or set()
    candidate = base
    suffix = 2
    while candidate in used:
        suffix_text = f"_{suffix}"
        stem = base[: 32 - len(suffix_text)].rstrip("_")
        candidate = f"{stem or 'option'}{suffix_text}"
        suffix += 1
    return candidate


def default_menu_options() -> tuple[MenuOption, ...]:
    """The historical six options used when a tenant has no options list."""
    return tuple(
        MenuOption(
            id=entry["id"],
            label=entry["label"],
            action=entry["action"],
            enabled=entry["enabled"],
            position=entry["position"],
        )
        for entry in DEFAULT_MENU_OPTIONS
    )


def _parse_option(raw: Any, *, default_position: int) -> MenuOption | None:
    """Parse one persisted option defensively; invalid options are never executed."""
    if not isinstance(raw, dict):
        return None
    option_id = str(raw.get("id") or raw.get("key") or "").strip()
    label = str(raw.get("label") or raw.get("title") or "").strip()
    action = str(raw.get("action") or raw.get("action_type") or "").strip()
    action = ACTION_ALIASES.get(action, action)
    raw_position = raw.get("position", raw.get("order", default_position))
    try:
        position = int(raw_position)
    except (TypeError, ValueError):
        return None
    raw_enabled = raw.get("enabled", True)
    if isinstance(raw_enabled, bool):
        enabled = raw_enabled
    else:
        enabled = str(raw_enabled).strip().lower() not in (
            "",
            "0",
            "false",
            "no",
            "off",
        )
    if (
        not MENU_OPTION_ID_RE.fullmatch(option_id)
        or not label
        or len(label) > MAX_MENU_LABEL
        or action not in MENU_ACTIONS
        or position < 1
        or position > MAX_MENU_OPTIONS
    ):
        return None
    return MenuOption(
        id=option_id,
        label=label,
        action=action,
        enabled=enabled,
        position=position,
    )


def menu_config(document: dict[str, Any] | None) -> MenuConfig:
    """Return a validated, backward-compatible view of ``configuration.menu``.

    Missing ``options`` means the historical six-option menu. An explicitly empty list
    means no options. Malformed options are retained only as an invalid configuration so
    runtime callers can return a safe error instead of executing an unknown action.
    """
    document = document if isinstance(document, dict) else {}
    configuration = document.get("configuration")
    configuration = configuration if isinstance(configuration, dict) else {}
    raw_menu = configuration.get("menu")
    raw_menu = raw_menu if isinstance(raw_menu, dict) else {}
    enabled = raw_menu.get("enabled") is True
    first_contact = raw_menu.get("first_contact") is True
    menu_button = raw_menu.get("menu_button") is True

    welcome = raw_menu.get("welcome_message", raw_menu.get("welcome"))
    welcome = (
        welcome.strip()
        if isinstance(welcome, str) and welcome.strip()
        else DEFAULT_WELCOME_MESSAGE
    )[:MAX_MENU_WELCOME]
    language = raw_menu.get("language")
    language = (
        language.strip()
        if isinstance(language, str) and language.strip()
        else DEFAULT_LANGUAGE
    )[:16]

    if not isinstance(raw_menu, dict) or "options" not in raw_menu:
        return MenuConfig(enabled, welcome, language, default_menu_options(),
                          first_contact=first_contact, menu_button=menu_button)

    raw_options = raw_menu.get("options")
    if not isinstance(raw_options, list):
        return MenuConfig(enabled, welcome, language, (), valid=False,
                          first_contact=first_contact, menu_button=menu_button)

    options: list[MenuOption] = []
    seen_ids: set[str] = set()
    seen_positions: set[int] = set()
    valid = len(raw_options) <= MAX_MENU_OPTIONS
    for index, raw in enumerate(raw_options):
        option = _parse_option(raw, default_position=index + 1)
        if option is None or option.id in seen_ids or option.position in seen_positions:
            valid = False
            continue
        seen_ids.add(option.id)
        seen_positions.add(option.position)
        options.append(option)
    options.sort(key=lambda option: option.position)
    return MenuConfig(enabled, welcome, language, tuple(options), valid=valid,
                      first_contact=first_contact, menu_button=menu_button)


def action_enabled(config: MenuConfig, step: str) -> bool:
    """True when at least one enabled configured option maps to an internal step."""
    return any(
        option.enabled and ACTION_STEPS.get(option.action) == step
        for option in config.options
    )


def make_option_action(option_id: str, *, now: float | None = None) -> str:
    """A stable action id for a configured option, independent of its label."""
    return make_action("option", option_id, now=now)


def load_document(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """The tenant's settings document, or ``{}`` when unavailable.

    A failure is treated as "menu disabled": the caller falls back to the existing AI
    path rather than failing the webhook.
    """
    try:
        with tenant_admin(tenant_id, settings.app_database_url) as admin:
            return admin.get_settings() or {}
    except Exception:  # noqa: BLE001 - the menu must not break the webhook
        logger.exception("Could not load menu settings for tenant %s", tenant_id)
        return {}


def make_action(step: str, arg: str | None = None, *, now: float | None = None) -> str:
    expiry = int((time.time() if now is None else now) + MENU_TTL_SECONDS)
    return f"{ACTION_PREFIX}.{step}.{arg or '-'}.{expiry}"


def index_token(index: int, value: str) -> str:
    """A list position plus a short digest of what occupied it.

    A bare index would silently point at a different category after the catalogue is
    edited. The digest makes that tap detectably stale instead.
    """
    return f"{index}-{hashlib.sha1(value.encode('utf-8')).hexdigest()[:8]}"


def split_index_token(value: str | None) -> tuple[int, str | None]:
    match = re.fullmatch(r"(\d{1,3})(?:-([0-9a-f]{8}))?", value or "")
    if not match:
        return -1, None
    return int(match.group(1)), match.group(2)


def make_more(kind: str, context: str, offset: int, *, now: float | None = None) -> str:
    return make_action("more", f"{kind}_{context}_{offset}", now=now)


def split_more(value: str | None) -> tuple[str, str, int] | None:
    try:
        kind, rest = (value or "").split("_", 1)
        context, offset_text = rest.rsplit("_", 1)
        return kind, context, int(offset_text)
    except (ValueError, TypeError):
        return None


def _page(items: list[Any], page: int, *, reserve: int = 0) -> tuple[list[Any], int | None]:
    """One page of at most ten rows, reserving the last row for "more" when needed.

    ``reserve`` keeps that many rows free for a fixed row of the caller (T1094: "All categories");
    pages then hold ``PAGE_SIZE - reserve`` products, so a page number always maps to one offset.
    """
    size = PAGE_SIZE - reserve
    offset = max(0, page) * size
    remaining = items[offset:]
    if len(remaining) <= MAX_LIST_ROWS - reserve:
        return remaining, None
    visible = remaining[:size]
    return visible, page + 1


def parse_action(value: Any, *, now: float | None = None) -> ParsedAction:
    """Validate an untrusted interactive id.

    ``ParsedAction(None, expired=False)`` means "not one of ours" and must be ignored.
    ``ParsedAction(None, expired=True)`` means it was ours but its window closed.
    """
    if not isinstance(value, str):
        return ParsedAction(None)
    parts = value.split(".")
    if len(parts) != 4 or parts[0] != ACTION_PREFIX:
        return ParsedAction(None)
    step, arg, expiry_text = parts[1], parts[2], parts[3]
    if step not in STEPS:
        return ParsedAction(None)
    if arg != "-" and not ARG_RE.fullmatch(arg):
        return ParsedAction(None)
    try:
        expiry = int(expiry_text)
    except ValueError:
        return ParsedAction(None)
    if value == PERMANENT_MAIN_ACTION:
        return ParsedAction(Selection("main", None))
    if value == PERMANENT_STAFF_ACTION:
        return ParsedAction(Selection("staff", None))
    current = int(time.time() if now is None else now)
    if expiry < current - CLOCK_SKEW_SECONDS:
        return ParsedAction(None, expired=True)
    if expiry > current + MENU_TTL_SECONDS + CLOCK_SKEW_SECONDS:
        return ParsedAction(None)
    return ParsedAction(Selection(step, None if arg == "-" else arg))


def _text(text: str, *, header: str | None = None, footer: str | None = None) -> MenuReply:
    return MenuReply(text=text, header=header, footer=footer)


def _buttons(
    text: str,
    buttons: list[dict[str, str]],
    *,
    header: str | None = None,
    body: str | None = None,
    footer: str | None = None,
) -> MenuReply:
    return MenuReply(
        text=text,
        kind="buttons",
        header=header,
        body=body or text,
        footer=footer,
        buttons=tuple(buttons),
    )


def _list(
    text: str,
    sections: list[dict[str, Any]],
    *,
    header: str | None = None,
    body: str | None = None,
    footer: str | None = None,
    button_text: str = "Choose",
) -> MenuReply:
    return MenuReply(
        text=text,
        kind="list",
        header=header,
        body=body or text,
        footer=footer,
        sections=tuple(sections),
        button_text=button_text,
    )


#: The quotation row, offered only to tenants that have enabled customer quotations. It is
#: deliberately not part of ``configuration.menu``: "quote" is not a configurable action, so
#: the menu builder can never store, disable or reorder it.
QUOTATION_MENU_OPTION = ("quote", "Request a Quotation", "Get a written price")


def main_menu(
    document: dict[str, Any] | None = None,
    *,
    now: float | None = None,
    quotations_enabled: bool = False,
    bookings_enabled: bool = False,
    lead: str | None = None,
    flow_row: bool = True,
) -> MenuReply:
    """Build the configured main menu, or the historical default when none is saved.

    ``quotations_enabled`` is the tenant's saved ``configuration.quotations.enabled``
    opt-in. A tenant that has not enabled quotations is never shown the quotation row:
    offering an option whose handler could only refuse it wastes a customer's tap. When
    it is shown, the row goes after the configured "My Order" option (or at the end when
    that option is absent), so enabling it never renumbers the options a customer
    already knows.
    """
    config = menu_config(document)
    if not config.valid:
        return _text(
            "The saved menu configuration is invalid. Please ask the team to update it."
        )
    options = [
        option
        for option in config.options
        if option.enabled
        and (bookings_enabled or option.action not in BOOKING_ACTIONS)
    ]
    if not options:
        return _text(
            f"{config.welcome_message}\n\nNo menu options are currently available."
        )
    entries: list[tuple[str, str, str]] = [
        (
            make_option_action(option.id, now=now),
            option.label,
            OPTION_DESCRIPTIONS.get(option.action, "Choose this option"),
        )
        for option in options
    ]
    # WhatsApp lists hold 10 rows. Configured rows always win: the auto-added quotation row
    # is the one dropped when there is no room for it.
    if quotations_enabled and len(entries) < MAX_MENU_OPTIONS:
        step, label, description = QUOTATION_MENU_OPTION
        position = next(
            (
                index + 1
                for index, option in enumerate(options)
                if option.action == "my_order"
            ),
            len(entries),
        )
        quote_flow = flow_config(document)
        if quote_flow is not None and quote_flow.quote_screen:
            # T1097: with a quotation Flow screen the row goes directly before "Talk to Staff".
            position = next(
                (index for index, option in enumerate(options) if option.action == "handover"),
                position,
            )
        entries.insert(position, (make_action(step, None, now=now), label, description))
    flow = flow_config(document) if flow_row else None
    if flow is not None:
        # T1063: the opt-in "Explore" row always leads the list. A WhatsApp list holds ten rows,
        # so when the menu is already full a slot is reserved: the quotation row goes first
        # (customers can still ask for a quote by typing), else the last option. Bot Studio
        # refuses to enable the Flow on a full menu, so this only covers stale saved data.
        while len(entries) >= MAX_LIST_ROWS:
            drop = next((i for i, e in enumerate(entries)
                         if e[1] == QUOTATION_MENU_OPTION[1]), len(entries) - 1)
            logger.warning("Menu full; dropping row %r to keep the Flow row", entries[drop][1])
            del entries[drop]
        entries.insert(0, (make_action("flow", None, now=now), flow.label, "Open it in WhatsApp"))
    rows = [
        {"id": action_id, "title": title, "description": description}
        for action_id, title, description in entries
    ]
    first_line = lead if lead else config.welcome_message
    lines = [first_line]
    for position, (_, title, _) in enumerate(entries, start=1):
        lines.append(f"{position}. {title}")
    lines.extend(
        [
            "",
            f"Reply with an option name (for example: {entries[0][1]}), or reply "
            "MENU for this list.",
        ]
    )
    return _list(
        "\n".join(lines),
        [{"title": "Menu", "rows": rows}],
        header=MAIN_MENU_HEADER,
        body=(lead[:MAX_MENU_WELCOME] if lead else "Choose an option below."),
        footer="Reply MENU for this menu",
        button_text="Choose",
    )


def is_main_menu_reply(reply: MenuReply | None) -> bool:
    """True when ``reply`` is the main menu list (not a sub-menu or a text reply)."""
    return (
        reply is not None
        and reply.kind == "list"
        and reply.header == MAIN_MENU_HEADER
    )


def first_contact_menu(
    document: dict[str, Any] | None, *, greeting_only: bool, quotations_enabled: bool = False
) -> MenuReply:
    """The main menu for a customer's first message ever.

    A greeting-only message gets the menu with its configured welcome text; a message that was
    answered first gets the menu as a second message with a short lead line (or the configured
    welcome text when the owner set one).
    """
    config = menu_config(document)
    configured = config.welcome_message != DEFAULT_WELCOME_MESSAGE
    lead = config.welcome_message if (greeting_only or configured) else FIRST_CONTACT_LEAD
    return main_menu(
        document,
        quotations_enabled=quotations_enabled,
        bookings_enabled=bookings_offered(document),
        lead=lead,
    )


def _bottom_buttons(*, include_browse: bool = False, include_faqs: bool = False) -> list[dict[str, str]]:
    """At most three escape hatches, in a stable order."""
    buttons: list[dict[str, str]] = []
    if include_browse:
        buttons.append({"id": make_action("browse"), "title": "Browse more"})
    if include_faqs:
        buttons.append({"id": make_action("faqs"), "title": "More FAQs"})
    buttons.append({"id": make_action("staff"), "title": "Talk to staff"})
    buttons.append({"id": make_action("main"), "title": "Main menu"})
    return buttons[:3]


def _configured_option(
    config: MenuConfig, text: str, *, bookings: bool = True
) -> MenuOption | None:
    """The enabled option whose label was typed. Booking rows are not typeable while the
    tenant has bookings off (they are hidden then, so ordinary chat is left alone)."""
    normalized = text.strip().casefold()
    return next(
        (
            option
            for option in config.options
            if option.enabled
            and option.label.casefold() == normalized
            and (bookings or option.action not in BOOKING_ACTIONS)
        ),
        None,
    )


def handle_text(
    ctx: MenuContext, text: str, *, now: float | None = None
) -> MenuReply | None:
    """Route an exact command, configured label, or legacy alias."""
    value = (text or "").strip()
    lowered = value.casefold()
    config = menu_config(ctx.document)
    if lowered == "menu" or is_menu_word(value):
        return main_menu(
            ctx.document,
            now=now,
            quotations_enabled=quotations_offered(ctx),
            bookings_enabled=bookings_offered(ctx.document),
        )
    if not config.valid:
        return _text("The saved menu configuration is invalid. Please ask us for help.")
    configured = _configured_option(config, value, bookings=bookings_offered(ctx.document))
    if configured is not None:
        return _render_step(ctx, Selection(ACTION_STEPS[configured.action], None), now=now)
    match = ORDER_COMMAND_RE.fullmatch(value)
    if match:
        if not action_enabled(config, "my_order"):
            return _text("My Order is disabled in the current menu configuration.")
        return _order_status(ctx, match.group(1), now=now)
    step = OPTION_ALIASES.get(lowered)
    if step is None:
        return None
    if step == "quote":
        # The quotation row is not part of the saved configuration, so the configured-action
        # check below can never see it. The tenant opt-in is the gate, and _request_quote
        # re-reads it (and the sending switch) before doing anything.
        return _render_step(ctx, Selection("quote", None), now=now)
    if not action_enabled(config, step):
        return _text("That menu option is disabled in the current menu configuration.")
    return _render_step(ctx, Selection(step, None), now=now)


def could_be_configured_label(text: str) -> bool:
    """A deliberately cheap hint for the webhook before it reads tenant settings.

    Configured labels are constrained to WhatsApp row-title length. Requiring an
    upper-case first character keeps ordinary lowercase chat (and the old
    "no settings read for chat" contract) on the AI path; the authoritative check
    is still ``is_menu_command(text, document)`` after the settings are loaded.
    """
    value = (text or "").strip()
    return (
        0 < len(value) <= MAX_MENU_LABEL
        and "\n" not in value
        and value[:1].isupper()
    )


def is_menu_command(text: str, document: dict[str, Any] | None = None) -> bool:
    """Cheap pre-filter so ordinary chat never triggers a settings read."""
    value = (text or "").strip()
    lowered = value.casefold()
    if document is not None:
        config = menu_config(document)
        if config.valid and _configured_option(
            config, value, bookings=bookings_offered(document)
        ) is not None:
            return True
    return (
        lowered == "menu"
        or is_menu_word(value)
        or bool(ORDER_COMMAND_RE.fullmatch(value))
        or lowered in OPTION_ALIASES
    )


# ---------------------------------------------------------------------------
# Promotion buttons (quick replies on a promotion or carousel template)
# ---------------------------------------------------------------------------
#: ``p1.<verb>.<product id>``: the payload a promotion's quick-reply button carries. Unlike a menu
#: action id it has no expiry (a promotion can be tapped days later); staleness is judged by
#: looking the product up again. ``order`` opens the product for ordering (a quotation request
#: when the tenant has quotations on), ``ask`` opens the product, ``book`` starts the booking flow.
PROMO_PREFIX = "p1"
PROMO_VERBS = ("order", "ask", "book")


def make_promo_payload(verb: str, product_id: str | None = None) -> str:
    if verb not in PROMO_VERBS:
        raise ValueError("Unknown promotion button.")
    if verb != "book" and not (product_id and UUID_RE.fullmatch(str(product_id))):
        raise ValueError("A product button needs a product id.")
    return f"{PROMO_PREFIX}.{verb}.{product_id or '-'}"


def parse_promo(value: Any) -> tuple[str, str | None] | None:
    """``(verb, product id or None)`` for a promotion payload, else ``None``. Never raises.

    A payload with the right prefix but an unknown verb or a malformed id still parses (verb
    ``"stale"``) so the customer gets the main menu instead of silence.
    """
    if not isinstance(value, str) or not value.startswith(PROMO_PREFIX + "."):
        return None
    parts = value.split(".")
    if len(parts) != 3:
        return ("stale", None)
    _, verb, ref = parts
    if verb not in PROMO_VERBS:
        return ("stale", None)
    if verb == "book":
        return ("book", None)
    return (verb, ref) if UUID_RE.fullmatch(ref) else ("stale", None)


def promo_fallback(ctx: MenuContext, *, now: float | None = None) -> MenuReply:
    """A stale or unknown promotion button: the main menu (or a plain note when menus are off)."""
    if is_enabled(ctx.document):
        return main_menu(ctx.document, now=now, quotations_enabled=quotations_offered(ctx))
    return _text("That offer is no longer available. Reply to this message and our team "
                 "will help you.")


def _promo(ctx: MenuContext, verb: str, ref: str | None, *, now: float | None) -> MenuReply:
    if verb not in ("order", "ask") or not ref:
        return promo_fallback(ctx, now=now)
    product, refusal = _find_product(ctx, ref)
    if product is None:
        # Stale (the product was hidden or deleted) or the catalogue is unreadable: the main
        # menu either way; never a guess about a different product.
        return promo_fallback(ctx, now=now)
    variants = [v for v in _active_variants(product)
                if str(v.get("availability") or "") != "OUT_OF_STOCK"]
    if verb == "order" and quotations_offered(ctx) and len(variants) == 1:
        return _option(ctx, str(variants[0]["id"]), now=now)
    return _product(ctx, str(product["id"]), now=now)


def handle_action(
    ctx: MenuContext, action_id: Any, *, now: float | None = None
) -> MenuReply | None:
    """Route an interactive tap. Unknown ids return None; an expired id gets a fresh main menu
    with one line saying the old option expired (never the old step, never a booking)."""
    promo = parse_promo(action_id)
    if promo is not None:
        return _promo(ctx, promo[0], promo[1], now=now)
    parsed = parse_action(action_id, now=now)
    if parsed.expired:
        return _expired_menu(ctx, now=now)
    if parsed.selection is None:
        return None
    if parsed.selection.step in BOOKING_STEPS:
        # A direct ``book`` / ``my_booking`` id is never a real row tap (only
        # ``m1.option.<saved id>`` is), so it gets a fresh menu, never booking text.
        return _render_step(ctx, Selection("main", None), now=now)
    return _render_step(ctx, parsed.selection, now=now)


EXPIRED_MENU_LINE = "That option has expired, so here is the menu again."


def _expired_menu(ctx: MenuContext, *, now: float | None) -> MenuReply:
    """A fresh main menu for an expired tap: the customer can pick again in one tap."""
    reply = _render_step(ctx, Selection("main", None), now=now)
    if reply is None:
        return _text(f"{EXPIRED_MENU_LINE} Reply MENU to see it.")
    return dataclasses.replace(
        reply,
        text=f"{EXPIRED_MENU_LINE}\n\n{reply.text}",
        body=f"{EXPIRED_MENU_LINE}\n\n{reply.body}"[:1024] if reply.body else reply.body,
    )


def _render_option(
    ctx: MenuContext, option_id: str | None, *, now: float | None
) -> MenuReply:
    """Resolve a stable configured option id, never a display label."""
    config = menu_config(ctx.document)
    option = next(
        (entry for entry in config.options if entry.id == option_id),
        None,
    )
    if not config.valid or option is None or not option.enabled:
        return _text(
            "That menu option is no longer available. Reply MENU to start again."
        )
    return _render_step(ctx, Selection(ACTION_STEPS[option.action], None), now=now)


def _render_step(ctx: MenuContext, selection: Selection, *, now: float | None) -> MenuReply | None:
    step = selection.step
    if step == "main":
        return main_menu(
            ctx.document,
            now=now,
            quotations_enabled=quotations_offered(ctx),
            bookings_enabled=bookings_offered(ctx.document),
        )
    if step == "option":
        return _render_option(ctx, selection.arg, now=now)
    if step == "browse":
        return _browse(ctx, now=now)
    if step == "cat":
        return _category(ctx, selection.arg, now=now)
    if step == "prod":
        product_id, years = split_product_arg(selection.arg)
        return _product(ctx, product_id, now=now, years=years)
    if step == "opt":
        return _option(ctx, selection.arg, now=now)
    if step == "order":
        return _place_order(ctx, now=now)
    if step == "my_order":
        return _my_order(now=now)
    if step == "quote":
        return _quote_entry(ctx, now=now)
    if step in BOOKING_STEPS:
        return _booking_not_here(ctx, step)
    if step == "delivery":
        return _delivery(ctx)
    if step == "flow":
        return _flow_home(ctx, now=now)
    if step == "fbrowse":
        return _flow_browse(ctx, now=now)
    if step == "faqs":
        return _faqs_entry(ctx, now=now)
    if step == "faq":
        return _faq_answer(ctx, selection.arg, now=now)
    if step == "staff":
        return _staff(ctx)
    if step == "more":
        return _more(ctx, selection.arg, now=now)
    if step == "similar":
        return _similar(ctx, selection.arg, now=now)
    if step in _QUOTE_STEPS:
        from . import menu_quote  # noqa: PLC0415 - menu_quote imports this module

        return menu_quote.handle(ctx, step, selection.arg, now=now)
    if step in _ORDER_STEPS:
        from . import quote_order  # noqa: PLC0415 - quote_order imports this module

        return quote_order.handle(ctx, step, selection.arg, now=now)
    return None


# ---------------------------------------------------------------------------
# Catalogue
# ---------------------------------------------------------------------------

def _catalogue(ctx: MenuContext) -> list[dict[str, Any]] | None:
    """The tenant's catalogue, or None when it cannot be read."""
    try:
        with tenant_admin(ctx.tenant_id, ctx.settings.app_database_url) as admin:
            return admin.list_catalogue() or []
    except Exception:  # noqa: BLE001 - the customer gets an honest fallback
        logger.exception("Menu catalogue read failed for tenant %s", ctx.tenant_id)
        return None


def _active_products(products: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [product for product in products if product.get("is_active") is not False]


def _currency(ctx: MenuContext) -> str:
    value = ctx.document.get("currency")
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _price_summary(ctx: MenuContext, product: dict[str, Any]) -> str:
    prices = []
    for variant in product.get("variants") or []:
        if variant.get("is_active") is False or variant.get("price") is None:
            continue
        try:
            prices.append(Decimal(str(variant["price"])))
        except (InvalidOperation, TypeError, ValueError):
            continue
    if not prices:
        return "Ask us for the price"
    currency = _currency(ctx)
    return f"From {currency + ' ' if currency else ''}{min(prices):,.2f}"


def _product_rows(
    ctx: MenuContext, products: list[dict[str, Any]], *, now: float | None
) -> list[dict[str, Any]]:
    return [
        {
            "id": make_action("prod", str(product["id"]), now=now),
            # WhatsApp rejects a row title over 24 characters (T1094: product names can be long).
            "title": _short(str(product.get("name") or "Product"), MAX_ROW_TITLE),
            "description": _price_summary(ctx, product),
        }
        for product in products
    ]


def _rows_text(rows: list[dict[str, Any]]) -> str:
    """The readable version of a list, used when interactive sending fails."""
    lines = []
    for row in rows:
        title = str(row.get("title") or "").strip()
        if not title:
            continue
        description = str(row.get("description") or "").strip()
        lines.append(f"- {title}" + (f": {description}" if description else ""))
    return "\n".join(lines)


def _more_row(
    kind: str, context: str, offset: int, *, title: str, now: float | None = None
) -> dict[str, Any]:
    return {
        "id": make_more(kind, context, offset, now=now),
        "title": title,
        "description": "Show more",
    }


def _browse(ctx: MenuContext, *, page: int = 0, now: float | None = None) -> MenuReply:
    """Browse products: the text/list menu, upgraded to a WhatsApp multi-product message when the
    tenant has linked a synced Meta catalogue and turned sending on (T1055). The text list is kept
    as the fallback inside the reply, and any lookup problem keeps today's reply unchanged."""
    reply = _browse_text(ctx, page=page, now=now)
    if page:
        return reply
    try:
        link = whatsapp_catalogue.sending_link(
            ctx.settings, ctx.tenant_id, str((ctx.channel or {}).get("channel_id") or ""))
        if link is None:
            return reply
        products = _active_products(_catalogue(ctx) or [])
        sections = whatsapp_catalogue.browse_sections(
            ctx.settings, ctx.tenant_id, str(link["channel_id"]), products)
        if not sections:
            return reply
        return dataclasses.replace(reply, kind="mpm", commerce={
            "link": link, "header": "Browse Products", "sections": sections,
            "body": "Tap View items to see photos and add what you like to your cart."})
    except Exception:  # noqa: BLE001 - never lose the ordinary menu
        logger.exception("Catalogue browse upgrade failed tenant=%s", ctx.tenant_id)
        return reply


def _browse_text(ctx: MenuContext, *, page: int = 0, now: float | None = None) -> MenuReply:
    products = _catalogue(ctx)
    if products is None:
        return _buttons(
            "I can't load the catalogue right now. Please try again shortly.",
            _bottom_buttons(),
            header="Browse Products",
        )
    active = _active_products(products)
    if not active:
        return _buttons(
            "The catalogue is empty right now, so there is nothing to browse yet.",
            _bottom_buttons(),
            header="Browse Products",
        )

    real_categories: list[str] = []
    for product in active:
        category = str(product.get("category") or "").strip()
        if category and category not in real_categories:
            real_categories.append(category)
    real_categories.sort(key=str.lower)
    uncategorised = [
        product for product in active
        if not str(product.get("category") or "").strip()
    ]

    # Products without a category are reachable through "Other products" whenever a
    # categorised product exists. They used to disappear from the menu entirely.
    category_values = list(real_categories)
    if uncategorised and real_categories:
        category_values.append(OTHER_CATEGORY)

    if real_categories:
        visible, next_offset = _page(category_values, page)
        if not visible:
            return _buttons(
                "There are no more categories. Reply MENU for the main menu.",
                _bottom_buttons(include_browse=True),
                header="Browse Products",
            )
        rows: list[dict[str, Any]] = []
        for value in visible:
            if value == OTHER_CATEGORY:
                count = len(uncategorised)
                rows.append(
                    {
                        "id": make_action("cat", OTHER_CATEGORY, now=now),
                        "title": "Other products",
                        "description": f"{count} product{'s' if count != 1 else ''}",
                    }
                )
            else:
                index = real_categories.index(value)
                count = sum(
                    1 for product in active
                    if str(product.get("category") or "").strip() == value
                )
                rows.append(
                    {
                        "id": make_action("cat", index_token(index, value), now=now),
                        "title": value,
                        "description": f"{count} product{'s' if count != 1 else ''}",
                    }
                )
        if next_offset is not None:
            rows.append(
                _more_row("browse", "-", next_offset, title="More categories", now=now)
            )
        body = "Choose a category to see what is available."
        if page:
            body = "More categories."
        return _list(
            "Browse Products\n" + body + "\n\n" + _rows_text(rows),
            [{"title": "Categories", "rows": rows}],
            header="Browse Products",
            body=body,
            footer="Reply MENU for the main menu",
            button_text="Categories",
        )

    visible, next_offset = _page(active, page)
    if not visible:
        return _buttons(
            "There are no more products. Reply MENU for the main menu.",
            _bottom_buttons(include_browse=True),
            header="Browse Products",
        )
    rows = _product_rows(ctx, visible, now=now)
    if next_offset is not None:
        rows.append(_more_row("browse", "-", next_offset, title="More products", now=now))
    body = "Choose a product to see its details and prices."
    if page:
        body = "More products."
    return _list(
        "Browse Products\n" + body + "\n\n" + _rows_text(rows),
        [{"title": "Products", "rows": rows}],
        header="Browse Products",
        body=body,
        footer="Reply MENU for the main menu",
        button_text="Products",
    )


def _category(
    ctx: MenuContext, arg: str | None, *, page: int = 0, now: float | None = None,
    back: bool = False,
) -> MenuReply:
    """A category's products. ``back`` (T1094, "Add another item") adds an "All categories" row
    to every page, and its "More products" rows keep it (kind ``prodb``)."""
    products = _catalogue(ctx)
    if products is None:
        return _buttons(
            "I can't load the catalogue right now. Please try again shortly.",
            _bottom_buttons(),
        )
    active = _active_products(products)
    real_categories: list[str] = []
    for product in active:
        category = str(product.get("category") or "").strip()
        if category and category not in real_categories:
            real_categories.append(category)
    real_categories.sort(key=str.lower)

    if arg == OTHER_CATEGORY:
        category = "Other products"
        token = OTHER_CATEGORY
        in_category = [
            product for product in active
            if not str(product.get("category") or "").strip()
        ]
    else:
        index, expected = split_index_token(arg)
        if index < 0 or index >= len(real_categories):
            return _buttons(
                "That category is no longer available.",
                _bottom_buttons(include_browse=True),
                header="Browse Products",
            )
        category = real_categories[index]
        if expected and index_token(index, category) != f"{index}-{expected}":
            return _buttons(
                "That category has changed. Please browse the catalogue again.",
                _bottom_buttons(include_browse=True),
                header="Browse Products",
            )
        token = arg or index_token(index, category)
        in_category = [
            product for product in active
            if str(product.get("category") or "").strip() == category
        ]
    if not in_category:
        return _buttons(
            f"No products are listed under {category} right now.",
            _bottom_buttons(include_browse=True),
            header=category,
        )
    visible, next_offset = _page(in_category, page, reserve=1 if back else 0)
    if not visible:
        return _buttons(
            f"There are no more products in {category}.",
            _bottom_buttons(include_browse=True),
            header=category,
        )
    rows = _product_rows(ctx, visible, now=now)
    if next_offset is not None:
        rows.append(_more_row("prodb" if back else "prod", token, next_offset,
                              title="More products", now=now))
    if back:
        rows.append({"id": make_action("browse", now=now), "title": "All categories",
                     "description": "Go back to the categories"})
    body = f"Choose a product in {category}."
    if page:
        body = f"More products in {category}."
    return _list(
        f"{category}\n{body}\n\n{_rows_text(rows)}",
        [{"title": category, "rows": rows}],
        header=category[:60],
        body=body,
        footer="Reply MENU for the main menu",
        button_text="Products",
    )


def _more(
    ctx: MenuContext, arg: str | None, *, now: float | None = None
) -> MenuReply:
    """Continue a paginated list. Context is re-validated by the target function."""
    parsed = split_more(arg)
    if parsed is None:
        return _text("That option is no longer available. Reply MENU to start again.")
    kind, context, offset = parsed
    if offset < 0 or offset > 10000:
        return _text("That option is no longer available. Reply MENU to start again.")
    if kind == "browse":
        return _browse(ctx, page=offset, now=now)
    if kind == "prod":
        return _category(ctx, None if context == "-" else context, page=offset, now=now)
    if kind == "prodb":
        return _category(ctx, None if context == "-" else context, page=offset, now=now,
                         back=True)
    if kind == "faq":
        return _faqs(ctx, page=offset, now=now)
    if kind == "opt":
        product_id, years = split_product_arg(context)
        return _product(ctx, product_id, page=offset, now=now, years=years)
    return _text("That option is no longer available. Reply MENU to start again.")


#: Option rows per page in a product's list. Two more rows (Talk to staff, Main menu)
#: share the ten-row limit, and one is kept for "More options" on long lists.
OPTION_PAGE_SIZE = 7
MAX_ROW_TITLE = 24
#: The plain-text fallback lists every option up to this many (well inside 4096 characters).
MAX_FALLBACK_OPTIONS = 40
MAX_ROW_DESCRIPTION = 72


def _short(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _active_variants(
    product: dict[str, Any], years: tuple[int, ...] = ()
) -> list[dict[str, Any]]:
    """The product's active options; with ``years`` only those whose year range covers one of them
    (an option with no year range always stays)."""
    return [
        variant for variant in (product.get("variants") or [])
        if variant.get("is_active") is not False
        and (not years or catalogue_match.option_covers_year(variant, years))
    ]


def _option_price(ctx: MenuContext, variant: dict[str, Any]) -> str:
    price = variant.get("price")
    if price is None:
        return "price on request"
    try:
        amount = Decimal(str(price))
    except (InvalidOperation, TypeError, ValueError):
        return "price on request"
    currency = _currency(ctx)
    return f"{currency + ' ' if currency else ''}{amount:,.2f}"


def _option_line(ctx: MenuContext, variant: dict[str, Any]) -> str:
    availability = AVAILABILITY_LABELS.get(str(variant.get("availability") or ""), "")
    suffix = f" ({availability})" if availability else ""
    return f"{_option_price(ctx, variant)}{suffix}"


def _find_product(
    ctx: MenuContext, product_id: str | None
) -> tuple[dict[str, Any] | None, MenuReply | None]:
    """The active product, or the polite reply to send instead."""
    if not product_id or not UUID_RE.fullmatch(product_id):
        return None, _buttons(
            "That product is no longer available.",
            _bottom_buttons(include_browse=True),
            header="Browse Products",
        )
    products = _catalogue(ctx)
    if products is None:
        return None, _buttons(
            "I can't load the catalogue right now. Please try again shortly.",
            _bottom_buttons(include_browse=True),
        )
    product = next(
        (item for item in _active_products(products) if str(item.get("id")) == product_id),
        None,
    )
    if product is None:
        return None, _buttons(
            "That product is no longer listed.",
            _bottom_buttons(include_browse=True),
            header="Browse Products",
        )
    return product, None


def split_product_arg(arg: str | None) -> tuple[str | None, tuple[int, ...]]:
    """A ``prod`` argument is a product id, or ``<product id>_<year>`` (T1093: the customer already
    gave a year, so only the options covering it are listed)."""
    if arg and "_" in arg:
        product_id, _sep, year = arg.rpartition("_")
        if re.fullmatch(r"(?:19|20)\d{2}", year):
            return product_id, (int(year),)
    return arg, ()


def _product(
    ctx: MenuContext, product_id: str | None, *, page: int = 0, now: float | None = None,
    years: tuple[int, ...] = (),
) -> MenuReply:
    """A product and its options; a single-option product becomes a WhatsApp product card when the
    tenant's catalogue is linked and synced (T1055), with the text reply kept as the fallback."""
    reply = _product_text(ctx, product_id, page=page, now=now, years=years)
    if page:
        return reply
    try:
        link = whatsapp_catalogue.sending_link(
            ctx.settings, ctx.tenant_id, str((ctx.channel or {}).get("channel_id") or ""))
        if link is None:
            return reply
        product, _refusal = _find_product(ctx, product_id)
        variants = _active_variants(product, years) if product else []
        if len(variants) != 1:
            return reply  # several options: the option list is still needed
        retailer = whatsapp_catalogue.single_product_retailer(
            ctx.settings, ctx.tenant_id, str(link["channel_id"]), [str(variants[0]["id"])])
        if not retailer:
            return reply
        return dataclasses.replace(reply, kind="spm", commerce={
            "link": link, "retailer": retailer, "body": str(product.get("name") or "")[:1024]})
    except Exception:  # noqa: BLE001
        logger.exception("Single-product upgrade failed tenant=%s", ctx.tenant_id)
        return reply


def _product_text(
    ctx: MenuContext, product_id: str | None, *, page: int = 0, now: float | None = None,
    years: tuple[int, ...] = (),
) -> MenuReply:
    """A product and its options. Each option is a row the customer can tap. With ``years`` (T1093)
    only the options whose year range covers one of them are listed."""
    product, refusal = _find_product(ctx, product_id)
    if product is None:
        return refusal  # type: ignore[return-value]
    name = str(product.get("name") or "Product")
    description = str(product.get("description") or "").strip()[:500]
    variants = _active_variants(product, years)
    if not variants:
        lines = [name] + ([description] if description else [])
        lines += ["No options are listed for this product right now.", "",
                  "Reply MENU for the main menu."]
        return _with_photo(ctx, product, _buttons(
            "\n".join(lines),
            _bottom_buttons(include_browse=True),
            header=name[:60],
        ))

    offset = max(0, page) * OPTION_PAGE_SIZE
    remaining = variants[offset:]
    if not remaining:
        return _buttons(
            f"There are no more options for {name}.",
            _bottom_buttons(include_browse=True),
            header=name[:60],
        )
    if len(remaining) <= OPTION_PAGE_SIZE + 1:
        visible, next_page = remaining, None
    else:
        visible, next_page = remaining[:OPTION_PAGE_SIZE], page + 1

    rows = []
    for variant in visible:
        label = str(variant.get("name") or "Option")
        price_text = _option_line(ctx, variant)
        title = _short(label, MAX_ROW_TITLE)
        detail = price_text if title == label else f"{label} · {price_text}"
        rows.append({
            "id": make_action("opt", str(variant["id"]), now=now),
            "title": title,
            "description": _short(detail, MAX_ROW_DESCRIPTION),
        })
    if next_page is not None:
        more_context = str(product["id"]) + (f"_{years[0]}" if years else "")
        rows.append(_more_row("opt", more_context, next_page, title="More options", now=now))
    other_rows = [
        {"id": make_action("staff", now=now), "title": "Talk to staff",
         "description": "A person from our team will reply"},
        {"id": make_action("main", now=now), "title": "Main menu", "description": ""},
    ]

    body_lines = [description] if description else []
    body_lines.append("Tap Choose an option to pick the one you want.")
    body = "\n".join(body_lines)
    # The plain-text version (used if the interactive message cannot be sent) still
    # lists every option with its price.
    text_lines = [name] + ([description] if description else []) + ["Options:"]
    text_lines += [f"- {v.get('name') or 'Option'}: {_option_line(ctx, v)}"
                   for v in variants[:MAX_FALLBACK_OPTIONS]]
    if len(variants) > MAX_FALLBACK_OPTIONS:
        text_lines.append(f"…and {len(variants) - MAX_FALLBACK_OPTIONS} more. Reply STAFF for help.")
    text_lines += ["", "Reply MENU for the main menu."]
    return _list(
        "\n".join(text_lines),
        [{"title": "Options", "rows": rows}, {"title": "Other", "rows": other_rows}],
        header=name[:60],
        body=body,
        footer="Reply MENU for the main menu",
        button_text="Choose an option",
    )


def _find_option(
    ctx: MenuContext, variant_id: str | None
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, MenuReply | None]:
    gone = _buttons(
        "That option is no longer available. Please choose again.",
        _bottom_buttons(include_browse=True),
        header="Browse Products",
    )
    if not variant_id or not UUID_RE.fullmatch(variant_id):
        return None, None, gone
    products = _catalogue(ctx)
    if products is None:
        return None, None, _buttons(
            "I can't load the catalogue right now. Please try again shortly.",
            _bottom_buttons(include_browse=True),
        )
    for product in _active_products(products):
        for variant in _active_variants(product):
            if str(variant.get("id")) == variant_id:
                return product, variant, None
    return None, None, gone


def _out_of_stock_offer(
    ctx: MenuContext, product: dict[str, Any], *, header: str, now: float | None = None
) -> MenuReply | None:
    """T1060: the customer tapped an option of a product that is out of stock altogether.

    Counts the ask, alerts the team the first time that product is asked for today, and answers
    honestly (no restock date) with "Notify me" / "See similar" / "Talk to staff". None (the
    previous reply is used) when the owner's switch or plan is off, or this is only one option of a
    product that still has others in stock (a notice is per product, so offering one would fire at
    once).
    """
    from saas.tenant_context import tenant_transaction  # noqa: PLC0415

    from . import stockout  # noqa: PLC0415 - stockout imports handover, as this module does

    variants = _active_variants(product)
    if not variants or any(
        str(v.get("availability") or "").upper() != "OUT_OF_STOCK" for v in variants
    ):
        return None
    if not (ctx.customer and ctx.conversation and ctx.channel and ctx.phone_number_id
            and ctx.wa_id):
        return None
    if not (getattr(ctx.settings, "messaging_automations_enabled", False)
            and getattr(ctx.settings, "whatsapp_send_enabled", False)):
        return None  # never promise a notice this server cannot send
    try:
        ask = stockout.on_customer_ask(
            ctx.settings, ctx.tenant_id, product=product, customer_id=str(ctx.customer["id"]),
            channel=ctx.channel, phone_number_id=ctx.phone_number_id, document=ctx.document)
        if ask is None:
            return None
        with tenant_transaction(ctx.tenant_id, ctx.settings.app_database_url) as cursor:
            subscription_id, state = stockout.open_offer(
                cursor, customer_id=str(ctx.customer["id"]),
                conversation_id=str(ctx.conversation["id"]),
                channel_id=str(ctx.channel.get("channel_id") or ctx.channel.get("id")),
                product_id=str(product["id"]), respect_quiet=False)
        products = _catalogue(ctx) or []
        buttons = stockout.reply_buttons(
            subscription_id, state, product_id=str(product["id"]), menu_on=True,
            has_similar=bool(stockout.similar_products(products, product)))
    except Exception:  # noqa: BLE001 - the customer still gets the plain out-of-stock answer
        logger.exception("Out-of-stock offer failed for tenant %s", ctx.tenant_id)
        return None
    text = stockout.reply_text(str(product.get("name") or "That product"), state)
    return _buttons(text, buttons, header=header)


def _part_unavailable(
    ctx: MenuContext, product: dict[str, Any] | None, variant: dict[str, Any] | None,
    quantity: int | None, *, require_others: bool = False, note: str | None = None,
    kind: str | None = None,
) -> str | None:
    """T1099: report ONE part that cannot be supplied to the team and return what to tell the
    customer (the team is only said to be told when the alert was accepted). None when this is not
    a part to report. ``require_others`` limits it to an option whose product still has other
    options in stock (a whole product out of stock keeps the Notify me reply, unchanged)."""
    from . import part_alert  # noqa: PLC0415 - part_alert imports handover, as this module does

    if product is None or variant is None:
        return None
    found = kind or part_alert.classify(variant, quantity)
    if found is None:
        return None
    if require_others and not any(
        str(v.get("availability") or "").upper() != "OUT_OF_STOCK"
        for v in _active_variants(product) if str(v.get("id")) != str(variant.get("id"))
    ):
        return None
    outcome = part_alert.report(
        ctx, [part_alert.part_for(product, variant, quantity, found)], note=note)
    return outcome.text


def _similar(ctx: MenuContext, arg: str | None, *, now: float | None = None) -> MenuReply:
    """T1060 "See similar": other products in the same category that are in stock."""
    from . import stockout  # noqa: PLC0415

    products = _catalogue(ctx)
    if products is None:
        return _buttons(
            "I can't load the catalogue right now. Please try again shortly.",
            _bottom_buttons(),
        )
    base = next(
        (p for p in _active_products(products) if str(p.get("id")) == str(arg or "")), None
    )
    similar = stockout.similar_products(products, base) if base else []
    if not similar:
        name = str((base or {}).get("name") or "that product")
        return _buttons(
            f"I don't have anything similar to {name} in stock right now. You can browse "
            "everything, or talk to our team.",
            [
                browse_button(ctx, now=now, title="Browse Products"),
                {"id": make_action("staff", now=now), "title": "Talk to staff"},
            ],
            header="Similar products",
        )
    rows = _product_rows(ctx, similar[:MAX_LIST_ROWS], now=now)
    body = f"In stock now, similar to {base.get('name')}. Choose a product."
    return _list(
        f"Similar products\n{body}\n\n{_rows_text(rows)}",
        [{"title": "In stock", "rows": rows}],
        header="Similar products",
        body=body,
        footer="Reply MENU for the main menu",
        button_text="Products",
    )


def _option(ctx: MenuContext, variant_id: str | None, *, now: float | None = None) -> MenuReply:
    """The customer tapped one exact option.

    With quotations on, the exact option is put on the customer's quotation request and we ask
    how many with a list of quantities (T1094). The tapped quantity carries the exact option; a
    typed number answers this option (``asked``). Nothing is quoted here: the customer taps "Get
    quotation" after seeing the list.
    """
    product, variant, refusal = _find_option(ctx, variant_id)
    if product is None or variant is None:
        return refusal  # type: ignore[return-value]
    product_name = str(product.get("name") or "Product")
    option_name = str(variant.get("name") or "Option")
    chosen = f"{product_name} – {option_name}\n{_option_line(ctx, variant)}"
    header = product_name[:60]
    escape = [
        {"id": make_action("prod", str(product["id"]), now=now), "title": "Other options"},
        {"id": make_action("staff", now=now), "title": "Talk to staff"},
        {"id": make_action("main", now=now), "title": "Main menu"},
    ]
    if str(variant.get("availability") or "") == "OUT_OF_STOCK":
        offered = _out_of_stock_offer(ctx, product, header=header)
        if offered is not None:
            return offered
        # T1099: one option is out of stock while others of the product are in stock -> the team
        # is told once (per customer, part and day) and the customer carries on.
        told = _part_unavailable(ctx, product, variant, None, require_others=True)
        if told is not None:
            return _with_photo(ctx, product, _buttons(
                f"{chosen}\n\n{told}\n\nYou can choose another option below.",
                escape,
                header=header,
            ))
        return _with_photo(ctx, product, _buttons(
            f"{chosen}\n\nSorry, this option is out of stock right now. Please choose "
            "another option, or talk to our team.",
            escape,
            header=header,
        ))
    can_quote = (
        quotations_offered(ctx)
        and getattr(ctx.settings, "whatsapp_send_enabled", False)
        and bool(ctx.conversation)
        and bool(ctx.wa_id)
    )
    if not can_quote:
        return _with_photo(ctx, product, _buttons(
            f"{chosen}\n\nTo order this, reply with how many you need and when, or tap "
            "Talk to staff.",
            escape,
            header=header,
        ))
    from . import menu_quote  # noqa: PLC0415 - menu_quote imports this module

    try:
        # The exact option goes on the request (never merged with another option of the same
        # product), and it becomes the item the customer is asked about (T1094).
        outcome = menu_quote.add_option(ctx, product, variant)
    except Exception:  # noqa: BLE001 - a storage failure must not look like success
        logger.exception("Menu option could not be added to the request for tenant %s",
                         ctx.tenant_id)
        return _with_photo(ctx, product, _buttons(
            f"{chosen}\n\nI couldn't note your choice just now. Please reply with what "
            "you'd like, or tap Talk to staff.",
            escape,
            header=header,
        ))
    if outcome == "full":
        return menu_quote._full_reply(ctx, now=now)  # noqa: SLF001
    return menu_quote.quantity_reply(ctx, product, variant, now=now)


# ---------------------------------------------------------------------------
# Order, delivery, FAQs, staff
# ---------------------------------------------------------------------------

def _money(value: Any) -> str | None:
    try:
        return f"{Decimal(str(value)):,.2f}"
    except (InvalidOperation, TypeError, ValueError):
        return None


def _place_order(ctx: MenuContext, *, now: float | None = None) -> MenuReply:
    text = (
        "To place an order, tell us what you'd like and the quantity. We'll check "
        "availability and confirm the total with you before anything is paid."
    )
    return _buttons(
        text,
        [
            browse_button(ctx, now=now),
            {"id": make_action("staff", now=now), "title": "Talk to staff"},
            {"id": make_action("main", now=now), "title": "Main menu"},
        ],
        header="Place an Order",
    )


def _my_order(*, now: float | None = None) -> MenuReply:
    text = (
        "Reply with your order number, for example: order CB-1042.\n"
        "For your privacy, we only show orders placed with this WhatsApp number."
    )
    return _buttons(
        text,
        [
            {"id": make_action("staff", now=now), "title": "Talk to staff"},
            {"id": make_action("main", now=now), "title": "Main menu"},
        ],
        header="My Order",
    )


BOOKING_UNAVAILABLE_TEXT = (
    "Booking through chat isn't available right now. Our team can help you instead."
)


def _booking_not_here(ctx: MenuContext, step: str) -> MenuReply:
    """A booking row reached the plain menu handler.

    The webhook routes an *offered* booking row to the booking flow before it gets here, so
    this is the stale / hidden / disabled case (an honest message, nothing started) or a
    caller that cannot run the flow (the dashboard simulator).
    """
    if not booking_step_offered(ctx.document, step):
        return _buttons(BOOKING_UNAVAILABLE_TEXT, _bottom_buttons())
    return _text("Booking starts in the live WhatsApp chat; the simulator does not run it.")


def booking_request(
    document: dict[str, Any] | None,
    *,
    action_id: Any = None,
    text: str | None = None,
    now: float | None = None,
) -> str | None:
    """``book`` / ``my_booking`` when the tap or typed label is an OFFERED booking row.

    Everything else (including a stale or hidden booking row) returns None and takes the
    normal menu path, which answers it honestly. Pure: no database access.
    """
    config = menu_config(document)
    if not config.valid:
        return None
    if text is not None:
        option = _configured_option(config, text, bookings=True)
        step = ACTION_STEPS.get(option.action) if option else None
    else:
        parsed = parse_action(action_id, now=now)
        if parsed.selection is None:
            return None
        # Only a tap on a configured option row (``m1.option.<saved id>``) can start booking.
        # A direct ``book`` / ``my_booking`` id is unvalidated, so it takes the normal menu path.
        if parsed.selection.step != "option":
            return None
        option = next(
            (entry for entry in config.options if entry.id == parsed.selection.arg),
            None,
        )
        step = ACTION_STEPS.get(option.action) if option and option.enabled else None
    if step in BOOKING_STEPS and booking_step_offered(document, step):
        return step
    return None


def escape_buttons() -> list[dict[str, str]]:
    """"Talk to staff" and "Main menu", for a message that has nothing else to offer."""
    return _bottom_buttons()


def no_booking_buttons(document: dict[str, Any] | None) -> list[dict[str, str]]:
    """Buttons for "You have no upcoming bookings.": book again (only if offered) and menu."""
    buttons: list[dict[str, str]] = []
    book_row = None
    if booking_step_offered(document, "book"):
        book_row = next(
            (
                option
                for option in menu_config(document).options
                if option.enabled and ACTION_STEPS.get(option.action) == "book"
            ),
            None,
        )
    if book_row is not None:
        buttons.append(
            {"id": make_option_action(book_row.id), "title": BOOKING_LABELS["book_appointment"]}
        )
    buttons.append({"id": make_action("main"), "title": "Main menu"})
    return buttons


def _request_quote(ctx: MenuContext, prefill: dict[str, str] | None = None, *,
                   flow_browse: bool = True) -> MenuReply:
    """Start a customer quotation request, or explain why it is unavailable.

    The gate is re-read from the tenant's configured settings, and a request is
    only opened when outbound sending works: a quotation that cannot be delivered
    is not a quotation the customer can use.
    """
    configuration = (ctx.document or {}).get("configuration")
    if not quotation_service.quotations_enabled(configuration):
        return _buttons(
            "Automatic quotations aren't available for this business yet. Our team "
            "can prepare a written quotation for you instead.",
            [
                {"id": make_action("staff"), "title": "Talk to staff"},
                {"id": make_action("main"), "title": "Main menu"},
            ],
            header="Request a Quotation",
        )
    if not getattr(ctx.settings, "whatsapp_send_enabled", False):
        return _buttons(
            "Quotations can't be issued right now. Our team can help you instead.",
            [
                {"id": make_action("staff"), "title": "Talk to staff"},
                {"id": make_action("main"), "title": "Main menu"},
            ],
            header="Request a Quotation",
        )
    if not ctx.conversation or not ctx.wa_id:
        return _text(
            "I can't start a quotation for this chat right now. Please reply STAFF and "
            "our team will help."
        )
    try:
        started = quotation_service.start_brief(
            ctx.settings, ctx.tenant_id, str(ctx.conversation["id"]), ctx.wa_id
        )
    except Exception:  # noqa: BLE001 - a storage failure must not look like success
        logger.exception("Quotation brief start failed for tenant %s", ctx.tenant_id)
        return _text(
            "I couldn't start a quotation just now. Please reply STAFF and our team "
            "will help."
        )
    prefilled = _prefill_quotation(ctx, prefill)
    if prefilled:
        text = (
            f"Thanks, I've noted your request for {prefilled}. Tell me anything you'd like to "
            "add or change (the size or option, how many), and I'll prepare your quotation. "
            "The price comes from our saved catalogue."
        )
    elif (isinstance(started, dict) and started.get("resumed") is True
          and any(isinstance(i, dict) and i.get("product_name")
                  for i in (started.get("brief") or {}).get("items") or [])):
        # T1094: an open request shows the same list and buttons as after a quantity.
        from . import menu_quote  # noqa: PLC0415

        return menu_quote.summary_reply(ctx, note="Your quotation request is still open.")
    elif isinstance(started, dict) and started.get("resumed") is True:
        # Audit fix D9: the open request is kept; say what we already have.
        items = [i for i in ((started.get("brief") or {}).get("items") or [])
                 if isinstance(i, dict) and i.get("product_name")]
        summary = ", ".join(
            f"{i['quantity']} x {i['product_name']}" if i.get("quantity")
            else str(i["product_name"])
            for i in items[:10]
        )
        text = (
            f"Your quotation request is still open ({summary}). Tell me anything you'd "
            "like to add or change, or answer my last question, and I'll prepare it."
        )
    else:
        text = (
            "Sure — tell me what you'd like a quotation for. Include the item, the size "
            "or option, and how many. For example: 2 of an item, with the size or option you want.\n\n"
            "You can also just describe it in your own words; I'll ask if anything is "
            "missing. The price comes from our saved catalogue."
        )
    return _buttons(
        text,
        [
            # T1102: not the Flow button when this reply is itself the fallback of a rejected Flow.
            browse_button(ctx) if flow_browse else {"id": make_action("browse"), "title": BROWSE_TITLE},
            {"id": make_action("staff"), "title": "Talk to staff"},
            {"id": make_action("main"), "title": "Main menu"},
        ],
        header="Request a Quotation",
    )


def _format_hours(value: Any) -> str:
    """Render configured hours only; never invent a schedule."""
    if isinstance(value, str):
        return value.strip()[:400]
    if isinstance(value, dict):
        parts = [f"{key}: {item}" for key, item in value.items() if str(item).strip()]
        return "; ".join(parts)[:400]
    if isinstance(value, list):
        parts = [str(item).strip() for item in value if str(item).strip()]
        return "; ".join(parts)[:400]
    return ""


def _delivery(ctx: MenuContext) -> MenuReply:
    rules = ctx.document.get("business_rules")
    rules = rules if isinstance(rules, dict) else {}
    currency = _currency(ctx)
    lines: list[str] = []
    fee = _money(rules.get("delivery_fee")) if rules.get("delivery_fee") is not None else None
    if fee is not None:
        lines.append(f"Delivery fee: {currency + ' ' if currency else ''}{fee}")
    hours = _format_hours(ctx.document.get("business_hours"))
    if hours:
        lines.append(f"Business hours: {hours}")
    if lines:
        text = (
            "Delivery & Collection\n"
            + "\n".join(lines)
            + "\n\nFor anything not shown here, please talk to our team."
        )
    else:
        text = (
            "Delivery and collection details aren't set up here yet. Our team can "
            "confirm them for you."
        )
    return _buttons(
        text,
        [
            {"id": make_action("staff"), "title": "Talk to staff"},
            {"id": make_action("main"), "title": "Main menu"},
        ],
        header="Delivery & Collection",
    )


def _faq_entries(document: dict[str, Any]) -> list[dict[str, str]]:
    configuration = document.get("configuration")
    configuration = configuration if isinstance(configuration, dict) else {}
    knowledge = configuration.get("knowledge_base")
    knowledge = knowledge if isinstance(knowledge, dict) else {}
    faqs = knowledge.get("faqs")
    entries: list[dict[str, str]] = []
    if isinstance(faqs, list):
        for item in faqs:
            if not isinstance(item, dict):
                continue
            question = str(item.get("question") or "").strip()
            answer = str(item.get("answer") or "").strip()
            if question:
                entries.append({"question": question, "answer": answer})
    return entries


def _flow_reply(config: FlowConfig, screen: str, fallback: MenuReply) -> MenuReply:
    """A WhatsApp Flow message opening ``screen``; ``fallback`` is sent if Meta rejects it."""
    return MenuReply(
        text=config.body,
        kind="flow",
        body=config.body,
        button_text=config.cta,
        flow={"flow_id": config.flow_id, "screen": screen},
        fallback=fallback,
    )


def _flow_home(ctx: MenuContext, *, now: float | None) -> MenuReply:
    """The "Explore" row: the Flow on its first screen, or the plain main menu without a Flow."""
    plain = main_menu(
        ctx.document, now=now, quotations_enabled=quotations_offered(ctx), flow_row=False
    )
    config = flow_config(ctx.document)
    if config is None:
        return plain
    return _flow_reply(config, config.first_screen, plain)


def _faqs_entry(ctx: MenuContext, *, now: float | None) -> MenuReply:
    """The FAQs row: the Flow's FAQ screen when the tenant has one, else the text FAQs."""
    text_faqs = _faqs(ctx, now=now)
    config = flow_config(ctx.document)
    if config is None or not config.faq_screen:
        return text_faqs
    return _flow_reply(config, config.faq_screen, text_faqs)


BROWSE_TITLE = "Browse products"
_BUTTON_TITLES_TAKEN = frozenset({"talk to staff", "main menu"})


def browse_button(ctx: MenuContext, *, now: float | None = None, title: str = BROWSE_TITLE) -> dict[str, str]:
    """T1102: the "look for products" reply button of a dead-end reply.

    A business that uses the Flow form (Flow on, ``quote_screen`` set, quotations on, and the
    Flow can actually be sent) gets its Flow row label (the Flow button text when the label is
    over the 20-character button limit) and a tap opens the Flow on its first screen. Everyone
    else gets today's "Browse products" button for the old list.
    """
    config = quote_flow_config(ctx)
    if config is None or not (
        getattr(ctx.settings, "whatsapp_send_enabled", False) and ctx.conversation and ctx.wa_id
    ):
        return {"id": make_action("browse", now=now), "title": title}
    label = config.label if len(config.label) <= MAX_FLOW_CTA else config.cta
    if label.casefold() in _BUTTON_TITLES_TAKEN:
        label = config.cta
    return {"id": make_action("fbrowse", now=now), "title": label}


def _flow_browse(ctx: MenuContext, *, now: float | None) -> MenuReply:
    """A tap on the Flow "look for products" button: the Flow's first screen; if Meta rejects it
    the customer gets the old product list (not the main menu)."""
    plain = _browse(ctx, now=now)
    config = quote_flow_config(ctx)
    if config is None or not (
        getattr(ctx.settings, "whatsapp_send_enabled", False) and ctx.conversation and ctx.wa_id
    ):
        return plain
    return _flow_reply(config, config.first_screen, plain)


def quote_flow_config(ctx: MenuContext) -> FlowConfig | None:
    """T1097: the Flow settings when "Request a Quotation" / "Add another item" open the Flow
    (Flow on, ``quote_screen`` set, quotations on); otherwise None and nothing changes."""
    config = flow_config(ctx.document)
    if config is None or not config.quote_screen or not quotations_offered(ctx):
        return None
    return config


def _quote_entry(ctx: MenuContext, *, now: float | None) -> MenuReply:
    """The "Request a Quotation" row: today's reply, or the Flow's quotation screen (the same
    reply is sent if Meta rejects the Flow message)."""
    plain = _request_quote(ctx, flow_browse=False)
    config = quote_flow_config(ctx)
    if config is None or not (
        getattr(ctx.settings, "whatsapp_send_enabled", False) and ctx.conversation and ctx.wa_id
    ):
        return plain
    return _flow_reply(config, config.quote_screen, plain)


def _faq_bold(question: str) -> str:
    return "*" + question.replace("*", "").strip() + "*"


def faq_chunks(entries: list[dict[str, str]], *, limit: int = TEXT_LIMIT) -> list[str]:
    """Every FAQ as bold question + answer, packed into as few messages as possible.

    Messages are split on whole FAQs and never exceed ``limit`` characters. A single FAQ that is
    longer than the limit on its own has its answer cut so it still fits.
    """
    blocks: list[str] = []
    for entry in entries:
        head = _faq_bold(entry["question"])
        answer = entry["answer"] or "Please ask our team for this one."
        block = f"{head}\n{answer}"
        if len(block) > limit:
            room = max(0, limit - len(head) - 2)
            block = f"{head}\n{answer[:room]}"
        blocks.append(block)
    chunks: list[str] = []
    current = ""
    for block in blocks:
        joined = f"{current}\n\n{block}" if current else block
        if current and len(joined) > limit:
            chunks.append(current)
            current = block
        else:
            current = joined
    if current:
        chunks.append(current)
    return chunks


def _faq_list_reply(
    entries: list[dict[str, str]],
    page: int,
    now: float | None,
    body: str,
    *,
    with_escapes: bool = False,
) -> MenuReply:
    visible, next_offset = _page(list(enumerate(entries)), page)
    rows = [
        {
            "id": make_action("faq", index_token(index, entry["question"]), now=now),
            "title": entry["question"],
            "description": "Tap to read the answer",
        }
        for index, entry in visible
    ]
    if next_offset is not None:
        rows.append(_more_row("faq", "-", next_offset, title="More questions", now=now))
    if with_escapes and len(rows) <= MAX_LIST_ROWS - 2:
        rows.append({"id": make_action("staff", now=now), "title": "Talk to staff",
                     "description": "Speak to our team"})
        rows.append({"id": make_action("main", now=now), "title": "Main menu",
                     "description": "Back to the options"})
    return _list(
        "FAQs\n" + body + "\n\n" + _rows_text(rows),
        [{"title": "Frequently asked", "rows": rows}],
        header="FAQs",
        body=body,
        footer="Reply MENU for the main menu",
        button_text="Questions",
    )


def _faqs(ctx: MenuContext, *, page: int = 0, now: float | None = None) -> MenuReply:
    entries = _faq_entries(ctx.document)
    if not entries:
        return _buttons(
            "No FAQs are set up here yet. Ask us a question and our team will help.",
            _bottom_buttons(),
            header="FAQs",
        )
    if page == 0 and faq_style(ctx.document) == "all_at_once":
        # T1063: every FAQ at once, as few messages as possible, then the usual buttons.
        closing = "Anything else? Reply MENU for the main menu."
        reply = _buttons(closing, _bottom_buttons(), header="FAQs")
        return dataclasses.replace(reply, parts=tuple(faq_chunks(entries)))
    visible, _next = _page(list(enumerate(entries)), page)
    if not visible:
        return _buttons(
            "There are no more questions. Reply MENU for the main menu.",
            _bottom_buttons(include_faqs=True),
            header="FAQs",
        )
    body = "More questions." if page else "Choose a question to read its answer."
    return _faq_list_reply(entries, page, now, body)


def _faq_answer(ctx: MenuContext, arg: str | None, *, now: float | None = None) -> MenuReply:
    entries = _faq_entries(ctx.document)
    index, expected = split_index_token(arg)
    if index < 0 or index >= len(entries):
        return _buttons(
            "That question is no longer available.",
            _bottom_buttons(include_faqs=True),
            header="FAQs",
        )
    entry = entries[index]
    if expected and index_token(index, entry["question"]) != f"{index}-{expected}":
        return _buttons(
            "That question has changed. Please open the FAQs again.",
            _bottom_buttons(include_faqs=True),
            header="FAQs",
        )
    if not entry["answer"]:
        return _buttons(
            "That question doesn't have an answer recorded yet. Please talk to our team.",
            _bottom_buttons(include_faqs=True),
            header="FAQs",
        )
    if faq_style(ctx.document) == "one_by_one":
        # T1063: the answer, then the question list again, so the next question is one tap.
        answer = f"{_faq_bold(entry['question'])}\n\n{entry['answer'][:3000]}"
        again = _faq_list_reply(entries, 0, now, "Want to know something else?", with_escapes=True)
        return dataclasses.replace(again, parts=(answer,))
    text = f"{entry['question']}\n\n{entry['answer'][:3000]}"
    return _buttons(
        text,
        _bottom_buttons(include_faqs=True),
        header=entry["question"][:60],
    )


def _order_status(
    ctx: MenuContext, order_number: str, *, now: float | None = None
) -> MenuReply:
    """Order status, scoped to the sender's WhatsApp identity.

    A missing identity fails closed, and another customer's order number produces the
    same answer as a number that does not exist.
    """
    sender = (ctx.wa_id or "").strip()
    number = (order_number or "").strip()
    if not sender:
        return _buttons(
            "I can't verify this WhatsApp number, so I can't show order details here. "
            "Please talk to our team.",
            _bottom_buttons(),
            header="My Order",
        )
    try:
        with tenant_admin(ctx.tenant_id, ctx.settings.app_database_url) as admin:
            order = admin.get_order_by_number_for_whatsapp(number, sender)
            status = (
                admin.get_order_payment_status(str(order["id"])) if order else None
            )
    except Exception:  # noqa: BLE001 - never leak a database error to a customer
        logger.exception("Menu order lookup failed for tenant %s", ctx.tenant_id)
        return _buttons(
            "I couldn't look up that order just now. Please try again shortly.",
            _bottom_buttons(),
            header="My Order",
        )
    if not order or not status:
        return _buttons(
            "We couldn't find an order with that number for this WhatsApp number.",
            _bottom_buttons(),
            header="My Order",
        )
    currency = _currency(ctx)
    prefix = f"{currency} " if currency else ""
    total = _money(status.get("total")) or "not available"
    paid = _money(status.get("amount_paid")) or "not available"
    outstanding = _money(status.get("outstanding_balance")) or "not available"
    payment = str(status.get("payment_status") or "").replace("_", " ").strip().title()
    label = STATUS_LABELS.get(
        str(status.get("status") or ""),
        str(status.get("status") or "").replace("_", " ").title(),
    )
    lines = [
        f"Order {status.get('order_number') or number}",
        f"Status: {label}",
        f"Total: {prefix}{total}",
        f"Paid: {prefix}{paid}",
        f"Outstanding: {prefix}{outstanding}",
    ]
    if payment:
        lines.append(f"Payment: {payment}")
    return _buttons(
        "\n".join(lines),
        [
            {"id": make_action("staff", now=now), "title": "Talk to staff"},
            {"id": make_action("main", now=now), "title": "Main menu"},
        ],
        header="My Order",
    )


def _staff(
    ctx: MenuContext,
    *,
    source: str = "whatsapp_menu",
    requested_product: str | None = None,
    details: dict[str, str] | None = None,
) -> MenuReply:
    """Record and notify a staff-assistance request through the existing handover path."""
    if not (
        ctx.channel
        and ctx.phone_number_id
        and ctx.wa_id
        and ctx.message_id
        and ctx.conversation
    ):
        return _text(
            "I can't arrange staff assistance right now. Please try again shortly."
        )
    try:
        _notified, text = handover_service.request_staff_assistance(
            ctx.settings,
            tenant_id=ctx.tenant_id,
            channel=ctx.channel,
            phone_number_id=ctx.phone_number_id,
            customer_key=ctx.wa_id,
            customer=ctx.customer,
            conversation=ctx.conversation,
            message_id=ctx.message_id,
            settings_document=ctx.document,
            business_name=str(ctx.document.get("business_name") or "our team"),
            source=source,
            requested_product=requested_product,
            details=details,
        )
    except Exception:  # noqa: BLE001 - the customer still gets an honest answer
        logger.exception("Menu staff handover failed for tenant %s", ctx.tenant_id)
        return _text(
            "I couldn't arrange staff assistance just now. Please try again shortly."
        )
    # Stop AI for this customer and raise the orange inbox alert BEFORE the reply is
    # dispatched; the reply itself goes out as the one permitted notice.
    try:
        conversation_control.request_human(
            ctx.settings,
            tenant_id=ctx.tenant_id,
            conversation_id=str(ctx.conversation["id"]),
            source=source,
        )
    except Exception:  # noqa: BLE001 - the staff record exists; keep answering
        logger.exception("Menu human-request flag failed for tenant %s", ctx.tenant_id)
        return _buttons(
            text,
            [{"id": make_action("main"), "title": "Main menu"}],
            header="Talk to Staff",
        )
    # Plain text, no "Main menu" button: menu taps are not answered while a person
    # owns the conversation, so offering one would mislead.
    return dataclasses.replace(_text(text), notice=True)




# ---------------------------------------------------------------------------
# WhatsApp Flow completion (T1063)
# ---------------------------------------------------------------------------

#: The only form fields read from a Flow's ``response_json`` and the longest value kept for each.
#: Everything else in the reply is ignored.
FLOW_FIELD_LIMITS = {
    "name": 80,
    "business": 120,
    "email": 120,
    "item": 120,
    "size": 60,
    "quantity": 9,
    "details": 500,
    "date": 40,
    "time": 40,
}
#: T1100: the note of a ``quote_list`` form keeps up to what a quotation stores for its notes
#: (``saas/quotations.py``, ``Notes`` max_length=1000); every other Flow choice keeps 500.
FLOW_LIST_NOTE_LIMIT = 1000
FLOW_CHOICE_RE = re.compile(r"^[a-z0-9_]{1,40}$")
FLOW_PLAN_PREFIX = "plan_"
FLOW_CHOICES = ("quote_request", "quote_list", "part_request", "demo_request", "audit_request",
                "talk_to_team")
#: T1097: a multi-part form holds 1 to 20 ticked option codes, each with its own quantity.
FLOW_MAX_PARTS = 20
FLOW_CODE_MAX = 60
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]+")
_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,100}\.[^@\s]{2,20}$")


@dataclass(frozen=True)
class FlowResponse:
    """A validated Flow completion: a choice plus the few form fields we understand."""

    choice: str
    fields: dict[str, str]
    consent: bool | None = None
    #: T1097 ``quote_list`` only: ``(option code, quantity as sent)`` per ticked part, in order.
    parts: tuple[tuple[str, str], ...] = ()
    #: T1100 ``quote_list`` only: the note was longer than ``FLOW_LIST_NOTE_LIMIT`` and was cut.
    note_cut: bool = False

    def summary(self) -> str:
        """A short, safe label for the conversation record (no form values)."""
        return f"Flow completed: {self.choice}"


def parse_flow_response(raw: Any) -> FlowResponse | None:
    """Validate a Flow's ``response_json`` (untrusted). None means "not usable".

    Only a JSON object with a well-formed ``choice`` is accepted. Fields outside
    ``FLOW_FIELD_LIMITS`` (and ``phone`` / ``consent``) are dropped, values are trimmed to their
    limit with control characters removed, and nothing here can reach tenant settings.
    """
    if not isinstance(raw, str) or not raw or len(raw) > 4000:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    choice = data.get("choice")
    if not isinstance(choice, str):
        return None
    choice = choice.strip().lower()
    if not FLOW_CHOICE_RE.fullmatch(choice):
        return None
    fields: dict[str, str] = {}
    note_cut = False
    for key, limit in FLOW_FIELD_LIMITS.items():
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            continue
        if key == "details" and choice == "quote_list":
            limit = FLOW_LIST_NOTE_LIMIT
        text = _CONTROL_RE.sub(" ", str(value)).strip()
        if key == "details" and choice == "quote_list" and len(text) > limit:
            note_cut = True
        text = text[:limit].strip()
        if key == "email" and not _EMAIL_RE.fullmatch(text):
            continue
        if text:
            fields[key] = text
    if choice == "quote_list":
        # T1097: only the ticked codes, their quantities and the note are read; a name, price
        # or any other value of the form is dropped.
        return FlowResponse(
            choice=choice,
            fields={k: v for k, v in fields.items() if k == "details"},
            parts=_flow_parts(data),
            note_cut=note_cut,
        )
    phone = data.get("phone")
    if isinstance(phone, (str, int)) and not isinstance(phone, bool):
        digits = re.sub(r"\D", "", str(phone))[:20]
        if 7 <= len(digits) <= 15:
            fields["phone"] = digits
    consent = data.get("consent")
    if consent is None:
        consent = data.get("opt_in")
    consent_flag: bool | None = None
    if consent is True or (isinstance(consent, str) and consent.strip().lower() == "true"):
        consent_flag = True
    elif consent is False or (isinstance(consent, str) and consent.strip().lower() == "false"):
        consent_flag = False
    return FlowResponse(choice=choice, fields=fields, consent=consent_flag)


def _flow_code(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return _CONTROL_RE.sub(" ", value).strip()[:FLOW_CODE_MAX]


def _flow_parts(data: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """``parts`` (1 to 20 codes; one string counts as a list of one) with the quantity of each
    from the ``sN`` / ``qN`` pairs. A pair for a code that is not in ``parts`` is ignored; a
    quantity that is missing or not text/number is kept as "" (asked for later)."""
    raw = data.get("parts")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not 1 <= len(raw) <= FLOW_MAX_PARTS:
        return ()
    codes: list[str] = []
    for entry in raw:
        code = _flow_code(entry)
        if code and code.casefold() not in {c.casefold() for c in codes}:
            codes.append(code)
    quantities: dict[str, str] = {}
    for number in range(1, FLOW_MAX_PARTS + 1):
        code = _flow_code(data.get(f"s{number}"))
        quantity = data.get(f"q{number}")
        key = code.casefold()
        if (not code or key not in {c.casefold() for c in codes} or key in quantities
                or isinstance(quantity, bool) or not isinstance(quantity, (str, int, float))):
            continue
        quantities[key] = _CONTROL_RE.sub(" ", str(quantity)).strip()[:20]
    return tuple((code, quantities.get(code.casefold(), "")) for code in codes)


def _prefill_quotation(ctx: MenuContext, prefill: dict[str, str] | None) -> str:
    """Seed the open quotation request with what the Flow form gave; returns a short summary."""
    item = (prefill or {}).get("item")
    if not item or not ctx.conversation:
        return ""
    entry: dict[str, Any] = {"product_name": item}
    if prefill.get("size"):
        entry["variant"] = prefill["size"]
    quantity = prefill.get("quantity") or ""
    if quantity.isdigit():
        entry["quantity"] = int(quantity)
    patch: dict[str, Any] = {"items": [entry]}
    if prefill.get("details"):
        patch["notes"] = prefill["details"]
    if prefill.get("name"):
        patch["customer_name"] = prefill["name"]
    try:
        quotation_service.update_brief(
            ctx.settings, ctx.tenant_id, str(ctx.conversation["id"]), ctx.wa_id, patch
        )
    except Exception:  # noqa: BLE001 - a bad form value just means the usual questions
        logger.info("Flow quotation prefill skipped for tenant %s", ctx.tenant_id)
        return ""
    return f"{entry['quantity']} x {item}" if "quantity" in entry else item


_FLOW_QUANTITY_RE = re.compile(r"[0-9]{1,7}")


def _flow_quantity(value: str | None) -> int | None:
    """A whole number from 1 to the quotation limit, else None ("two", "1.5", "-1", "0")."""
    text = (value or "").strip()
    if not _FLOW_QUANTITY_RE.fullmatch(text):
        return None
    number = int(text)
    return number if 1 <= number <= quotation_service.MAX_QUANTITY else None


def _flow_stock_problem(variant: dict[str, Any], quantity: int | None, label: str) -> str:
    availability = variant.get("availability")
    if availability == "OUT_OF_STOCK":
        return f"Sorry, {label} is out of stock right now."
    stock = variant.get("stock_quantity")
    if (availability == "IN_STOCK" and quantity is not None and stock is not None
            and quantity > stock):
        return f"Sorry, we only have {stock} of {label} in stock right now."
    return ""


def _save_flow_item(ctx: MenuContext, conversation_id: str, entry: dict[str, Any],
                    patch: dict[str, Any]) -> None:
    """Add the Flow's item to the open request.

    ``update_brief`` keeps one line per product, but a tapped list (T1094) can hold several options
    of one product. When such a line is open, the Flow's item updates only the line of the same
    option (or an untapped line of the product) and is otherwise added as its own line, so it never
    replaces another option the customer tapped.
    """
    stored = (quotation_service.load_brief(ctx.settings, ctx.tenant_id, conversation_id)
              or {}).get("brief") or {}
    items = [dict(i) for i in stored.get("items") or [] if isinstance(i, dict)]
    norm = quotation_service._normalize_name  # noqa: SLF001 - the matcher quotations use
    same = [i for i in items if norm(i.get("product_name")) == norm(entry["product_name"])]
    if not any(i.get("menu") for i in same):
        quotation_service.update_brief(
            ctx.settings, ctx.tenant_id, conversation_id, ctx.wa_id, patch)
        return
    option = entry.get("variant")
    target = next((i for i in same if option and norm(i.get("variant")) == norm(option)), None) \
        or next((i for i in same if not i.get("menu")), None)
    if target is None:
        if len(items) >= quotation_service.MAX_BRIEF_ITEMS:
            raise quotation_service.QuotationError("The request is full.")
        target = {"product_name": None, "variant": None, "weight_kg": None, "quantity": None}
        items.append(target)
    target.update(entry)
    if entry.get("quantity") is not None:
        target.pop("asked", None)
    document = {**stored, "items": items}
    if patch.get("notes"):
        document["notes"] = str(patch["notes"])[:1000]
    if patch.get("customer_name"):
        document["customer_name"] = str(patch["customer_name"])[:200]
    evaluation = quotation_service.evaluate_brief(ctx.settings, ctx.tenant_id, document)
    quotation_service.save_brief(
        ctx.settings, ctx.tenant_id, conversation_id, ctx.wa_id, document,
        status="collecting", missing=evaluation["missing"])


def _flow_quote(ctx: MenuContext, details: dict[str, str]) -> MenuReply:
    """T1095: a Flow "Get my quotation" with a product goes on to the PDF without typing.

    The product, option, price and stock come only from the live catalogue (a price sent by
    the Flow is never read). What is valid is kept in the open request; what is missing is
    asked for (the quotation path asks); a complete, in-stock item is returned with
    ``issue_quotation`` so the webhook continues through the same path that issues
    quotations from chat. Without a readable catalogue it behaves as before (open the request).
    """
    item = details.get("item")
    if (not item or not ctx.conversation or not ctx.wa_id
            or not getattr(ctx.settings, "whatsapp_send_enabled", False)):
        return _request_quote(ctx, prefill=details)
    try:
        products = CatalogueService(
            ctx.tenant_id, getattr(ctx.settings, "app_database_url", None)
        ).list_active_products()
    except Exception:  # noqa: BLE001 - never decide from a catalogue we could not read
        logger.info("Flow quotation catalogue read failed for tenant %s", ctx.tenant_id)
        return _request_quote(ctx, prefill=details)
    norm = quotation_service._normalize_name  # noqa: SLF001 - the matcher quotations use
    matches = [p for p in products if norm(p.get("name")) == norm(item)]
    unknown_buttons = [
        browse_button(ctx),
        {"id": make_action("staff"), "title": "Talk to staff"},
        {"id": make_action("main"), "title": "Main menu"},
    ]
    if len(matches) != 1:
        told = _part_not_found(ctx, item, details.get("details")) if not matches else None
        return _buttons(
            f"{told} I haven't started a quotation for it. You can browse our products."
            if told else
            f"I couldn't find \"{item[:80]}\" in our catalogue, so I haven't started a "
            "quotation for it. You can browse our products or talk to our team.",
            unknown_buttons, header="Request a Quotation",
        )
    product = matches[0]
    product_name = str(product.get("name"))
    variants = [v for v in product.get("variants") or [] if isinstance(v, dict)]
    option = details.get("size") or ""
    chosen: dict[str, Any] | None = None
    if option:
        wanted = norm(option)
        found = [v for v in variants
                 if wanted and wanted in {norm(v.get("name")), norm(v.get("code"))}]
        chosen = found[0] if len(found) == 1 else None
    elif len(variants) == 1:
        chosen = variants[0]
    quantity = _flow_quantity(details.get("quantity"))

    problem = ""
    option_problem = False
    if chosen is not None:
        label = (f"{product_name} ({chosen.get('name')})" if len(variants) > 1
                 else product_name)
        problem = _flow_stock_problem(chosen, quantity, label)
    elif option:
        option_problem = True
        # Never pick another option for the customer, even when only one is left.
        problem = f"I couldn't match \"{option[:60]}\" to an option of {product_name}."
    quantity_note = ""
    if details.get("quantity") and quantity is None:
        quantity_note = (
            f"\"{details['quantity'][:20]}\" isn't a quantity I can use: please send a whole "
            f"number from 1 to {quotation_service.MAX_QUANTITY}.")

    entry: dict[str, Any] = {"product_name": product_name}
    if chosen is not None and not problem:
        entry["variant"] = str(chosen.get("name"))
    if quantity is not None:
        entry["quantity"] = quantity
    patch: dict[str, Any] = {"items": [entry]}
    if details.get("details"):
        patch["notes"] = details["details"]  # the team's note: never a product or a price
    if details.get("name"):
        patch["customer_name"] = details["name"]
    conversation_id = str(ctx.conversation["id"])
    # What is valid (product, quantity, note) is always kept, so the customer's reply with the
    # missing option completes the same request. The option itself is never filled in here
    # (``entry`` has no variant when there is a problem), and this reply issues nothing.
    # T1103: with "Find my part ends in Place order", an old unfinished list is never merged
    # silently: the new part is held and the customer is asked first.
    from . import single_order  # noqa: PLC0415 - single_order imports this module

    order_mode = single_order.mode(ctx)
    skip_save = False
    if order_mode:
        try:
            # An option we could not match is still a usable request (the customer's next reply
            # names it), so only a stock problem keeps the part off an old list.
            decision = single_order.before_save(
                ctx, entry, patch, problem=bool(problem) and not option_problem)
        except Exception:  # noqa: BLE001 - never guess about the customer's old list
            logger.exception("Flow old-list check failed for tenant %s", ctx.tenant_id)
            return _text("I couldn't start that just now. Please reply STAFF and our team will "
                         "help.")
        if isinstance(decision, MenuReply):
            return decision
        skip_save = decision == "skip"
    try:
        if not skip_save:
            quotation_service.start_brief(
                ctx.settings, ctx.tenant_id, conversation_id, ctx.wa_id)
            _save_flow_item(ctx, conversation_id, entry, patch)
            if order_mode:
                single_order.mark_find_part(ctx)
    except Exception:  # noqa: BLE001 - a storage failure must not look like success
        logger.exception("Flow quotation request failed for tenant %s", ctx.tenant_id)
        return _text(
            "I couldn't start a quotation just now. Please reply STAFF and our team "
            "will help."
        )
    if problem:
        others = [str(v.get("name")) for v in variants
                  if v is not chosen and v.get("availability") != "OUT_OF_STOCK"]
        # T1099: a part that is out of stock / more than the stock reaches the team once; the
        # list the customer already built stays and Samma keeps answering.
        told = (_part_unavailable(ctx, product, chosen, quantity, note=details.get("details"))
                if chosen is not None and not option_problem else None)
        text = told or problem
        if others:
            text += " These options are available:\n" + "\n".join(
                f"- {name}" for name in others[:10]
            ) + "\nReply with the option you'd like, or talk to our team."
        elif not told:
            text += " Our team can help with other options."
        if quantity_note:
            text += " " + quantity_note
        return _buttons(
            text,
            [
                {"id": make_action("staff"), "title": "Talk to staff"},
                {"id": make_action("main"), "title": "Main menu"},
            ],
            header="Request a Quotation",
        )
    if order_mode:
        # T1103: no quotation and no PDF; the part, price and total with Place order.
        ordered = single_order.list_reply(ctx, lead=quantity_note)
        if ordered is not None:
            return ordered
    return MenuReply(text="Preparing your quotation...", issue_quotation=True,
                     quote_lead=quantity_note)


def _part_not_found(ctx: MenuContext, name: str, note: str | None = None) -> str | None:
    """T1099 (c): a part or car that is not in the catalogue reaches the team once. Returns what to
    tell the customer; Samma is not silenced."""
    from . import part_alert  # noqa: PLC0415

    label = part_alert._clean(name, 120)  # noqa: SLF001
    if not label:
        return None
    return part_alert.report(
        ctx, [part_alert.Part(label=label, kind=part_alert.NOT_FOUND)], note=note).text


def _part_request(ctx: MenuContext, details: dict[str, str], *, now: float | None) -> MenuReply:
    """T1099: Flow ``part_request`` ("the part is not in the list"). The request goes to the team as
    a part that is not available (one alert per customer, part and day) and the customer keeps going:
    this no longer pauses Samma in the chat ("Talk to staff" still does)."""
    told = _part_not_found(ctx, details.get("item") or "the part you asked for",
                           details.get("details"))
    if told is None:
        told = "I couldn't read the part from your form. Please tell me which part you need."
    return _buttons(
        told,
        [
            browse_button(ctx, now=now),
            {"id": make_action("staff", now=now), "title": "Talk to staff"},
            {"id": make_action("main", now=now), "title": "Main menu"},
        ],
        header="Part not in the list",
    )


def _detail_lines(response: FlowResponse) -> dict[str, str]:
    order = ("name", "business", "phone", "email", "item", "size", "quantity", "details",
             "date", "time")
    return {key: response.fields[key] for key in order if key in response.fields}


def handle_flow_reply(
    ctx: MenuContext, response: FlowResponse | None, *, now: float | None = None
) -> MenuReply:
    """Route a validated Flow completion to the right Samma flow, or to the team.

    Never changes tenant settings; an unknown or missing choice is just the main menu.
    """
    menu_reply = main_menu(ctx.document, now=now, quotations_enabled=quotations_offered(ctx))
    if response is None:
        return menu_reply
    choice = response.choice
    if choice.startswith(FLOW_PLAN_PREFIX):
        code = choice[len(FLOW_PLAN_PREFIX):]
        if code not in plan_service.PLAN_ORDER:
            return menu_reply
        name = plan_service.definition_for(code).name
        return _buttons(
            f"Thanks for your interest in the {name} plan. Tap *Talk to staff* and our team "
            "will walk you through it and get you started, or go back to the main menu.",
            [
                {"id": make_action("staff", now=now), "title": "Talk to staff"},
                {"id": make_action("main", now=now), "title": "Main menu"},
            ],
            header=f"{name} plan",
        )
    details = _detail_lines(response)
    if choice == "talk_to_team":
        return _staff(ctx, source="whatsapp_flow")
    if choice == "quote_request":
        if quotations_offered(ctx):
            return _flow_quote(ctx, details)
        return _staff(
            ctx, source="whatsapp_flow", requested_product="Quotation request (from the Flow)",
            details=details,
        )
    if choice == "quote_list":
        if quotations_offered(ctx):
            from . import menu_quote  # noqa: PLC0415 - menu_quote imports this module

            return menu_quote.flow_list(ctx, response, now=now)
        return _staff(
            ctx, source="whatsapp_flow", requested_product="Quotation request (from the Flow)",
            details={**details, **({"parts": ", ".join(c for c, _q in response.parts)[:200]}
                                   if response.parts else {})},
        )
    if choice == "part_request":
        return _part_request(ctx, details, now=now)
    if choice == "demo_request":
        return _staff(
            ctx, source="whatsapp_flow", requested_product="Free demo request (from the Flow)",
            details=details,
        )
    if choice == "audit_request":
        if response.consent is not True:
            return _buttons(
                "To book your free chat audit we need your OK to review your chats. Open the "
                "form again and tick the consent box, or talk to our team.",
                [
                    {"id": make_action("staff", now=now), "title": "Talk to staff"},
                    {"id": make_action("main", now=now), "title": "Main menu"},
                ],
                header="Free chat audit",
            )
        return _staff(
            ctx, source="whatsapp_flow",
            requested_product="Free chat audit request (from the Flow)",
            details={**details, "consent": "yes"},
        )
    return menu_reply
