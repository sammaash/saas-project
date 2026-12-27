"""Partial updates of a tenant's saved WhatsApp bot configuration.

The onboarding form is a *configuration manager*, not a one-shot wizard: an administrator
opens an existing client, sees the settings that are actually saved, and changes one field
or one section. This module implements that contract.

How configuration is stored and loaded
--------------------------------------
``public.tenant_settings`` holds one row per tenant and is guarded by row level security
through ``app.current_tenant_id()``. Six columns carry the configuration:

* ``timezone`` and ``currency`` -- scalar columns,
* ``configuration``, ``bot_persona``, ``business_hours`` and ``business_rules`` -- jsonb.

``TenantAdmin.update_settings`` writes only the columns named in the call, and
``TenantBotContextLoader.load`` reads the row afresh for every inbound message, so a saved
change reaches the bot on its next reply with no cache to invalidate. Nothing here
introduces a second configuration format or a second source of truth.

The partial-update contract
---------------------------
A section builder returns a *patch*: only the keys the submitted form actually carried.

* A key that is **absent** from the request is never written, so it cannot be reset to a
  default, an empty string or ``None``.
* A key that is **present and empty** is an explicit clear: it is removed from the stored
  document, so "unset" is a real state rather than a fabricated default. This is what lets
  an administrator change one setting on a client that was never fully configured without
  having to complete the whole onboarding form first.
* A key that is **present and non-empty** is validated against the same whitelist and
  choice sets the onboarding form uses. An unknown choice, a malformed time, number, phone
  number or URL is rejected and nothing is written.

The stricter onboarding requirements (a display name, a business type, a tone, a greeting
and a business description are all mandatory) still apply to the "new client" path in
``tenants.update_rules_from_form``, which submits every field at once.

Patches are deep-merged into the stored document, so changing
``business_rules.escalation.whatsapp`` preserves ``after_tries`` and ``transfer_to``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Callable

from saas import plans
from saas.bot import redact_sensitive_values
from saas.quotations import place_order_enabled, quotations_enabled
from saas.tenant_admin import tenant_admin

from ..config import Settings
from . import audit, menu as menu_service, studio_drafts, validation as v
from .config_merge import (
    UNSET,
    ItemRemoval,
    ItemUpdate,
    deep_merge,
    field_paths,
    prune_columns,
)
from .tenants import (
    AUTO_CLOSE_CHOICES,
    BOT_TONES,
    BUSINESS_DAYS,
    ESCALATION_TARGETS,
    ON_PART_NOT_FOUND_CHOICES,
    ON_PHOTO_CHOICES,
    ON_PRICE_ASKED_CHOICES,
    PAYMENT_METHODS,
    PRICING_VISIBILITY_CHOICES,
    SPAM_ACTIONS,
    TONE_DERIVED,
    WINDOW_24H_ACTIONS,
    WHATSAPP_BUSINESS_TYPES,
    derive_order_flow,
    optional_choice,
    parse_faqs,
    phone_value,
    time_value,
)

#: Fields the browser posts as a repeated control rather than a single value.
MULTI_VALUE_FIELDS = ("payment_methods", "sellable_products", "documents")

#: ``request.form`` cannot tell "the operator cleared this" from "this was not submitted",
#: because an unchecked box and an untouched field are both simply absent. The section
#: templates therefore post a ``present_<name>`` marker next to every control that can
#: legitimately submit nothing, and :class:`SubmittedForm` treats either as submitted.
PRESENCE_PREFIX = "present_"

#: A submit button may name the branch of the section it saves, for field-level saves.
FOCUS_FIELD = "focus"

#: The version of the configuration the rendered form was built from (optimistic locking).
VERSION_FIELD = "config_version"

CONFLICT_MESSAGE = (
    "This configuration changed in another session. Reload the page and apply your "
    "change again."
)


def _choice_or_unset(value: Any, field: str, choices: tuple[str, ...]) -> Any:
    """A closed-choice field: an empty value means "unset", an unknown one is rejected."""
    cleaned = optional_choice(value, field, choices)
    return UNSET if cleaned is None else cleaned


def _text_or_unset(value: Any, field: str, *, max_length: int) -> Any:
    cleaned = v.text(value, field, max_length=max_length, required=False)
    return UNSET if cleaned is None else cleaned


def _integer_or_unset(value: Any, field: str, *, minimum: int, maximum: int | None = None) -> Any:
    if value is None or str(value).strip() == "":
        return UNSET
    number = v.integer(value, field, minimum=minimum, default=minimum)
    if maximum is not None and number > maximum:
        raise v.ServiceError(f"{field} must be at most {maximum}.")
    return number


#: What a checkbox or a JSON boolean may carry. ``request.form`` sends ``"1"`` for a
#: checked box and nothing for an unchecked one, while the JSON patch API sends a real
#: ``true``/``false``; both spellings are accepted and every other value is rejected
#: rather than silently read as "off".
_TRUE_FLAGS = frozenset({"1", "true", "on", "yes"})
_FALSE_FLAGS = frozenset({"", "0", "false", "off", "no"})


def _flag(value: Any, field: str) -> bool:
    """A checkbox/JSON boolean. An absent value is ``False``; an unknown one is refused."""
    if isinstance(value, bool):
        return value
    cleaned = str(value).strip().lower() if value is not None else ""
    if cleaned in _TRUE_FLAGS:
        return True
    if cleaned in _FALSE_FLAGS:
        return False
    raise v.ServiceError(f"{field} must be true or false.")


class SubmittedForm:
    """A submitted section form that remembers which fields were actually sent."""

    def __init__(self, form: Mapping[str, Any] | None = None):
        self._values: dict[str, Any] = {str(key): value for key, value in dict(form or {}).items()}
        self._sent = set(self._values)

    def submitted(self, *names: str) -> bool:
        return any(
            name in self._sent or f"{PRESENCE_PREFIX}{name}" in self._sent for name in names
        )

    def value(self, name: str) -> Any:
        return self._values.get(name)

    def values(self, name: str) -> list[str]:
        """The multi-value form of ``name``: a repeated field, a list, or one scalar."""
        raw = self._values.get(name)
        if raw is None:
            return []
        items = raw if isinstance(raw, (list, tuple)) else [raw]
        return [str(item).strip() for item in items if str(item).strip()]


def _column(column: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Wrap a section patch in its settings column, or nothing when no field was sent."""
    return {column: patch} if patch else {}


