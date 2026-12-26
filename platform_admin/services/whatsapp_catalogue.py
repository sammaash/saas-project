"""WhatsApp (Meta) catalogue sync, catalogue messages and cart orders (T1055).

Samma's own catalogue (products / variants) stays the single source of truth. This module
mirrors it ONE WAY into a Meta catalogue the owner has already linked to the WhatsApp Business
account, sends native product messages from it, and turns inbound WhatsApp cart orders into the
same order / quotation records the rest of Samma uses.

Safety properties (each is tested):

* Off by default. No row in ``whatsapp_catalogue_links`` (or migration 0075 absent) means every
  function here answers "not linked" and nothing about today's behaviour changes.
* Tenant isolation: every query runs in ``tenant_transaction`` for one tenant; the link and item
  tables have forced RLS.
* The channel token comes from the existing credential vault (``whatsapp.access_token``) and is
  never stored, logged or put in an error message here.
* T1084: every catalogue Graph call prefers the channel's active ``catalogue_token`` (the separate
  General-login credential, migration 0077) and otherwise uses the ``business_token`` exactly as
  before. Messaging and the commerce settings of the phone number always use the ``business_token``.
* Nothing in Meta is changed except by an explicit owner click ("Sync now", "Show catalogue in
  WhatsApp", linking) or by the background sync that pushes items into the linked catalogue.
  No Meta app, WABA or Commerce setting is touched by code paths that run on their own.
* Cart prices are never trusted: orders are priced from Samma's catalogue.
* Coexistence: changes made in the WhatsApp Business app are NOT synced back; Samma is the source.

Meta endpoints are in ``meta_graph``. The batch API, item fields, commerce settings, catalog /
product-list messages and the order webhook were checked against developers.facebook.com on 22 Dec
2026 (see the note there); the few points still unconfirmed carry their own caveat comments.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping

from saas.tenant_admin import tenant_admin
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import credential_vault, meta_graph, whatsapp
from .validation import ServiceError

logger = logging.getLogger("platform_admin.whatsapp_catalogue")

RETAILER_PREFIX = "samma-"
#: Minimum seconds between two background checks of one tenant's catalogue (debounce).
SYNC_DEBOUNCE_SECONDS = 60.0
#: Items per Meta batch request (Meta allows 5,000; smaller batches localise failures).
BATCH_SIZE = 500
MAX_ITEMS = 5000
MPM_MAX_ITEMS = whatsapp.MPM_MAX_ITEMS
MPM_MAX_SECTIONS = whatsapp.MPM_MAX_SECTIONS
MAX_BACKOFF_RETRIES = 3
#: Meta error codes meaning "slow down" (4 app, 17 user, 32 page, 613 custom, 80004 catalogue).
RATE_LIMIT_CODES = frozenset({4, 17, 32, 613, 80004})

SYNC_STATUS_LABELS = {
    "idle": "Not synced yet", "pending": "Waiting to sync", "syncing": "Syncing",
    "ok": "In sync", "error": "Some items need attention",
}

OWNER_STEPS = (
    "Open Commerce Manager (business.facebook.com/commerce) and create a catalogue for your business "
    "(choose \"Ecommerce\" and \"Upload product info\"). Samma fills it for you, so it can start empty.",
    "In Commerce Manager open Settings > WhatsApp (or Business Settings > Accounts > WhatsApp "
    "accounts) and connect that catalogue to the WhatsApp Business account you use with Samma.",
    "Make sure the access you gave Samma includes permission to manage your catalogue. If it does "
    "not, press \"Give catalogue access\" on this page (or reconnect WhatsApp on the WhatsApp page) "
    "and approve the catalogue permission.",
    "Come back here and press \"Check again\". Samma never creates a catalogue for you.",
)


class CatalogueSyncUnavailable(ServiceError):
    """The feature cannot be used right now (migration absent, no token, Meta unreachable)."""


# ----------------------------------------------------------------------------- per-product switch
#: T1090: ``products.attributes[ATTRIBUTE_KEY] = false`` keeps a product out of the WhatsApp catalogue
#: (Meta does not allow subscriptions or digital content there). No key means included. The product
#: stays available to Samma AI, the text menu, quotations and orders.
ATTRIBUTE_KEY = "whatsapp_catalogue"


def included(product: Mapping[str, Any] | None) -> bool:
    """Whether a product goes to the WhatsApp catalogue. Only the JSON value ``false`` switches it
    off; a missing key, null, "false", 0 or anything else counts as included."""
    attributes = (product or {}).get("attributes")
    return not (isinstance(attributes, dict) and attributes.get(ATTRIBUTE_KEY) is False)


# ----------------------------------------------------------------------------- identifiers
def retailer_id(variant_id: Any) -> str:
    """The stable Meta ``retailer_id`` of a variant: derived only from its id (never a name or price)."""
    return f"{RETAILER_PREFIX}{uuid.UUID(str(variant_id))}"


def variant_id_from_retailer(value: Any) -> str | None:
    """The variant id a retailer id was derived from, or None for anything that is not ours."""
    text = str(value or "")
    if not text.startswith(RETAILER_PREFIX):
        return None
    try:
        parsed = uuid.UUID(text[len(RETAILER_PREFIX):])
    except ValueError:
        return None
    return str(parsed) if retailer_id(parsed) == text else None


def _missing_table(error: Exception) -> bool:
    return getattr(error, "sqlstate", None) in ("42P01", "42703", "42883")


def _row(cursor: Any, row: tuple[Any, ...]) -> dict[str, Any]:
    return dict(zip((c.name for c in cursor.description), row, strict=True))


# ----------------------------------------------------------------------------- link state
def get_link(settings: Settings, tenant_id: str, channel_id: str | None) -> dict[str, Any] | None:
    """The linked catalogue of one channel, or None (also when migration 0075 is not applied)."""
    if not channel_id:
        return None
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(
                "select * from public.whatsapp_catalogue_links "
                "where tenant_id = app.current_tenant_id() and channel_id = %s", (str(channel_id),))
            row = cursor.fetchone()
            return _row(cursor, row) if row else None
    except Exception as error:  # noqa: BLE001
        if _missing_table(error):
            return None
        raise


def sending_link(settings: Settings, tenant_id: str, channel_id: str | None) -> dict[str, Any] | None:
    """The link, only when catalogue messages may be SENT (linked AND the tenant setting is on).
    Any lookup problem answers None so callers keep today's text messages."""
    try:
        link = get_link(settings, tenant_id, channel_id)
    except Exception:  # noqa: BLE001 - never break a customer turn
        return None
    return link if link and link.get("send_enabled") is True else None


