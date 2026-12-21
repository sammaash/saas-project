"""What a business user sees on the business dashboard (/t/<tenant>/...) -- T1061.

WhatsApp coexistence means the owner already chats from the WhatsApp Business app, so the Samma
business dashboard shows only what WhatsApp cannot do, in its simplest form. Exactly four advanced
tools are admin-only:

* Bot Studio and the raw bot/AI settings pages  (``bot_quality*``)
* Message templates                              (``templates*``)
* Messaging > Automations                        (``automations*``)
* the Broadcasts builder                         (``broadcasts*``)

Nothing is deleted and no data changes: the pages and services keep working for platform admins
(``admin_msg.*`` mirrors them under ``/tenants/<id>/msg/...``; Bot Studio is ``admin.tenant_studio``).
A business user who opens one of them directly (any role, GET or POST) is redirected to the simple
page that replaces it. Everything else (Insights, WhatsApp connection, Settings, Chats, Customers,
Catalogue, Bookings, Quotations, ...) is untouched. This is the single source of truth for the
set; the navigation and the redirect both read it.
"""

from __future__ import annotations

PREFIX = "tenant_dashboard."

#: endpoint-name stem -> the business endpoint that replaces it.
ADMIN_ONLY_STEMS: dict[str, str] = {
    "templates": "promotions",          # Message templates  -> Run a promotion
    "broadcasts": "promotions",         # Broadcasts builder -> Run a promotion
    "automations": "quotations",        # Automations        -> Quotations follow-up card
    "bot_quality": "tenant_home",       # Bot Studio         -> Insights
}


#: Every page that has an admin copy, whatever the live policy above says (tests switch the
#: policy off to exercise the pages' own behaviour; the admin copies must still exist).
MIRRORED_STEMS = ("templates", "broadcasts", "automations")


def is_mirrored(endpoint: str | None) -> bool:
    """A business endpoint that has an ``admin_msg.*`` copy."""
    if not endpoint or not endpoint.startswith(PREFIX):
        return False
    name = endpoint[len(PREFIX):]
    return any(name == stem or name.startswith(stem + "_") for stem in MIRRORED_STEMS)


def _stem(name: str) -> str | None:
    for stem in ADMIN_ONLY_STEMS:
        if name == stem or name.startswith(stem + "_"):
            return stem
    return None


def is_admin_only(endpoint: str | None) -> bool:
    return replacement_for(endpoint) is not None


def replacement_for(endpoint: str | None) -> str | None:
    """The full endpoint a business user is sent to instead, or None when the page is theirs."""
    if not endpoint or not endpoint.startswith(PREFIX):
        return None
    stem = _stem(endpoint[len(PREFIX):])
    return PREFIX + ADMIN_ONLY_STEMS[stem] if stem else None