def _nested(key: str, patch: dict[str, Any]) -> dict[str, Any]:
    return {key: patch} if patch else {}


def _phone_or_unset(value: Any, field: str) -> Any:
    cleaned = phone_value(value, field)
    return UNSET if cleaned is None else cleaned


def _website_or_unset(value: Any) -> Any:
    link = v.text(value, "Website link", max_length=300, required=False)
    if link is None:
        return UNSET
    if not link.lower().startswith(("http://", "https://")):
        raise v.ServiceError("Website link must start with http:// or https://.")
    return link


# ------------------------------------------------------------------ section builders
def _identity_patch(form: SubmittedForm) -> dict[str, Any]:
    """A. WhatsApp identity -> ``configuration.identity``."""
    patch: dict[str, Any] = {}
    if form.submitted("wa_display_name"):
        patch["whatsapp_display_name"] = _text_or_unset(
            form.value("wa_display_name"), "WhatsApp display name", max_length=100
        )
    if form.submitted("business_type"):
        patch["business_type"] = _choice_or_unset(
            form.value("business_type"), "Business type", WHATSAPP_BUSINESS_TYPES
        )
    if form.submitted("whatsapp_number"):
        patch["whatsapp_number"] = _phone_or_unset(
            form.value("whatsapp_number"), "WhatsApp number"
        )
    return _column("configuration", _nested("identity", patch))


def _persona_patch(form: SubmittedForm) -> dict[str, Any]:
    """B. Bot persona -> ``bot_persona``; the tone also drives the reply limits."""
    patch: dict[str, Any] = {}
    if form.submitted("tone"):
        tone = _choice_or_unset(form.value("tone"), "Tone", BOT_TONES)
        patch["tone"] = tone
        if tone is not UNSET:
            patch.update(TONE_DERIVED[tone])
    if form.submitted("bot_name"):
        patch["bot_name"] = _text_or_unset(form.value("bot_name"), "Bot name", max_length=20)
    return _column("bot_persona", patch)


def _hours_patch(form: SubmittedForm) -> dict[str, Any]:
    """C. Greeting and human hours -> ``business_hours``."""
    patch: dict[str, Any] = {}
    if form.submitted("greeting"):
        patch["greeting"] = _text_or_unset(
            form.value("greeting"), "Greeting", max_length=2000
        )
    days: dict[str, Any] = {}
    for day in BUSINESS_DAYS:
        if not form.submitted(
            f"day_open_{day}", f"day_open_time_{day}", f"day_close_time_{day}"
        ):
            continue
        if form.value(f"day_open_{day}") == "1":
            days[day] = {
                "is_open": True,
                "open": time_value(
                    form.value(f"day_open_time_{day}"), f"{day.title()} open time", "08:00"
                ),
                "close": time_value(
                    form.value(f"day_close_time_{day}"), f"{day.title()} close time", "18:00"
                ),
            }
        else:
            # A closed day keeps no hours: UNSET drops them rather than inventing 08:00-18:00.
            days[day] = {"is_open": False, "open": UNSET, "close": UNSET}
    if days:
        patch["human_hours"] = days
    if form.submitted("human_offline_message"):
        patch["human_offline_message"] = _text_or_unset(
            form.value("human_offline_message"), "Offline message", max_length=2000
        )
    return _column("business_hours", patch)

_RULE_TEXT_FIELDS = (
    ("description_paragraph", "Business description", 4000),
    ("return_policy", "Return policy", 500),
)
_RULE_CHOICE_FIELDS = (
    ("pricing_rule", "Pricing rule", ("Fixed", "Negotiable", "Quote-based")),
    ("discount_allowed", "Discount", ("No", "Up to 5%", "Up to 10%")),
    ("out_of_stock", "Out of stock", ("Suggest alternative", "Take order", "Escalate to human")),
    ("delivery", "Delivery", ("Pickup only", "Delivery within Nairobi", "Countrywide")),
)