def _catalogue_token(settings: Settings, tenant_id: str, channel: Mapping[str, Any]) -> str | None:
    """The channel's live ``catalogue_token``, or None when it has none (also when migration 0077 is not
    applied, or the credential is revoked or expired): callers then use the business_token."""
    channel_id = str(channel.get("id") or "")
    if not channel_id:
        return None
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            row = credential_vault.read_row(cursor, channel_id, "catalogue_token")
    except Exception as error:  # noqa: BLE001
        if getattr(error, "sqlstate", None) in ("42883", "22023", "42P01"):  # 0054 / 0077 not applied
            return None
        raise
    if row is None:
        return None
    try:
        return credential_vault.decrypt(row, channel_id=channel_id, kind="catalogue_token")
    except credential_vault.VaultError as error:
        if row.get("revoked_at") is not None or error.status == 409:
            return None  # revoked or expired: the owner presses Give catalogue access again
        raise CatalogueSyncUnavailable(error.message, error.status) from None


def has_catalogue_token(settings: Settings, tenant_id: str, channel: Mapping[str, Any]) -> bool:
    try:
        return _catalogue_token(settings, tenant_id, channel) is not None
    except ServiceError:
        return False


def _credentials_with_source(settings: Settings, tenant_id: str, channel: Mapping[str, Any], *,
                             messaging: bool = False) -> tuple[str, str, bool]:
    """(token, waba_id, used_catalogue_token). The token is returned to the caller only, never stored.

    Catalogue calls (the default) use the ``catalogue_token`` when the channel has one; ``messaging=True``
    (commerce settings of the phone number, anything sent to a customer) always uses the business_token."""
    waba_id = str(channel.get("waba_id") or "")
    if not waba_id:
        raise CatalogueSyncUnavailable("This WhatsApp number has no business account id yet.", 409)
    if not messaging:
        catalogue_token = _catalogue_token(settings, tenant_id, channel)
        if catalogue_token is not None:
            return catalogue_token, waba_id, True
    try:
        token = whatsapp.access_token(settings, tenant_id, channel.get("credentials_ref"),
                                      channel.get("phone_number_id"))
    except ServiceError as error:
        raise CatalogueSyncUnavailable(error.message, 409) from None
    return token, waba_id, False


def _credentials(settings: Settings, tenant_id: str, channel: Mapping[str, Any], *,
                 messaging: bool = False) -> tuple[str, str]:
    token, waba_id, _used = _credentials_with_source(settings, tenant_id, channel, messaging=messaging)
    return token, waba_id


def is_permission_error(error: meta_graph.MetaGraphError) -> bool:
    """True when Meta refused for lack of permission (the cases ``_meta_error`` explains)."""
    return error.meta_code in (10, 200, 190) or error.meta_code == 100 and error.meta_subcode in (33,)


def _meta_error(error: meta_graph.MetaGraphError) -> str:
    """A short, token-free label for an owner-facing message."""
    code = error.code_label
    if is_permission_error(error):
        return (f"Meta refused access (code {code}). The WhatsApp connection probably lacks "
                "permission to manage your catalogue.")
    return f"Meta answered with an error (code {code})."


def _clean_catalogs(rows: Any) -> list[dict[str, str]]:
    return [{"id": str(c.get("id")), "name": str(c.get("name") or "")[:100]}
            for c in rows if isinstance(c, Mapping) and str(c.get("id") or "").isdigit()]


def _granted_catalogues(settings: Settings, catalogue_token: str) -> list[dict[str, str]]:
    """Source (b): the catalogues the owner granted to the catalogue_token, per debug_token's
    ``catalog_management`` target ids, each read with that token. Ids Meta refuses are skipped.
    debug_token is called once per listing (the memo is this call's own local state; nothing is stored).
    Raises MetaGraphError only when debug_token itself fails or describes an unusable token."""
    cfg = meta_graph.config()
    info = meta_graph.debug_token(settings.whatsapp_graph_api_version, cfg, catalogue_token)
    if info.get("is_valid") is not True or not cfg.app_id or str(info.get("app_id") or "") != cfg.app_id:
        raise meta_graph.MetaGraphError("Meta does not accept the catalogue access token.", 400,
                                        meta_code=190)
    found: list[dict[str, str]] = []
    ids = meta_graph.granted_catalog_ids(info)
    if not ids:
        # T1087: Meta may not list the catalogue in granular_scopes; use the system user's assigned ones.
        ids = [str(row["id"]) for row in meta_graph.assigned_product_catalogs(
            settings.whatsapp_graph_api_version, catalogue_token)]
    for catalog_id in ids:
        try:
            row = meta_graph.product_catalog(settings.whatsapp_graph_api_version, catalogue_token, catalog_id)
        except (meta_graph.MetaGraphError, ServiceError):
            continue
        found.extend(_clean_catalogs([row]))
    return found


def list_catalogues(settings: Settings, tenant_id: str, channel: Mapping[str, Any]
                    ) -> tuple[list[dict[str, Any]], bool]:
    """T1085: (catalogues, catalogue_access_given). The union, deduplicated by id, of (a) the
    catalogues connected to the WABA (read with the catalogue_token first and, when Meta refuses it
    for permission, with the business_token) and (b) the catalogues granted to the catalogue_token.
    Each entry has ``connected_to_whatsapp`` (source a): True when it is in the WABA's list, False only
    when that list was really read and does not hold it, None when Samma cannot know (Meta refused or
    failed the listing). One source failing never hides the other; only when nothing is listed and a
    source failed is that failure raised (MetaGraphError)."""
    waba_id = str(channel.get("waba_id") or "")
    if not waba_id:
        raise CatalogueSyncUnavailable("This WhatsApp number has no business account id yet.", 409)
    version = settings.whatsapp_graph_api_version
    catalogue_token = _catalogue_token(settings, tenant_id, channel)
    errors: list[Exception] = []

    connected: list[dict[str, str]] = []
    read_a = False
    authoritative = False  # the WABA's list was really read (T1090)
    if catalogue_token is not None:
        try:
            connected = _clean_catalogs(meta_graph.waba_product_catalogs(version, catalogue_token, waba_id))
            # An empty answer is not authoritative: a catalogue-only token may simply not see the WABA's
            # catalogues, so the business_token is tried as well.
            read_a = bool(connected)
            authoritative = read_a
        except meta_graph.MetaGraphError as error:
            if not is_permission_error(error):
                errors.append(error)
    if not read_a and (catalogue_token is None or not errors):
        try:
            business_token, _w = _credentials(settings, tenant_id, channel, messaging=True)
            connected = _clean_catalogs(meta_graph.waba_product_catalogs(version, business_token, waba_id))
            authoritative = True
        except CatalogueSyncUnavailable as error:
            if catalogue_token is None:
                raise
            errors.append(error)
        except meta_graph.MetaGraphError as error:
            errors.append(error)

    granted: list[dict[str, str]] = []
    if catalogue_token is not None:
        try:
            granted = _granted_catalogues(settings, catalogue_token)
        except (meta_graph.MetaGraphError, ServiceError) as error:
            errors.append(error)

    connected_ids = {c["id"] for c in connected}
    merged = [{**c, "connected_to_whatsapp": True} for c in connected]
    seen = set(connected_ids)
    for c in granted:
        if c["id"] not in seen:
            seen.add(c["id"])
            merged.append({**c, "connected_to_whatsapp": False if authoritative else None})
    if not merged and errors:
        raise errors[0]
    return merged, bool(granted)


