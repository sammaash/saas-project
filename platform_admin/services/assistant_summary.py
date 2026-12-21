"""Read-only "your assistant at a glance" summary for the business owner's Bot Studio page.

Bot Studio in the platform admin is the ONLY place where the assistant is configured. The
owner's page shows what the live configuration contains, in plain words, so there is no second,
competing configuration screen. Nothing here writes, and no secret (API keys, staff phone
numbers, internal notes) is ever returned: only counts, on/off states and display text the
customer already sees on WhatsApp.
"""

from __future__ import annotations

from typing import Any

from ..config import Settings
from . import bot_config
from . import catalogue as catalogue_service
from . import tenants as tenants_service

ACTION_LABELS = {
    "browse_products": "Browse products",
    "place_order": "Place an order",
    "my_order": "Check my order",
    "delivery_collection": "Delivery or collection",
    "faqs": "Common questions",
    "handover": "Talk to a person",
    "book_appointment": "Book an appointment",
    "my_booking": "See or change my booking",
}


def _text(value: Any, limit: int = 160) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def summary(settings: Settings, tenant_id: str) -> dict[str, Any]:
    stored = tenants_service.get_profile(settings, tenant_id).get("settings") or {}
    values = bot_config.field_values(stored)
    products = catalogue_service.list_catalogue(settings, tenant_id)
    active_products = [p for p in products if p.get("is_active", True)]
    variant_count = sum(1 for p in active_products for v in p.get("variants") or []
                        if v.get("is_active", True))
    menu_options = [o for o in values.get("menu_options") or [] if o.get("enabled")]
    return {
        "knows": {
            "products": len(active_products),
            "variants": variant_count,
            "faqs": len(values.get("faqs") or []),
            "documents": len(values.get("documents") or []),
            "website": bool(values.get("website_link")),
            "description": _text(values.get("description_paragraph"), 280),
        },
        "does": {
            "menu_enabled": bool(values.get("menu_enabled")),
            "menu_options": [
                _text(o.get("label"), 60) or ACTION_LABELS.get(str(o.get("action") or "")) or "Option"
                for o in menu_options
            ],
            "quotations": bool(values.get("quotations_enabled")),
            "payment_methods": [_text(m, 40) for m in values.get("payment_methods") or [] if _text(m, 40)],
            "delivery": _text(values.get("delivery"), 160),
        },
        "behaves": {
            "name": _text(values.get("bot_name"), 60),
            "tone": _text(values.get("tone"), 120),
            "greeting": _text(values.get("greeting"), 200),
        },
        "handover": {
            "after_tries": values.get("escalation_tries"),
            "staff_contact": bool(values.get("escalation_whatsapp") or values.get("human_handover_number")
                                  or values.get("escalation_transfer")),
            "offline_message": _text(values.get("human_offline_message"), 200),
        },
    }