def _rules_patch(form: SubmittedForm) -> dict[str, Any]:
    """D. Business rules -> ``business_rules``."""
    patch: dict[str, Any] = {}
    for name, label, max_length in _RULE_TEXT_FIELDS:
        if form.submitted(name):
            patch[name] = _text_or_unset(form.value(name), label, max_length=max_length)
    for name, label, choices in _RULE_CHOICE_FIELDS:
        if form.submitted(name):
            patch[name] = _choice_or_unset(form.value(name), label, choices)
    if form.submitted("payment_methods"):
        patch["payment_methods"] = [
            method for method in form.values("payment_methods") if method in PAYMENT_METHODS
        ]
    if form.submitted("sellable_products"):
        patch["sellable_products"] = form.values("sellable_products")
    escalation: dict[str, Any] = {}
    if form.submitted("escalation_tries"):
        escalation["after_tries"] = _integer_or_unset(
            form.value("escalation_tries"), "Escalation tries", minimum=1
        )
    if form.submitted("escalation_transfer"):
        escalation["transfer_to"] = _choice_or_unset(
            form.value("escalation_transfer"), "Escalation target", ESCALATION_TARGETS
        )
    if form.submitted("escalation_whatsapp"):
        escalation["whatsapp"] = _phone_or_unset(
            form.value("escalation_whatsapp"), "Escalation WhatsApp number"
        )
    if escalation:
        patch["escalation"] = escalation
    return _column("business_rules", patch)