def overview(settings: Settings, tenant_id: str, channel: Mapping[str, Any]) -> dict[str, Any]:
    """What the owner sees on Catalogue > WhatsApp catalogue. Reads Meta; changes nothing."""
    link = get_link(settings, tenant_id, str(channel["id"]))
    result: dict[str, Any] = {
        "link": link, "catalogs": [], "commerce": None, "steps": [], "state": "unavailable",
        "error": None, "labels": SYNC_STATUS_LABELS, "permission_error": False,
        "catalogue_access_given": False,
    }
    try:
        version = settings.whatsapp_graph_api_version
        catalogs, access_given = list_catalogues(settings, tenant_id, channel)
        # Only after a catalogue_token-backed read of a granted catalogue succeeded: a stored token that
        # Meta now refuses must not read as "access given".
        result["catalogue_access_given"] = access_given
        result["catalogs"] = catalogs
        if link:
            try:
                business_token, _w = _credentials(settings, tenant_id, channel, messaging=True)
                commerce = meta_graph.commerce_settings(version, business_token,
                                                        str(channel["phone_number_id"]))
                result["commerce"] = {"cart": bool(commerce.get("is_cart_enabled")),
                                      "visible": bool(commerce.get("is_catalog_visible"))}
            except meta_graph.MetaGraphError as error:
                result["commerce_error"] = _meta_error(error)
    except CatalogueSyncUnavailable as error:
        result["error"] = error.message
        return result
    except meta_graph.MetaGraphError as error:
        result["error"] = _meta_error(error)
        result["permission_error"] = is_permission_error(error)
        return result
    if result["catalogs"]:
        result["state"] = "linked" if link else "available"
    else:
        result["state"] = "none"
        result["steps"] = list(OWNER_STEPS)
    return result


UNLINKED_PREFIX = "unlinked:"  # legacy marker written by an earlier revision, still parsed
_UNLINKED = "unlinked"
_GONE = "gone"


def _parse_state(value: Any, current_catalog_id: str | None = None) -> tuple[str | None, frozenset[str]]:
    """Read an item's send state out of the free-text content_hash column (the schema is fixed).

    Format: ``<head>`` or ``<head>|<catalog id>,<catalog id>`` where head is the live content digest,
    ``unlinked`` (the catalogue was unlinked or switched, so no live digest applies) or ``gone``
    (a tombstone was sent). The id list is every catalogue that may still hold the item as a real
    item; a bare ``gone`` or ``unlinked`` means no catalogue does. Legacy values: a bare digest
    means "sent to the catalogue linked then" and ``unlinked:<id>`` means unlinked from ``<id>``.
    None means never sent."""
    if value is None:
        return None, frozenset()
    text = str(value)
    if text.startswith(UNLINKED_PREFIX):
        return _UNLINKED, frozenset({text[len(UNLINKED_PREFIX):]})
    head, _sep, rest = text.partition("|")
    if _sep:
        return head, frozenset(c for c in rest.split(",") if c)
    if head in (_GONE, _UNLINKED):
        return head, frozenset()
    return head, frozenset({current_catalog_id} if current_catalog_id else ())


def _encode_state(head: str, catalogs: frozenset[str] | set[str]) -> str:
    return head + ("|" + ",".join(sorted(catalogs)) if catalogs else "")


def _reset_items(cursor: Any, channel_id: str, previous_catalog_id: str | None) -> None:
    """Mark every pushed item pending again so the next sync re-sends it (app_backend has no DELETE
    on the items table; the schema is fixed, so no new column).

    Unlinking does not change Meta, so a catalogue may still hold items Samma sent it. Each item
    keeps, in content_hash, the set of catalogues it was sent to (see ``_parse_state``), so a
    variant deleted while another catalogue is linked is still tombstoned in the right catalogue if
    that one is linked again. Items that never had a hash stay null. Tombstones ('gone') keep
    only the catalogues that may still hold a live copy."""
    cursor.execute("select variant_id, content_hash from public.whatsapp_catalogue_items "
                   "where tenant_id = app.current_tenant_id() and channel_id = %s "
                   "and content_hash is not null", (channel_id,))
    for variant_id, value in cursor.fetchall():
        head, catalogs = _parse_state(value, previous_catalog_id)
        state = _encode_state(_GONE if head == _GONE else _UNLINKED, catalogs)
        cursor.execute("update public.whatsapp_catalogue_items set sync_status = 'pending', "
                       "content_hash = %s, last_error = null, last_synced_at = null "
                       "where tenant_id = app.current_tenant_id() and channel_id = %s and variant_id = %s",
                       (state, channel_id, variant_id))
    cursor.execute("update public.whatsapp_catalogue_items set sync_status = 'pending', "
                   "last_error = null, last_synced_at = null "
                   "where tenant_id = app.current_tenant_id() and channel_id = %s "
                   "and content_hash is null", (channel_id,))


def link_catalogue(settings: Settings, tenant_id: str, channel: Mapping[str, Any],
                   catalog_id: str, actor_user_id: str | None = None) -> dict[str, Any]:
    """Store the chosen catalogue id. It must be one Meta lists for this WABA (checked fresh).
    Linking does NOT turn sending on and changes nothing in Meta."""
    catalog_id = str(catalog_id or "").strip()
    if not whatsapp.CATALOG_ID_RE.fullmatch(catalog_id):
        raise ServiceError("Choose one of the catalogues listed.", 400)
    try:
        catalogs, _given = list_catalogues(settings, tenant_id, channel)
    except meta_graph.MetaGraphError as error:
        raise CatalogueSyncUnavailable(_meta_error(error), 502) from None
    if catalog_id not in {str(c.get("id")) for c in catalogs}:
        raise ServiceError("That catalogue is not available to this WhatsApp account.", 409)
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute("select catalog_id from public.whatsapp_catalogue_links "
                           "where tenant_id = app.current_tenant_id() and channel_id = %s for update",
                           (str(channel["id"]),))
            existing = cursor.fetchone()
            if existing is not None and str(existing[0]) == catalog_id:
                # Same catalogue chosen again: keep its sync state, just ask for a fresh sync.
                cursor.execute(
                    "update public.whatsapp_catalogue_links set sync_status = 'pending', last_error = null, "
                    "dirty_at = now() where tenant_id = app.current_tenant_id() and channel_id = %s "
                    "returning *", (str(channel["id"]),))
                return _row(cursor, cursor.fetchone())
            # A different (or first) catalogue is a NEW link: nothing was ever pushed to it. Sending
            # stays off and the background worker stays idle until the owner presses Sync now.
            _reset_items(cursor, str(channel["id"]), str(existing[0]) if existing else None)
            cursor.execute(
                "insert into public.whatsapp_catalogue_links (tenant_id, channel_id, catalog_id, "
                "sync_status, dirty_at) values (app.current_tenant_id(), %s, %s, 'pending', now()) "
                "on conflict (tenant_id, channel_id) do update set catalog_id = excluded.catalog_id, "
                "send_enabled = false, last_synced_at = null, sync_status = 'pending', last_error = null, "
                "dirty_at = now() returning *", (str(channel["id"]), catalog_id))
            return _row(cursor, cursor.fetchone())
    except Exception as error:  # noqa: BLE001
        if _missing_table(error):
            raise CatalogueSyncUnavailable("WhatsApp catalogue sync is not set up on this server yet.", 503) from None
        raise


def unlink_catalogue(settings: Settings, tenant_id: str, channel_id: str) -> None:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute("delete from public.whatsapp_catalogue_links "
                       "where tenant_id = app.current_tenant_id() and channel_id = %s "
                       "returning catalog_id", (str(channel_id),))
        removed = cursor.fetchone()
        _reset_items(cursor, str(channel_id), str(removed[0]) if removed else None)


def set_send_enabled(settings: Settings, tenant_id: str, channel_id: str, enabled: bool) -> bool:
    """The tenant setting: send catalogue messages instead of the text lists. Needs a link."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute("update public.whatsapp_catalogue_links set send_enabled = %s "
                       "where tenant_id = app.current_tenant_id() and channel_id = %s",
                       (bool(enabled), str(channel_id)))
        return cursor.rowcount == 1


def set_catalogue_visible(settings: Settings, tenant_id: str, channel: Mapping[str, Any],
                          visible: bool) -> None:
    """"Show catalogue in WhatsApp": cart and catalogue button visibility on the number, through
    Meta's commerce settings endpoint. Called only from an explicit owner click."""
    if get_link(settings, tenant_id, str(channel["id"])) is None:
        raise ServiceError("Link a catalogue first.", 409)
    token, _waba = _credentials(settings, tenant_id, channel, messaging=True)
    try:
        meta_graph.set_commerce_settings(settings.whatsapp_graph_api_version, token,
                                         str(channel["phone_number_id"]),
                                         cart_enabled=visible, catalog_visible=visible)
    except meta_graph.MetaGraphError as error:
        raise CatalogueSyncUnavailable(_meta_error(error), 502) from None


# ----------------------------------------------------------------------------- item building
def _price_ok(value: Any) -> Decimal | None:
    try:
        price = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return price.quantize(Decimal("0.01")) if price.is_finite() and price > 0 else None


def _image(variant: Mapping[str, Any], product: Mapping[str, Any]) -> str | None:
    """The product photo (T1054 stores it in ``attributes.image_url``; absent before T1054)."""
    for source in (variant, product):
        attributes = source.get("attributes")
        url = attributes.get("image_url") if isinstance(attributes, dict) else None
        if isinstance(url, str) and url.startswith("https://") and len(url) <= 2000:
            return url
    return None


def _link(variant: Mapping[str, Any], product: Mapping[str, Any]) -> str | None:
    for source in (variant, product):
        attributes = source.get("attributes")
        url = attributes.get("link") if isinstance(attributes, dict) else None
        if isinstance(url, str) and url.startswith("https://") and len(url) <= 2000:
            return url
    return None


def format_price(price: Decimal, currency: str) -> str:
    """Meta's textual price form ("1500.00 KES"). Isolated so a doc correction is one line."""
    return f"{price:.2f} {currency}"


TITLE_MAX = 100          # Meta: title at most 100 characters
DESCRIPTION_MAX = 5000   # Meta: description at most 5,000 characters
SKU_MAX = 100            # Meta: item id (our retailer id) at most 100 characters


def business_page_url(settings: Settings, tenant: Mapping[str, Any]) -> str | None:
    """A stable public https page for one business, used as the item ``link`` when a product has
    none (Meta requires a link on every item). No public catalogue page exists in this codebase, so
    this is a stable per-business URL on the platform's public domain; it never holds a phone number."""
    base = str(getattr(settings, "public_url", None) or "").strip().rstrip("/")
    slug = str(tenant.get("slug") or "").strip().lower()
    if not base.startswith("https://") or not slug or not all(c.isalnum() or c == "-" for c in slug):
        return None
    return f"{base}/b/{slug}"


def build_item(variant: Mapping[str, Any], product: Mapping[str, Any], currency: str, *,
               brand: str = "", fallback_link: str | None = None) -> dict[str, Any]:
    """One catalogue entry: ``{"data": {...}, "available": bool, "error": str|None}``.

    A hidden / deactivated / out-of-stock item is sent as ``out of stock`` (never deleted). An item
    Meta would reject (no usable price, no image, no link, no brand) carries a plain ``error`` and
    is not pushed. Field rules checked against Meta's Catalog Batch docs on 22 Dec 2026:
    ``link`` and ``brand`` are required, ``title`` is at most 100 characters, ``image`` (a list of
    ``{"url"}``) is sent beside ``image_link``.
    """
    excluded = not included(product)  # T1090: switched off for WhatsApp, treated like a hidden item
    live = (variant.get("is_active") is not False and product.get("is_active") is not False
            and variant.get("availability") != "OUT_OF_STOCK" and not excluded)
    price = _price_ok(variant.get("price"))
    image = _image(variant, product)
    link = _link(variant, product) or fallback_link
    brand = str(brand or "").strip()[:100]
    title = f"{product.get('name') or ''} - {variant.get('name') or ''}".strip(" -")[:TITLE_MAX].strip()
    error = None
    if price is None:
        error = "Price invalid"
    elif not currency:
        error = "Currency missing"
    elif image is None:
        error = "Missing image"
    elif not title:
        error = "Name missing"
    elif not brand:
        error = "Business name missing"
    elif not link:
        error = "Link missing"
    data: dict[str, Any] = {
        "id": retailer_id(variant["id"]),
        "title": title,
        "description": (str(product.get("description") or title))[:DESCRIPTION_MAX] or title,
        "availability": "in stock" if live else "out of stock",
        "condition": "new",
        "price": format_price(price, currency) if price is not None else "",
        "image_link": image or "",
        "image": [{"url": image}] if image else [],
        "brand": brand,
        "link": link or "",
    }
    if product.get("category"):
        data["product_type"] = str(product["category"])[:750]
    return {"data": data, "available": live, "error": error, "excluded": excluded}