def _rules_derive(column: str, document: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """The order flow is derived from the payment and delivery rules, never asked for."""
    if column != "business_rules" or not ({"payment_methods", "delivery"} & set(patch)):
        return document
    return {
        **document,
        "order_flow_derived": derive_order_flow(
            [m for m in document.get("payment_methods") or [] if m in PAYMENT_METHODS],
            document.get("delivery"),
        ),
    }


_LOGIC_CHOICE_FIELDS = (
    ("on_photo", "On photo", ON_PHOTO_CHOICES),
    ("on_part_not_found", "On part not found", ON_PART_NOT_FOUND_CHOICES),
    ("on_price_asked", "On price asked", ON_PRICE_ASKED_CHOICES),
    ("pricing_visibility", "Pricing visibility", PRICING_VISIBILITY_CHOICES),
)


def _logic_patch(form: SubmittedForm) -> dict[str, Any]:
    """E. WhatsApp logic -> ``business_rules``."""
    patch: dict[str, Any] = {}
    for name, label, choices in _LOGIC_CHOICE_FIELDS:
        if form.submitted(name):
            patch[name] = _choice_or_unset(form.value(name), label, choices)
    spam: dict[str, Any] = {}
    if form.submitted("spam_repeat"):
        spam["repeat_count"] = _integer_or_unset(
            form.value("spam_repeat"), "Spam repeat count", minimum=1
        )
    if form.submitted("spam_action"):
        spam["action"] = _choice_or_unset(form.value("spam_action"), "Spam action", SPAM_ACTIONS)
    if spam:
        patch["spam_rule"] = spam
    return _column("business_rules", patch)

_API_CHOICE_FIELDS = (
    ("window_24h_action", "24h window action", WINDOW_24H_ACTIONS),
    ("auto_close_ticket_after", "Auto close", AUTO_CLOSE_CHOICES),
)


def _api_patch(form: SubmittedForm) -> dict[str, Any]:
    """F. WhatsApp API configuration -> ``configuration.config``."""
    patch: dict[str, Any] = {}
    if form.submitted("provider"):
        provider = str(form.value("provider") or "").strip() or "meta_cloud_api"
        if provider != "meta_cloud_api":
            raise v.ServiceError("Only the Meta Cloud API provider is supported.")
        patch["provider"] = provider
    for name, label, choices in _API_CHOICE_FIELDS:
        if form.submitted(name):
            patch[name] = _choice_or_unset(form.value(name), label, choices)
    if form.submitted("followup_template_name"):
        patch["followup_template_name"] = _text_or_unset(
            form.value("followup_template_name"), "Follow-up template name", max_length=100
        )
    if form.submitted("human_handover_number"):
        patch["human_handover_number"] = _phone_or_unset(
            form.value("human_handover_number"), "Human handover number"
        )
    return _column("configuration", _nested("config", patch))


def _flow_screen(value: Any, field: str, *, allow_none: bool = False) -> Any:
    """A Flow screen id (letters and underscores). Blank is "use the default"; for the FAQ
    screen, ``none`` stores an empty value meaning "this Flow has no FAQ screen"."""
    cleaned = v.text(value, field, max_length=40, required=False)
    if cleaned is None:
        return UNSET
    if allow_none and cleaned.lower() == "none":
        return ""
    if not menu_service.FLOW_SCREEN_RE.fullmatch(cleaned):
        raise v.ServiceError(f"{field} may only contain letters and underscores.")
    return cleaned


def _flow_patch(form: SubmittedForm) -> dict[str, Any]:
    """``configuration.menu.flow``: validated fields of the opt-in WhatsApp Flow (T1063)."""
    flow: dict[str, Any] = {}
    if form.submitted("menu_flow_enabled"):
        flow["enabled"] = _flag(form.value("menu_flow_enabled"), "Enable the WhatsApp Flow")
    if form.submitted("menu_flow_id"):
        flow_id = v.text(form.value("menu_flow_id"), "Flow ID", max_length=32, required=False)
        if flow_id is None:
            flow["flow_id"] = UNSET
        elif not menu_service.FLOW_ID_RE.fullmatch(flow_id):
            raise v.ServiceError("Flow ID must be the digits Meta shows for the published Flow.")
        else:
            flow["flow_id"] = flow_id
    if form.submitted("menu_flow_cta"):
        flow["cta"] = _text_or_unset(
            form.value("menu_flow_cta"), "Flow button text", max_length=menu_service.MAX_FLOW_CTA)
    if form.submitted("menu_flow_body"):
        flow["body"] = _text_or_unset(
            form.value("menu_flow_body"), "Flow message text", max_length=menu_service.MAX_FLOW_BODY)
    if form.submitted("menu_flow_label"):
        flow["label"] = _text_or_unset(
            form.value("menu_flow_label"), "Flow menu row label",
            max_length=menu_service.MAX_MENU_LABEL)
    if form.submitted("menu_flow_first_screen"):
        flow["first_screen"] = _flow_screen(form.value("menu_flow_first_screen"), "First screen")
    if form.submitted("menu_flow_faq_screen"):
        flow["faq_screen"] = _flow_screen(
            form.value("menu_flow_faq_screen"), "FAQ screen", allow_none=True)
    if form.submitted("menu_flow_quote_screen"):
        flow["quote_screen"] = _flow_screen(
            form.value("menu_flow_quote_screen"), "Quotation screen", allow_none=True)
    if form.submitted("menu_flow_single_part_ends_in"):
        # T1103: only the two known values can be saved.
        choice = str(form.value("menu_flow_single_part_ends_in") or "").strip().lower()
        if choice not in ("quotation", "order"):
            raise v.ServiceError("Find my part ends in must be Quotation or Place order.")
        flow["single_part_ends_in"] = choice
    return flow


def _menu_patch(form: SubmittedForm) -> dict[str, Any]:
    """H. WhatsApp customer menu -> validated ``configuration.menu`` fields.

    The enabled checkbox has a presence marker. Option rows use indexed names so an
    unchecked enabled box is still an explicit disabled option, and a blank row is
    omitted. A form that does not submit option rows leaves the saved options untouched,
    which preserves the old enabled-only form and any custom menu keys.
    """
    patch: dict[str, Any] = {}
    if form.submitted("menu_enabled"):
        raw = form.value("menu_enabled")
        value = str(raw).strip().lower() if raw is not None else ""
        if value in ("1", "true"):
            patch["enabled"] = True
        elif value in ("0", "false", ""):
            patch["enabled"] = False
        else:
            raise v.ServiceError("Enable WhatsApp Menu must be true or false.")

    # T1052: both switches default to off (a missing key is off). Checkboxes post a presence marker,
    # so an unchecked box is an explicit "off" and a form that does not carry them leaves them alone.
    if form.submitted("menu_first_contact"):
        patch["first_contact"] = _flag(
            form.value("menu_first_contact"), "Show the menu on a customer's first message")
    if form.submitted("menu_menu_button"):
        patch["menu_button"] = _flag(
            form.value("menu_menu_button"), "Add a Menu button to assistant replies")
    if form.submitted("menu_product_photos"):
        # "Show product photos": missing = off. Only a posted 1/true turns it on.
        raw = form.value("menu_product_photos")
        patch["product_photos"] = (
            str(raw).strip().lower() in ("1", "true") if raw is not None else False)

    # T1063: how FAQs are sent (default one_by_one) and the opt-in WhatsApp Flow. Platform
    # administrators only: this whole editor sits behind ``admin_required``.
    if form.submitted("menu_faq_style"):
        patch["faq_style"] = _choice_or_unset(
            form.value("menu_faq_style"), "FAQ style", menu_service.FAQ_STYLES)
    flow = _flow_patch(form)
    if flow:
        patch["flow"] = flow

    if form.submitted("menu_welcome_message"):
        welcome = v.text(
            form.value("menu_welcome_message"),
            "Menu welcome message",
            max_length=menu_service.MAX_MENU_WELCOME,
            required=False,
        )
        patch["welcome_message"] = UNSET if welcome is None else welcome

    if form.submitted("menu_language"):
        language = v.text(
            form.value("menu_language"), "Menu language", max_length=16, required=False
        )
        if language is None:
            patch["language"] = UNSET
        elif not menu_service.MENU_LANGUAGE_RE.fullmatch(language):
            raise v.ServiceError("Menu language must be a language tag such as en or en-KE.")
        else:
            patch["language"] = language

    if form.submitted("present_menu_options"):
        options: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_positions: set[int] = set()
        for index in range(menu_service.MAX_MENU_OPTIONS):
            option_id = str(form.value(f"option_id_{index}") or "").strip()
            label = str(form.value(f"option_label_{index}") or "").strip()
            action = str(form.value(f"option_action_{index}") or "").strip()
            position_raw = str(form.value(f"option_position_{index}") or "").strip()
            # Empty builder rows still submit their action select. Only an id or label
            # means the operator actually filled the row.
            if not option_id and not label:
                continue
            if not label:
                raise v.ServiceError(f"Option {index + 1}: label is required.")
            if len(label) > menu_service.MAX_MENU_LABEL:
                raise v.ServiceError(
                    f"Option {index + 1}: label must be at most "
                    f"{menu_service.MAX_MENU_LABEL} characters."
                )
            if not action:
                raise v.ServiceError(f"Option {index + 1}: action is required.")
            if action not in menu_service.MENU_ACTIONS:
                raise v.ServiceError(
                    f"Option {index + 1}: unsupported action type."
                )
            try:
                position = int(position_raw) if position_raw else index + 1
            except ValueError as error:
                raise v.ServiceError(
                    f"Option {index + 1}: position must be a positive integer."
                ) from error
            if position < 1 or position > menu_service.MAX_MENU_OPTIONS:
                raise v.ServiceError(
                    f"Option {index + 1}: position must be between 1 and "
                    f"{menu_service.MAX_MENU_OPTIONS}."
                )
            if option_id:
                if not menu_service.MENU_OPTION_ID_RE.fullmatch(option_id):
                    raise v.ServiceError(
                        f"Option {index + 1}: id must be lowercase letters, digits, "
                        "'-' or '_'."
                    )
            else:
                # A new row may omit the ID. Derive it from the display label so the
                # label remains human-facing and the stable id is always valid.
                option_id = menu_service.menu_option_id_from_label(
                    label, position=position, existing=seen_ids
                )
            if option_id in seen_ids:
                raise v.ServiceError(f"Duplicate menu option id: {option_id}.")
            if position in seen_positions:
                raise v.ServiceError(f"Duplicate menu option position: {position}.")
            seen_ids.add(option_id)
            seen_positions.add(position)
            enabled = str(form.value(f"option_enabled_{index}") or "").lower() in (
                "1",
                "true",
            )
            options.append(
                {
                    "id": option_id,
                    "label": label,
                    "action": action,
                    "enabled": enabled,
                    "position": position,
                }
            )
        if len(options) > menu_service.MAX_MENU_OPTIONS:
            raise v.ServiceError(
                f"A menu can contain at most {menu_service.MAX_MENU_OPTIONS} options."
            )
        if flow.get("enabled") is True and sum(
            1 for option in options if option["enabled"]
        ) >= menu_service.MAX_MENU_OPTIONS:
            raise v.ServiceError(
                "The WhatsApp Flow adds an Explore row, and a WhatsApp list holds "
                f"{menu_service.MAX_LIST_ROWS} rows. Switch off at least one menu option "
                "before enabling the Flow."
            )
        patch["options"] = options

    return _column("configuration", _nested("menu", patch))
def _quotations_patch(form: SubmittedForm) -> dict[str, Any]:
    """I. WhatsApp quotations -> ``configuration.quotations.enabled``.

    The opt-in is a boolean, so an unchecked box is a real value ("disabled") rather
    than an omission: the template posts ``present_quotations_enabled`` next to the
    checkbox for exactly that reason. A save that does not carry the section at all
    leaves the stored value untouched, like every other partial update here.
    """
    patch: dict[str, Any] = {}
    if form.submitted("quotations_enabled"):
        patch["enabled"] = _flag(form.value("quotations_enabled"), "Enable WhatsApp quotations")
    # T1099: "Place order" after a quotation -> ``configuration.quotations.place_order`` (JSON
    # true/false, default OFF). Its own marker, so saving one box never changes the other.
    if form.submitted("quotations_place_order"):
        patch["place_order"] = _flag(
            form.value("quotations_place_order"), "Let customers place an order after a quotation")
    if not patch:
        return {}
    return _column("configuration", _nested("quotations", patch))


def _lead_alerts_patch(form: SubmittedForm) -> dict[str, Any]:
    """Hot lead alert (T1057) -> ``configuration.lead_alerts.hot_enabled``. Missing = OFF.

    A boolean, so the template posts ``present_lead_alerts_hot_enabled`` next to the checkbox (an
    unchecked box is a real "off"). Only this one key is written."""
    if not form.submitted("lead_alerts_hot_enabled"):
        return {}
    enabled = _flag(form.value("lead_alerts_hot_enabled"), "Alert my team when a lead turns Hot")
    return _column("configuration", _nested("lead_alerts", {"hot_enabled": enabled}))


def lead_alerts_plan_error(tenant_id: str, url: str | None) -> str | None:
    """Turning the alert ON needs the lead qualification plan feature (Growth and above); None when it
    is allowed. Always allowed while PLAN_ENFORCEMENT is off."""
    if plans.plan_allows(str(tenant_id), plans.LEAD_QUALIFICATION, url):
        return None
    name = plans.definition_for(plans.cheapest_plan_for(plans.LEAD_QUALIFICATION)).name
    return f"Hot lead alerts are available on {name}."


BUSINESS_MODELS = ("products", "services", "hybrid")


def _bookings_patch(form: SubmittedForm) -> dict[str, Any]:
    """Bookings switch -> ``configuration.business_model`` and ``configuration.bookings.enabled``.

    Like the quotations opt-in the flag is a boolean, so the template posts
    ``present_bookings_enabled`` next to the checkbox. Only these two keys are written, so every
    other ``bookings`` setting (rules the owner saved) and every booking row survives a switch.
    """
    patch: dict[str, Any] = {}
    if form.submitted("business_model"):
        model = optional_choice(form.value("business_model"), "Business model", BUSINESS_MODELS)
        if model is None:
            raise v.ServiceError("Choose a business model.")
        patch["business_model"] = model
    if form.submitted("bookings_enabled"):
        patch["bookings"] = {"enabled": _flag(form.value("bookings_enabled"), "Enable bookings")}
    return _column("configuration", patch)


def _knowledge_patch(form: SubmittedForm) -> dict[str, Any]:
    """G. Knowledge base -> ``configuration.knowledge_base``."""
    patch: dict[str, Any] = {}
    if form.submitted("website_link"):
        patch["website_link"] = _website_or_unset(form.value("website_link"))
    scrape: dict[str, Any] = {}
    if form.submitted("include_subpages"):
        scrape["include_subpages"] = form.value("include_subpages") == "1"
    if form.submitted("max_pages"):
        scrape["max_pages"] = _integer_or_unset(
            form.value("max_pages"), "Max pages", minimum=1, maximum=100
        )
    if scrape:
        patch["scrape_options"] = scrape
    if form.submitted("faqs_bulk"):
        patch["faqs"] = parse_faqs(form.value("faqs_bulk"))
    if form.submitted("documents"):
        patch["documents"] = form.values("documents")
    if form.submitted("extra_info"):
        patch["extra_info"] = _text_or_unset(
            form.value("extra_info"), "Extra information", max_length=4000
        )
    return _column("configuration", _nested("knowledge_base", patch))


def _faq_patch(form: SubmittedForm) -> dict[str, Any]:
    """G.1 One FAQ, addressed by index, so no other FAQ can change."""
    index = v.integer(form.value("faq_index"), "FAQ", minimum=0, default=0)
    if form.submitted("faq_remove"):
        return _column("configuration", _nested("knowledge_base", {"faqs": ItemUpdate(index)}))
    question = v.text(form.value("faq_question"), "FAQ question", max_length=500)
    answer = v.text(form.value("faq_answer"), "FAQ answer", max_length=2000)
    return _column(
        "configuration",
        _nested(
            "knowledge_base",
            {"faqs": ItemUpdate(index, {"question": question, "answer": answer})},
        ),
    )


def _document_patch(form: SubmittedForm) -> dict[str, Any]:
    """G.2 Removing one uploaded document is an explicit, single-item action."""
    name = v.text(form.value("document_name"), "Document", max_length=300)
    return _column("configuration", _nested("knowledge_base", {"documents": ItemRemoval(name)}))
# ---------------------------------------------------------------------- the registry
@dataclass(frozen=True)
class SectionSpec:
    """One labelled section of the onboarding form and the fields it owns."""

    name: str
    label: str
    columns: tuple[str, ...]
    build: Callable[[SubmittedForm], dict[str, Any]]
    derive: Callable[[str, dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None
    #: Checkbox groups can legitimately submit nothing, so the template posts a
    #: ``present_<name>`` marker for each of them. Everything else is always submitted.
    markers: tuple[str, ...] = ()


SECTIONS: tuple[SectionSpec, ...] = (
    SectionSpec("identity", "WhatsApp identity", ("configuration",), _identity_patch),
    SectionSpec("persona", "Bot persona", ("bot_persona",), _persona_patch),
    SectionSpec("hours", "Business hours", ("business_hours",), _hours_patch),
    SectionSpec(
        "rules",
        "Business rules",
        ("business_rules",),
        _rules_patch,
        derive=_rules_derive,
        markers=("payment_methods", "sellable_products"),
    ),
    SectionSpec("logic", "WhatsApp logic", ("business_rules",), _logic_patch),
    SectionSpec("api", "API configuration", ("configuration",), _api_patch),
    SectionSpec(
        "menu",
        "WhatsApp customer menu",
        ("configuration",),
        _menu_patch,
        markers=("menu_enabled", "menu_first_contact", "menu_menu_button", "menu_flow_enabled",
                 "present_menu_options"),
    ),
    SectionSpec(
        "knowledge",
        "Knowledge base",
        ("configuration",),
        _knowledge_patch,
        markers=("include_subpages", "documents"),
    ),
    SectionSpec(
        "quotations",
        "WhatsApp quotations",
        ("configuration",),
        _quotations_patch,
        markers=("quotations_enabled", "quotations_place_order"),
    ),
    SectionSpec(
        "bookings",
        "Bookings",
        ("configuration",),
        _bookings_patch,
        markers=("bookings_enabled",),
    ),
    SectionSpec(
        "lead_alerts",
        "Hot lead alerts",
        ("configuration",),
        _lead_alerts_patch,
        markers=("lead_alerts_hot_enabled",),
    ),
    SectionSpec("faq", "One FAQ", ("configuration",), _faq_patch),
    SectionSpec("document", "One document", ("configuration",), _document_patch),
)
SECTION_BY_NAME = {spec.name: spec for spec in SECTIONS}
SECTION_LABELS = {spec.name: spec.label for spec in SECTIONS}


def section_spec(name: str) -> SectionSpec:
    spec = SECTION_BY_NAME.get(str(name))
    if spec is None:
        raise v.ServiceError("Unknown configuration section.", 404)
    return spec


def version_of(stored: Mapping[str, Any]) -> str:
    """The version a rendered form was built from: ``tenant_settings.updated_at``."""
    value = (stored or {}).get("updated_at")
    return value.isoformat() if hasattr(value, "isoformat") else str(value or "")


def load_configuration(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """Read the tenant's stored configuration exactly as the bot runtime loads it."""
    with tenant_admin(tenant_id, settings.app_database_url) as ta:
        stored = ta.get_settings()
    if stored is None:
        raise v.ServiceError("Tenant not found.", 404)
    return stored


def editor_configuration(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """What the rules editor shows: live settings, or a Bot Studio tenant's working copy."""
    with tenant_admin(tenant_id, settings.app_database_url) as ta:
        return studio_drafts.working(ta)


def apply_section(
    settings: Settings,
    admin_id: str,
    tenant_id: str,
    section: str,
    form: Mapping[str, Any] | SubmittedForm,
    *,
    expected_version: str | None = None,
) -> dict[str, Any]:
    """Merge one section's submitted fields into the stored configuration.

    Only the columns named by the section's patch are written, and only the keys the form
    actually carried are merged, so every unrelated setting survives. Returns the stored
    configuration after the write, so the caller re-renders from the authoritative state
    rather than from what the browser believed.
    """
    spec = section_spec(section)
    submitted = form if isinstance(form, SubmittedForm) else SubmittedForm(form)
    patch = spec.build(submitted)
    if spec.name == "lead_alerts" and (
        ((patch.get("configuration") or {}).get("lead_alerts") or {}).get("hot_enabled") is True
    ):
        problem = lead_alerts_plan_error(tenant_id, settings.app_database_url)
        if problem:
            raise v.ServiceError(problem, 403)
    focus = str(submitted.value(FOCUS_FIELD) or "").strip()
    if focus:
        patch = prune_columns(patch, tuple(part for part in focus.split(".") if part))
    if not patch:
        raise v.ServiceError("Nothing to save: this section submitted no changes.")
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        current = studio_drafts.working(ta, lock=True)
        if current.get("studio") is not None:
            # D-05 review round 2: a Bot Studio save must say which version it was made on.
            studio_drafts.check_version(current, expected_version)
        elif expected_version and version_of(current) != expected_version:
            raise v.ServiceError(CONFLICT_MESSAGE, 409)
        updates: dict[str, Any] = {}
        for column, column_patch in patch.items():
            document = deep_merge(current.get(column) or {}, column_patch)
            if spec.derive is not None:
                document = spec.derive(column, document, column_patch)
            updates[column] = document
        # Section and field names only: values may be large or sensitive. D-05: a Bot Studio
        # tenant's edit becomes a new draft on top of its working copy; nothing live changes.
        studio_drafts.save(ta, settings, admin_id, tenant_id, current, updates,
                           note=f"Rules editor: {spec.label}", live_event="tenant.config_updated",
                           details={"section": spec.name, "fields": sorted(field_paths(patch))})
    return editor_configuration(settings, tenant_id)


def _flow_field_values(configuration: Mapping[str, Any]) -> dict[str, Any]:
    """The Flow settings as the form shows them (as stored, so a half-filled form re-renders)."""
    menu = configuration.get("menu")
    raw = menu.get("flow") if isinstance(menu, Mapping) else None
    raw = raw if isinstance(raw, Mapping) else {}
    return {
        "menu_flow_enabled": raw.get("enabled") is True,
        "menu_flow_id": raw.get("flow_id") or "",
        "menu_flow_cta": raw.get("cta") or "",
        "menu_flow_body": raw.get("body") or "",
        "menu_flow_label": raw.get("label") or "",
        "menu_flow_first_screen": raw.get("first_screen") or "",
        "menu_flow_faq_screen": (
            "none" if raw.get("faq_screen") == "" else (raw.get("faq_screen") or "")
        ),
        "menu_flow_quote_screen": raw.get("quote_screen") or "",
        "menu_flow_single_part_ends_in": (
            "order" if raw.get("single_part_ends_in") == "order" else "quotation"),
    }


def field_values(stored: Mapping[str, Any]) -> dict[str, Any]:
    """Project the stored documents onto the flat field names the section forms use.

    Nothing is defaulted: a field the tenant never set is ``None`` (or an empty list), so
    the form can show "not set" instead of a hardcoded value that would look saved.
    """
    configuration = stored.get("configuration") or {}
    identity = configuration.get("identity") or {}
    api = configuration.get("config") or {}
    menu = menu_service.menu_config(stored)
    knowledge = configuration.get("knowledge_base") or {}
    scrape = knowledge.get("scrape_options") or {}
    persona = stored.get("bot_persona") or {}
    hours = stored.get("business_hours") or {}
    human_hours = hours.get("human_hours") or {}
    rules = stored.get("business_rules") or {}
    escalation = rules.get("escalation") or {}
    spam = rules.get("spam_rule") or {}
    faqs = [entry for entry in knowledge.get("faqs") or [] if isinstance(entry, dict)]
    values: dict[str, Any] = {
        "wa_display_name": identity.get("whatsapp_display_name"),
        "business_type": identity.get("business_type"),
        "whatsapp_number": identity.get("whatsapp_number"),
        "tone": persona.get("tone"),
        "bot_name": persona.get("bot_name"),
        "greeting": hours.get("greeting"),
        "human_offline_message": hours.get("human_offline_message"),
        "business_timezone": hours.get("timezone"),
        "description_paragraph": rules.get("description_paragraph"),
        "pricing_rule": rules.get("pricing_rule"),
        "discount_allowed": rules.get("discount_allowed"),
        "out_of_stock": rules.get("out_of_stock"),
        "payment_methods": list(rules.get("payment_methods") or []),
        "delivery": rules.get("delivery"),
        "return_policy": rules.get("return_policy"),
        "sellable_products": list(rules.get("sellable_products") or []),
        "escalation_tries": escalation.get("after_tries"),
        "escalation_transfer": escalation.get("transfer_to"),
        "escalation_whatsapp": escalation.get("whatsapp"),
        "on_photo": rules.get("on_photo"),
        "on_part_not_found": rules.get("on_part_not_found"),
        "on_price_asked": rules.get("on_price_asked"),
        "pricing_visibility": rules.get("pricing_visibility"),
        "spam_repeat": spam.get("repeat_count"),
        "spam_action": spam.get("action"),
        "window_24h_action": api.get("window_24h_action"),
        "followup_template_name": api.get("followup_template_name"),
        "human_handover_number": api.get("human_handover_number"),
        "auto_close_ticket_after": api.get("auto_close_ticket_after"),
        "menu_enabled": menu.enabled,
        "menu_first_contact": menu.first_contact,
        "menu_menu_button": menu.menu_button,
        "menu_faq_style": menu_service.faq_style(stored),
        **_flow_field_values(configuration),
        "menu_welcome_message": menu.welcome_message,
        "menu_product_photos": menu_service.photos_enabled(stored),
        "menu_language": menu.language,
        "menu_options": [
            {
                "id": option.id,
                "label": option.label,
                "action": option.action,
                "enabled": option.enabled,
                "position": option.position,
            }
            for option in menu.options
        ],
        "quotations_enabled": quotations_enabled(configuration),
        "quotations_place_order": place_order_enabled(configuration),
        "lead_alerts_hot_enabled": (
            isinstance(configuration.get("lead_alerts"), Mapping)
            and configuration["lead_alerts"].get("hot_enabled") is True
        ),
        "lead_alerts_has_contact": bool(
            str(api.get("human_handover_number") or "").strip()
            or str(escalation.get("whatsapp") or "").strip()
        ),
        "website_link": knowledge.get("website_link"),
        "include_subpages": bool(scrape.get("include_subpages")),
        "max_pages": scrape.get("max_pages"),
        "faqs": faqs,
        "documents": list(knowledge.get("documents") or []),
        "extra_info": knowledge.get("extra_info"),
        "order_flow_derived": list(rules.get("order_flow_derived") or []),
    }
    for day in BUSINESS_DAYS:
        entry = human_hours.get(day) or {}
        values[f"day_open_{day}"] = bool(entry.get("is_open"))
        values[f"day_open_time_{day}"] = entry.get("open")
        values[f"day_close_time_{day}"] = entry.get("close")
    values["faqs_bulk"] = "\n".join(
        f"Q: {entry.get('question', '')}\nA: {entry.get('answer', '')}" for entry in faqs
    )
    return values


def configuration_snapshot(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """The saved configuration for one tenant, as the JSON read API returns it.

    Secrets are redacted with the same helper the bot uses before configuration reaches a
    prompt, so a credential an operator pasted into a document cannot reach a browser.
    """
    stored = editor_configuration(settings, tenant_id)
    return {
        "tenant_id": str(tenant_id),
        "version": version_of(stored),
        "fields": field_values(stored),
        "sections": [
            {"name": spec.name, "label": spec.label, "markers": list(spec.markers)}
            for spec in SECTIONS
        ],
        "stored": redact_sensitive_values(
            {
                "timezone": stored.get("timezone"),
                "currency": stored.get("currency"),
                "configuration": stored.get("configuration") or {},
                "bot_persona": stored.get("bot_persona") or {},
                "business_hours": stored.get("business_hours") or {},
                "business_rules": stored.get("business_rules") or {},
            }
        ),
    }