def content_hash(item: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(item["data"], sort_keys=True).encode()).hexdigest()


def _error_label(message: Any) -> str:
    """Map one Meta per-item message to a short owner-readable label (never raw provider text)."""
    text = str(message or "").lower()
    for needle, label in (("image", "Image rejected by Meta"), ("price", "Price invalid"),
                          ("currency", "Currency not accepted"), ("title", "Name rejected by Meta"),
                          ("description", "Description rejected by Meta"),
                          ("link", "Link rejected by Meta"), ("brand", "Brand rejected by Meta"), ("availability", "Availability rejected")):
        if needle in text:
            return label
    return "Rejected by Meta"


# ----------------------------------------------------------------------------- sync
def _read_catalogue(settings: Settings, tenant_id: str
                    ) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
    """(products, currency, tenant row with the business name and slug) for one tenant."""
    with tenant_admin(tenant_id, settings.app_database_url) as ta:
        products = ta.list_catalogue() or []
        tenant_settings = ta.get_settings() or {}
        tenant = ta.get_tenant() or {}
    return products, str(tenant_settings.get("currency") or "").strip().upper(), tenant


def _post_with_backoff(call: Callable[[], Any], sleep: Callable[[float], None]) -> Any:
    """Run one Meta call, retrying a rate-limit answer with exponential backoff (1 s, 2 s, 4 s)."""
    delay = 1.0
    for attempt in range(MAX_BACKOFF_RETRIES + 1):
        try:
            return call()
        except meta_graph.MetaGraphError as error:
            if error.meta_code in RATE_LIMIT_CODES and attempt < MAX_BACKOFF_RETRIES:
                sleep(delay)
                delay *= 2
                continue
            raise


def sync_catalogue(settings: Settings, tenant_id: str, channel: Mapping[str, Any], *,
                   force: bool = False, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Push Samma's catalogue to the linked Meta catalogue (one direction). Returns a summary.

    Only changed items are pushed (hash comparison) unless ``force``. A variant that no longer
    exists in Samma, or is hidden / inactive / out of stock, is pushed as ``out of stock`` when the
    linked catalogue may already hold it. One that catalogue never held is not sent at all, even
    with ``force`` (T1088, counted as ``skipped``): a sync never adds products customers cannot buy.
    T1090: an option of a product the owner switched off for WhatsApp follows the same rules, but is
    counted as ``excluded`` instead of ``skipped`` (also while it sits unchanged as out of stock in Meta);
    one already live is sent as out of stock once and is counted as both ``pushed`` and ``excluded``.
    """
    channel_id = str(channel["id"])
    link = get_link(settings, tenant_id, channel_id)
    if link is None:
        raise ServiceError("No WhatsApp catalogue is linked.", 409)
    catalog_id = link["catalog_id"]
    token, _waba = _credentials(settings, tenant_id, channel)
    version = settings.whatsapp_graph_api_version
    _set_link_status(settings, tenant_id, channel_id, "syncing")
    summary = {"pushed": 0, "unchanged": 0, "errors": 0, "unavailable": 0, "skipped": 0,
               "excluded": 0}
    try:
        products, currency, tenant = _read_catalogue(settings, tenant_id)
        brand = str(tenant.get("name") or "").strip()
        fallback_link = business_page_url(settings, tenant)
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute("select variant_id, content_hash, sync_status from public.whatsapp_catalogue_items "
                           "where tenant_id = app.current_tenant_id() and channel_id = %s", (channel_id,))
            known = {str(r[0]): (*_parse_state(r[1], str(catalog_id)), r[2]) for r in cursor.fetchall()}
        # known[vid] = (head, catalogues the item may be live in, sync_status)
        wanted: dict[str, dict[str, Any]] = {}
        for product in products:
            for variant in product.get("variants") or []:
                wanted[str(variant["id"])] = build_item(
                    variant, product, currency, brand=brand, fallback_link=fallback_link)
        if len(wanted) > MAX_ITEMS:
            raise ServiceError("This catalogue has more than 5,000 options, which is more than one "
                               "WhatsApp catalogue sync handles.", 409)
        # Items we pushed before that no longer exist in Samma: mark unavailable, never delete.
        gone = [vid for vid in known if vid not in wanted]
        results: dict[str, tuple[str, str | None, str | None]] = {}
        requests: list[tuple[str, dict[str, Any]]] = []
        for vid, item in wanted.items():
            digest = content_hash(item)
            previous = known.get(vid)
            data = item["data"]
            if not item["available"]:
                if previous is None or str(catalog_id) not in previous[1]:
                    # Never in the linked catalogue: not sent, and never an error. Only an old error
                    # is cleared; the row stays unsynced and keeps any other catalogues it is live in.
                    if previous is not None and previous[2] == "error":
                        results[vid] = ("pending", None, None)
                    # T1090: switched-off options are counted apart from hidden / out-of-stock ones.
                    summary["excluded" if item["excluded"] else "skipped"] += 1
                    continue
                if item["error"]:
                    # It may still be on sale in Meta but can no longer be sent in full (for example
                    # its image was removed): mark it out of stock with the fields Meta needs.
                    data = {"id": retailer_id(vid), "availability": "out of stock"}
            elif item["error"]:
                results[vid] = ("error", item["error"], None)
                summary["errors"] += 1
                continue
            if (not force and previous and previous[0] == digest and previous[2] == "ok"
                    and str(catalog_id) in previous[1]):
                # T1090: a switched-off option already sent as out of stock is still "switched off" to the owner.
                summary["excluded" if item["excluded"] else "unchanged"] += 1
                continue
            requests.append((vid, {"method": "UPDATE", "data": data}))
            results[vid] = ("ok", None, _encode_state(
                digest, set(previous[1] if previous else ()) | {str(catalog_id)}))
            if not item["available"]:
                summary["unavailable"] += 1
            if item["excluded"]:
                # Sent as out of stock because it was live: it still counts as switched off for the owner.
                summary["excluded"] += 1
        for vid in gone:
            head, live_in, status_known = known[vid]
            # A tombstone is an upsert of a bare {id, availability}. Push one only when this item
            # may still be live in the currently linked catalogue (it was sent there as a real item
            # and has not been tombstoned there), never with force a second time.
            live_elsewhere = set(live_in) - {str(catalog_id)}
            if str(catalog_id) not in live_in:
                if head != _GONE or status_known != "ok":
                    results[vid] = ("ok", None, _encode_state(_GONE, live_elsewhere))
                summary["unchanged"] += 1
                continue
            data = {"id": retailer_id(vid), "availability": "out of stock"}
            requests.append((vid, {"method": "UPDATE", "data": data}))
            results[vid] = ("ok", None, _encode_state(_GONE, live_elsewhere))
            summary["unavailable"] += 1
        for start in range(0, len(requests), BATCH_SIZE):
            chunk = requests[start:start + BATCH_SIZE]
            # Until Meta confirms them, sent items are recorded as "may be live, not synced", so a later
            # sync sends them again, or marks them out of stock if they were hidden meanwhile. An item
            # already held here keeps its state and only loses "ok"; one re-sent unchanged keeps both.
            new_here = {vid for vid, _request in chunk
                        if vid not in known or str(catalog_id) not in known[vid][1]}
            unconfirmed = {vid: ("pending", None, _encode_state(
                _UNLINKED, set(known[vid][1] if vid in known else ()) | {str(catalog_id)}))
                if vid in new_here else ("pending", None, None)
                for vid, _request in chunk
                if vid in new_here or _parse_state(results[vid][2])[0] != known[vid][0]}
            try:
                handles = _post_with_backoff(lambda c=chunk: meta_graph.items_batch(
                    version, token, catalog_id, [r for _v, r in c]), sleep)
            except meta_graph.MetaGraphError as error:
                if error.ambiguous:  # Meta may have accepted the batch
                    _store_results(settings, tenant_id, channel_id, unconfirmed)
                raise
            if not handles:
                # Meta ingested nothing from this batch: say so on every item instead of a crash.
                for vid, _request in chunk:
                    results[vid] = ("error", "Meta did not ingest this item", None)
                    summary["errors"] += 1
                continue
            _store_results(settings, tenant_id, channel_id, unconfirmed)
            status = _post_with_backoff(lambda h=handles[0]: meta_graph.check_batch_request_status(
                version, token, catalog_id, h), sleep)
            by_id = {str(e.get("id") or e.get("retailer_id") or ""): e for e in (status.get("errors") or [])
                     if isinstance(e, dict)}
            for vid, request in chunk:
                failure = by_id.get(request["data"]["id"])
                if failure is not None:
                    # A new item Meta rejected is not in this catalogue: undo the "may be live" record.
                    state = _encode_state(_UNLINKED, known[vid][1] if vid in known else frozenset()) \
                        if vid in new_here else None
                    results[vid] = ("error", _error_label(failure.get("message")), state)
                    summary["errors"] += 1
                else:
                    summary["pushed"] += 1
        _store_results(settings, tenant_id, channel_id, results)
        _set_link_status(settings, tenant_id, channel_id, "error" if summary["errors"] else "ok",
                         error=f"{summary['errors']} item(s) need attention" if summary["errors"] else None,
                         synced=True)
    except meta_graph.MetaGraphError as error:
        message = _meta_error(error)
        _set_link_status(settings, tenant_id, channel_id, "error", error=message)
        raise CatalogueSyncUnavailable(message, 502) from None
    except ServiceError as error:
        _set_link_status(settings, tenant_id, channel_id, "error", error=error.message)
        raise
    return summary


def sync_message(summary: Mapping[str, int]) -> str:
    """What "Sync now" did, for the owner, in plain words. Parts that are zero are left out."""
    def count(key: str) -> int:
        return int(summary.get(key) or 0)

    sent, excluded, skipped = count("pushed"), count("excluded"), count("skipped")
    parts = ["Sync finished."]
    parts.append(f"{sent} item{'' if sent == 1 else 's'} {'was' if sent == 1 else 'were'} sent."
                 if sent else "Nothing new to send.")
    if excluded:
        parts.append(f"{excluded} {'is' if excluded == 1 else 'are'} switched off for WhatsApp.")
    if skipped:
        parts.append(f"{skipped} hidden or out-of-stock item{'' if skipped == 1 else 's'} "
                     f"{'was' if skipped == 1 else 'were'} not sent.")
    if count("errors"):
        parts.append("Items that need attention are listed below.")
    return " ".join(parts)


def _set_link_status(settings: Settings, tenant_id: str, channel_id: str, status: str, *,
                     error: str | None = None, synced: bool = False) -> None:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "update public.whatsapp_catalogue_links set sync_status = %s, last_error = %s, "
            "dirty_at = case when %s then null else dirty_at end, "
            "last_synced_at = case when %s then now() else last_synced_at end "
            "where tenant_id = app.current_tenant_id() and channel_id = %s",
            (status, (error or None) and error[:300], synced, synced, channel_id))


def _store_results(settings: Settings, tenant_id: str, channel_id: str,
                   results: Mapping[str, tuple[str, str | None, str | None]]) -> None:
    if not results:
        return
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        for vid, (status, error, digest) in results.items():
            cursor.execute(
                "insert into public.whatsapp_catalogue_items (tenant_id, channel_id, variant_id, "
                "retailer_id, sync_status, last_error, content_hash, last_synced_at, updated_at) "
                "values (app.current_tenant_id(), %s, %s, %s, %s, %s, %s, "
                "case when %s = 'ok' then now() end, now()) "
                "on conflict (channel_id, variant_id) do update set sync_status = excluded.sync_status, "
                "last_error = excluded.last_error, "
                "content_hash = coalesce(excluded.content_hash, public.whatsapp_catalogue_items.content_hash), "
                "last_synced_at = coalesce(excluded.last_synced_at, public.whatsapp_catalogue_items.last_synced_at), "
                "updated_at = now()",
                (channel_id, vid, retailer_id(vid), status, (error or None) and error[:300], digest, status))


def item_errors(settings: Settings, tenant_id: str, channel_id: str) -> dict[str, str]:
    """variant id -> short error, for the catalogue editor ("Missing image", "Price invalid")."""
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute("select variant_id, last_error from public.whatsapp_catalogue_items "
                           "where tenant_id = app.current_tenant_id() and channel_id = %s "
                           "and sync_status = 'error'", (str(channel_id),))
            return {str(v): e or "Needs attention" for v, e in cursor.fetchall()}
    except Exception as error:  # noqa: BLE001
        if _missing_table(error):
            return {}
        raise


def item_names(settings: Settings, tenant_id: str, variant_ids: list[str]) -> dict[str, str]:
    """variant id -> "Product - Option", so an item that needs attention is named, never shown as an id."""
    if not variant_ids:
        return {}
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select v.id, p.name, v.name from public.product_variants v join public.products p "
            "on p.id = v.product_id and p.tenant_id = v.tenant_id "
            "where v.tenant_id = app.current_tenant_id() and v.id = any(%s::uuid[])", (list(variant_ids),))
        return {str(i): f"{product or ''} - {option or ''}".strip(" -") for i, product, option in cursor.fetchall()}


_last_checked: dict[str, float] = {}


def run_due_sync(settings: Settings, tenant_id: str, *, now: float | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> int:
    """Worker job (one tenant): sync every linked channel at most once per debounce window.

    Debounce: a tenant's catalogue is looked at once per ``SYNC_DEBOUNCE_SECONDS``, so a burst of
    edits becomes one sync; unchanged items are not pushed again (content hash). A channel is only
    background-synced after the owner's first explicit "Sync now" has completed
    (``last_synced_at`` is set); linking alone never pushes. Returns the number of channels synced.
    """
    clock = time.monotonic() if now is None else now
    if clock - _last_checked.get(tenant_id, -1e9) < SYNC_DEBOUNCE_SECONDS:
        return 0
    _last_checked[tenant_id] = clock
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(
                "select c.* from public.tenant_channels c join public.whatsapp_catalogue_links l "
                "on l.channel_id = c.id and l.tenant_id = c.tenant_id "
                "where c.tenant_id = app.current_tenant_id() and c.status = 'active' "
                # Only after the owner's explicit first "Sync now" has completed: linking alone
                # must never push products to Meta.
                "and l.last_synced_at is not null")
            channels = [_row(cursor, r) for r in cursor.fetchall()]
    except Exception as error:  # noqa: BLE001
        if _missing_table(error):
            return 0
        raise
    done = 0
    for channel in channels:
        try:
            sync_catalogue(settings, tenant_id, channel, sleep=sleep)
            done += 1
        except ServiceError as error:
            logger.warning("Catalogue sync failed tenant=%s channel=%s reason=%s", tenant_id,
                           channel.get("id"), error.message[:120])
    return done


# ----------------------------------------------------------------------------- sending
def _synced_retailer_ids(settings: Settings, tenant_id: str, channel_id: str,
                         variant_ids: list[str] | None = None) -> dict[str, str]:
    """Retailer ids that may be sent as cards. T1090: never those of a product switched off for WhatsApp,
    even when its row is still 'ok' (the owner may not have synced since)."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        sql = ("select i.variant_id, i.retailer_id from public.whatsapp_catalogue_items i "
               "join public.product_variants v on v.id = i.variant_id and v.tenant_id = i.tenant_id "
               "join public.products p on p.id = v.product_id and p.tenant_id = v.tenant_id "
               "where i.tenant_id = app.current_tenant_id() and i.channel_id = %s and i.sync_status = 'ok' "
               "and i.content_hash is not null and i.content_hash not like 'gone%%' "
               "and i.content_hash not like 'unlinked%%' "
               "and coalesce(p.attributes -> %s, 'null'::jsonb) <> 'false'::jsonb")
        params: list[Any] = [str(channel_id), ATTRIBUTE_KEY]
        if variant_ids is not None:
            sql += " and i.variant_id = any(%s::uuid[])"
            params.append(variant_ids)
        cursor.execute(sql, params)
        return {str(v): r for v, r in cursor.fetchall()}


def browse_sections(settings: Settings, tenant_id: str, channel_id: str,
                    products: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Multi-product sections for "Browse products": one section per category, only products that
    are shown, in stock and synced. At most 10 sections and 30 items; [] when nothing qualifies
    (the caller then keeps the text list)."""
    synced = _synced_retailer_ids(settings, tenant_id, channel_id)
    sections: list[dict[str, Any]] = []
    total = 0
    by_category: dict[str, list[str]] = {}
    for product in products:
        if product.get("is_active") is False or not included(product):
            continue
        category = str(product.get("category") or "").strip() or "Products"
        for variant in product.get("variants") or []:
            rid = synced.get(str(variant["id"]))
            if rid and variant.get("is_active") is not False and variant.get("availability") != "OUT_OF_STOCK":
                by_category.setdefault(category, []).append(rid)
                break  # one card per product: its first available option
    for title in sorted(by_category, key=str.lower)[:MPM_MAX_SECTIONS]:
        room = MPM_MAX_ITEMS - total
        if room <= 0:
            break
        ids = by_category[title][:room]
        total += len(ids)
        sections.append({"title": title, "retailer_ids": ids})
    return sections


def single_product_retailer(settings: Settings, tenant_id: str, channel_id: str,
                            variant_ids: list[str]) -> str | None:
    """The retailer id of the first synced variant among ``variant_ids``, else None."""
    synced = _synced_retailer_ids(settings, tenant_id, channel_id, variant_ids)
    for vid in variant_ids:
        if vid in synced:
            return synced[vid]
    return None


def product_card_for_ai(settings: Settings, tenant_id: str, channel_id: str | None,
                        variant_ids: list[str]) -> dict[str, Any] | None:
    """For a grounded AI answer about one single-option product: the link and the synced retailer id
    to send it as a product card, or None (not linked, sending off, not synced) so the ordinary
    reply goes out. Never raises."""
    try:
        if not variant_ids or not channel_id:
            return None
        link = sending_link(settings, tenant_id, channel_id)
        if link is None:
            return None
        retailer = single_product_retailer(settings, tenant_id, str(link["channel_id"]), variant_ids)
        return {"link": link, "retailer": retailer} if retailer else None
    except Exception:  # noqa: BLE001
        return None


def send_catalogue_reply(settings: Settings, tenant_id: str, channel: Mapping[str, Any],
                         recipient: str, *, kind: str, link: Mapping[str, Any], header: str = "",
                         body: str = "", sections: list[dict[str, Any]] | None = None,
                         retailer: str | None = None, footer: str | None = None) -> str:
    """Send one catalogue message (``mpm`` / ``spm`` / ``catalog``). Raises on any failure; the
    caller (``_send_menu_reply``) falls back to today's text list on a definite rejection."""
    common = dict(phone_number_id=str(channel["phone_number_id"]), tenant_id=tenant_id,
                  credentials_ref=channel.get("credentials_ref"), recipient=recipient)
    if kind == "mpm":
        return whatsapp.send_multi_product(settings, catalog_id=link["catalog_id"], header=header,
                                           body=body, sections=sections or [], footer=footer, **common)
    if kind == "spm":
        return whatsapp.send_single_product(settings, catalog_id=link["catalog_id"],
                                            retailer_id=retailer or "", body=body or None,
                                            footer=footer, **common)
    if kind == "catalog":
        return whatsapp.send_catalog_message(settings, body=body, thumbnail_retailer_id=retailer,
                                             footer=footer, **common)
    raise ValueError("Unknown catalogue message kind.")


def mpm_template_components(sections: list[dict[str, Any]], thumbnail_retailer_id: str) -> list[dict[str, Any]]:
    """The ``components`` of an MPM template SEND (button of type MPM with product sections).
    Promotion templates themselves are created in Meta's template flow; this builds the send body
    from retailer ids (T1054's template editor is not on this base: see docs/WHATSAPP_CATALOGUE.md)."""
    total = sum(len(s.get("retailer_ids") or []) for s in sections)
    if not sections or len(sections) > MPM_MAX_SECTIONS or not 1 <= total <= MPM_MAX_ITEMS:
        raise ValueError("An MPM template takes 1-10 sections and 1-30 products.")
    return [{"type": "button", "sub_type": "mpm", "index": 0, "parameters": [{
        "type": "action", "action": {
            "thumbnail_product_retailer_id": whatsapp._require_retailer(thumbnail_retailer_id),
            "sections": [{"title": str(s["title"])[:24], "product_items": [
                {"product_retailer_id": whatsapp._require_retailer(i)} for i in s["retailer_ids"]]}
                for s in sections]}}]}]


# ----------------------------------------------------------------------------- cart orders
ORDER_NOTE_TITLE = "Order from WhatsApp cart"


def cart_link_for(settings: Settings, tenant_id: str, channel_id: str, catalog_id: str) -> dict[str, Any] | None:
    """The link when this cart belongs to the catalogue we linked (any other catalogue is ignored)."""
    link = get_link(settings, tenant_id, channel_id)
    return link if link and link["catalog_id"] == catalog_id else None


def _resolve_cart(settings: Settings, tenant_id: str, items: list[dict[str, Any]]):
    """Map cart lines to live catalogue variants. Returns (lines, unavailable_names)."""
    wanted: dict[str, int] = {}
    unknown = 0
    for item in items:
        vid = variant_id_from_retailer(item.get("retailer_id"))
        quantity = item.get("quantity")
        if vid is None or not isinstance(quantity, int) or not 1 <= quantity <= 1000:
            unknown += 1
            continue
        wanted[vid] = wanted.get(vid, 0) + quantity
    lines: list[dict[str, Any]] = []
    unavailable: list[str] = []
    found: set[str] = set()
    if wanted:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(
                "select v.id, v.name, v.price, v.sku, v.is_active, v.availability, p.id, p.name, p.is_active "
                "from public.product_variants v join public.products p "
                "on p.id = v.product_id and p.tenant_id = v.tenant_id "
                "where v.tenant_id = app.current_tenant_id() and v.id = any(%s::uuid[])",
                (list(wanted),))
            for vid, vname, price, sku, v_active, availability, pid, pname, p_active in cursor.fetchall():
                found.add(str(vid))
                title = f"{pname} - {vname}"
                if not (v_active and p_active) or availability == "OUT_OF_STOCK":
                    unavailable.append(title)
                    continue
                lines.append({"variant_id": str(vid), "product_id": str(pid), "name": title,
                              "sku": sku, "unit_price": price, "quantity": wanted[str(vid)]})
    unknown += len([v for v in wanted if v not in found])
    return lines, unavailable, unknown


def process_cart_order(settings: Settings, tenant_id: str, *, message_id: str, customer_wa_id: str,
                       customer_name: str | None, items: list[dict[str, Any]],
                       quotations_on: bool) -> dict[str, Any]:
    """Turn one cart into a quotation request or an order, priced from Samma's catalogue.

    Idempotent on ``message_id`` (the quotation and the order both carry it as their key, so a
    redelivered webhook returns the same record). Returns ``{"kind", "text", ...}`` where kind is
    ``quotation``, ``order`` or ``none`` (nothing could be created: offer a person).
    """
    lines, unavailable, unknown = _resolve_cart(settings, tenant_id, items)
    missing_text = ""
    if unavailable or unknown:
        parts = list(unavailable) + ([f"{unknown} item(s) we could not find"] if unknown else [])
        missing_text = "\n\nThese items are not available right now: " + "; ".join(parts) + "."
    if not lines:
        return {"kind": "none", "unavailable": unavailable, "unknown": unknown,
                "text": "Sorry, none of the items in your cart are available right now." + missing_text +
                        "\nReply STAFF and a person from our team will help you."}
    if quotations_on:
        from saas import quotations as saas_quotations  # noqa: PLC0415

        quotation = saas_quotations.create_quotation(
            settings, tenant_id, customer_name=customer_name or "WhatsApp customer",
            customer_contact=None, selections=[(l["variant_id"], l["quantity"]) for l in lines],
            source="whatsapp", customer_wa_id=customer_wa_id, idempotency_key=message_id)
        text = (saas_quotations.format_customer_summary(quotation) if quotation.get("lines")
                else saas_quotations.fallback_customer_summary(quotation))
        return {"kind": "quotation", "quotation": quotation, "unavailable": unavailable,
                "unknown": unknown, "text": text + missing_text}
    with tenant_admin(tenant_id, settings.app_database_url) as ta:
        existing = ta._one("select id from public.orders where tenant_id = app.current_tenant_id() "
                           "and idempotency_key = %s", (message_id,))
        if existing:
            order_id = str(existing["id"])
        else:
            tenant_settings = ta.get_settings() or {}
            order_id = ta.create_order(idempotency_key=message_id, whatsapp_wa_id=customer_wa_id,
                                       customer_name=customer_name,
                                       currency=str(tenant_settings.get("currency") or "KES"))
            for line in lines:
                ta.add_order_item(order_id, name=line["name"], quantity=line["quantity"],
                                  unit_price=line["unit_price"], variant_id=line["variant_id"],
                                  product_id=line["product_id"], sku=line["sku"])
        quote = ta.quote_order(order_id)
    summary = [f"Thank you! We received your order {quote['order_number']}:"]
    for item in quote["items"]:
        summary.append(f"{item['quantity']} x {item['name']} - {quote['currency']} {item['line_total']}")
    summary.append(f"Total: {quote['currency']} {quote['total']}")
    summary.append("Our team will confirm availability and next steps with you before anything is paid.")
    return {"kind": "order", "order": quote, "unavailable": unavailable, "unknown": unknown,
            "text": "\n".join(summary) + missing_text}
