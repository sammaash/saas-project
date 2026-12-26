"""Catalogue management for one tenant (products and variants, prices, activation)."""

from __future__ import annotations

import re
import uuid
from typing import Any

from saas import paging
from saas.tenant_admin import tenant_admin

from ..config import Settings
from .validation import ServiceError, translated

from . import audit, product_images, validation as v, whatsapp_catalogue as wa_catalogue


def list_catalogue(
    settings: Settings, tenant_id: str, *, limit: int | None = None, offset: int = 0
) -> list[dict[str, Any]]:
    """The catalogue; with ``limit`` only one page of products (and their variants)."""
    with translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        if limit is None:
            return ta.list_catalogue()
        return ta.list_catalogue(limit=limit, offset=offset)


def _product_values(form: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": v.text(form.get("name"), "Product name"),
        "description": v.text(form.get("description"), "Description", max_length=2000, required=False),
        "category": v.text(form.get("category"), "Category", max_length=100, required=False),
        "sort_order": v.integer(form.get("sort_order"), "Sort order"),
        "attributes": v.json_object(form.get("attributes"), "Attributes"),
    }


def _variant_values(form: dict[str, Any]) -> dict[str, Any]:
    return {
        "code": v.text(form.get("code"), "Variant code", max_length=100),
        "sku": v.text(form.get("sku") or form.get("code"), "SKU", max_length=100),
        "name": v.text(form.get("name"), "Variant name"),
        "price": v.price(form.get("price")),
        "attributes": v.json_object(form.get("attributes"), "Attributes"),
        "sort_order": v.integer(form.get("sort_order"), "Sort order"),
    }


def _optional_nonnegative_integer(value: Any, label: str) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    result = v.integer(value, label)
    if result < 0:
        raise v.ServiceError(f"{label} must not be negative.")
    return result


def set_variant_availability(
    settings: Settings,
    admin_id: str,
    tenant_id: str,
    variant_id: str,
    form: dict[str, Any],
) -> None:
    variant_id = v.uuid_value(variant_id, "Variant")
    availability = str(form.get("availability") or "").strip().upper()
    if availability not in {"IN_STOCK", "OUT_OF_STOCK", "MADE_TO_ORDER"}:
        raise v.ServiceError("Availability must be IN_STOCK, OUT_OF_STOCK or MADE_TO_ORDER.")
    stock_quantity = _optional_nonnegative_integer(form.get("stock_quantity"), "Stock quantity")
    reorder_level = _optional_nonnegative_integer(form.get("reorder_level"), "Reorder level")
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        if not ta.update_variant(
            variant_id,
            availability=availability,
            stock_quantity=stock_quantity,
            reorder_level=reorder_level,
        ):
            raise v.ServiceError("Variant not found.", 404)
        audit.record(
            settings,
            admin_id,
            tenant_id,
            "catalogue.variant_availability_updated",
            "product_variant",
            variant_id,
            {
                "availability": availability,
                "stock_quantity": stock_quantity,
                "reorder_level": reorder_level,
            },
        )


def create_product(settings: Settings, admin_id: str, tenant_id: str, form: dict[str, Any]) -> str:
    values = _product_values(form)
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        product_id = ta.create_product(**values)
        audit.record(settings, admin_id, tenant_id, "catalogue.product_created", "product", product_id,
                     {"name": values["name"]})
    return product_id


def update_product(
    settings: Settings, admin_id: str, tenant_id: str, product_id: str, form: dict[str, Any]
) -> None:
    product_id = v.uuid_value(product_id, "Product")
    values = _product_values(form)
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        if not ta.update_product(product_id, **values):
            raise v.ServiceError("Product not found.", 404)
        audit.record(settings, admin_id, tenant_id, "catalogue.product_updated", "product", product_id,
                     {"name": values["name"]})


def set_product_active(
    settings: Settings, admin_id: str, tenant_id: str, product_id: str, active: bool
) -> None:
    product_id = v.uuid_value(product_id, "Product")
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        if not ta.update_product(product_id, is_active=active):
            raise v.ServiceError("Product not found.", 404)
        audit.record(settings, admin_id, tenant_id, "catalogue.product_activated" if active
                     else "catalogue.product_deactivated", "product", product_id)


def create_variant(
    settings: Settings, admin_id: str, tenant_id: str, product_id: str, form: dict[str, Any]
) -> str:
    product_id = v.uuid_value(product_id, "Product")
    values = _variant_values(form)
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        if ta.get_product(product_id) is None:
            raise v.ServiceError("Product not found.", 404)
        variant_id = ta.create_variant(product_id, **values)
        audit.record(settings, admin_id, tenant_id, "catalogue.variant_created", "product_variant", variant_id,
                     {"product_id": product_id, "code": values["code"], "price": str(values["price"])})
    return variant_id


def update_variant(
    settings: Settings, admin_id: str, tenant_id: str, variant_id: str, form: dict[str, Any]
) -> None:
    variant_id = v.uuid_value(variant_id, "Variant")
    values = _variant_values(form)
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        previous = ta.get_variant(variant_id)
        if previous is None:
            raise v.ServiceError("Variant not found.", 404)
        if not form.get("sku"):
            values["sku"] = previous["sku"]
        if not ta.update_variant(variant_id, **values):
            raise v.ServiceError("Variant not found.", 404)
        audit.record(settings, admin_id, tenant_id, "catalogue.variant_updated", "product_variant", variant_id,
                     {"code": values["code"], "old_price": str(previous["price"]),
                      "price": str(values["price"])})


def set_variant_active(
    settings: Settings, admin_id: str, tenant_id: str, variant_id: str, active: bool
) -> None:
    variant_id = v.uuid_value(variant_id, "Variant")
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        if not ta.update_variant(variant_id, is_active=active):
            raise v.ServiceError("Variant not found.", 404)
        audit.record(settings, admin_id, tenant_id, "catalogue.variant_activated" if active
                     else "catalogue.variant_deactivated", "product_variant", variant_id)


# ===========================================================================
# Catalogue workspace: one-form create/save, delete with restore, bulk actions
# ===========================================================================
import re as _re
import secrets as _secrets
import unicodedata as _unicodedata
from datetime import date as _date, datetime as _datetime
from decimal import Decimal as _Decimal
from uuid import UUID as _UUID

AVAILABILITY_CHOICES = ("IN_STOCK", "MADE_TO_ORDER", "OUT_OF_STOCK")
AVAILABILITY_TEXT = {
    "IN_STOCK": "In stock",
    "MADE_TO_ORDER": "Made to order",
    "OUT_OF_STOCK": "Out of stock",
}
PRODUCT_DELETED = "catalogue.product_deleted"
VARIANT_DELETED = "catalogue.variant_deleted"
DELETE_ACTIONS = (PRODUCT_DELETED, VARIANT_DELETED)
MAX_NEW_OPTIONS = 30
MAX_BULK = 200
RECENT_DAYS = 30
#: Deleting this many products at once needs the count typed to confirm.
LARGE_DELETE = 10
#: Entries shown under "Recently deleted" (a bulk delete is one entry).
RECENT_SHOWN = 30


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, _Decimal):
        return str(value)
    if isinstance(value, (_datetime, _date)):
        return value.isoformat()
    if isinstance(value, _UUID):
        return str(value)
    return value


def _code_slug(value: Any, fallback: str = "option") -> str:
    text = _unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode()
    text = _re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return text[:40].strip("-") or fallback


def _first_free(base: str, taken: set[str], *, limit: int) -> str:
    candidate = base[:limit]
    number = 2
    while candidate.lower() in taken:
        suffix = f"-{number}"
        candidate = base[: limit - len(suffix)] + suffix
        number += 1
    return candidate


def _is_unique_violation(error: Exception) -> bool:
    try:
        import psycopg.errors as pg  # noqa: PLC0415
    except ModuleNotFoundError:  # pragma: no cover
        return False
    return isinstance(error, pg.UniqueViolation)


def _constraint(error: Exception) -> str:
    return getattr(getattr(error, "diag", None), "constraint_name", "") or ""


def _stock(value: Any, label: str) -> int | None:
    return _optional_nonnegative_integer(value, label)


def _availability(value: Any, label: str) -> str:
    choice = str(value or "IN_STOCK").strip().upper()
    if choice not in AVAILABILITY_CHOICES:
        raise v.ServiceError(f"{label}: choose In stock, Made to order or Out of stock.")
    return choice


def _option_values(form: dict[str, Any], prefix: str, label: str) -> dict[str, Any]:
    """Validate one option row of the workspace form (name, price, availability, stock)."""
    name = v.text(form.get(f"{prefix}.name"), f"{label} name")
    try:
        price = v.price(form.get(f"{prefix}.price"))
    except v.ServiceError as error:
        raise v.ServiceError(f"{label}: {error.message[0].lower()}{error.message[1:]}") from None
    return {
        "name": name,
        "price": price,
        "availability": _availability(form.get(f"{prefix}.availability"), label),
        "stock_quantity": _stock(form.get(f"{prefix}.stock"), f"{label} stock"),
    }


def _new_option_rows(form: dict[str, Any], start_label: int = 1) -> list[dict[str, Any]]:
    """The filled-in "new option" rows; fully blank rows are ignored."""
    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    for index in range(MAX_NEW_OPTIONS):
        prefix = f"new.{index}"
        name = str(form.get(f"{prefix}.name") or "").strip()
        price = str(form.get(f"{prefix}.price") or "").strip()
        if not name and not price:
            continue
        label = f"New option {len(rows) + len(errors) + start_label}"
        if not name:
            errors.append(f"{label}: enter a name.")
            continue
        if not price:
            errors.append(f"{label} ({name}): enter a price.")
            continue
        try:
            rows.append(_option_values(form, prefix, f"{label} ({name})"))
        except v.ServiceError as error:
            errors.append(error.message)
    if errors:
        raise v.ServiceError(" ".join(errors))
    return rows


def _product_basics(form: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": v.text(form.get("name"), "Product name"),
        "description": v.text(form.get("description"), "Description", max_length=2000,
                              required=False),
        "category": v.text(form.get("category"), "Category", max_length=100, required=False),
    }


def _insert_options(ta: Any, product_id: str, product_name: str,
                    options: list[dict[str, Any]], *, start_sort: int = 0) -> list[str]:
    """Insert options with generated code and SKU, retrying past unique clashes.

    ``code`` is unique per product and ``sku`` per tenant (both compared like the database
    indexes: ``lower(btrim())``). Each insert runs under a savepoint; a clash (for example
    a concurrent Excel import) moves to the next suffix, then to a random one, and finally
    to a clear error instead of a 500.
    """
    current = ta.get_product_variant_codes(product_id)
    taken_codes = {c.lower() for c in current}
    taken_skus = ta.existing_skus()
    product_slug = _code_slug(product_name, "product")
    created: list[str] = []
    for offset, option in enumerate(options):
        base = _code_slug(option["name"])
        for attempt in range(12):
            if attempt < 6:
                code = _first_free(base, taken_codes, limit=100)
                sku = _first_free(f"{product_slug}-{code}", taken_skus, limit=100)
            else:
                tail = _secrets.token_hex(3)
                code = f"{base[:90]}-{tail}"
                sku = f"{product_slug[:40]}-{code}"[:100]
            ta.savepoint("cw_option")
            try:
                variant_id = ta.create_variant(
                    product_id, code=code, name=option["name"], price=option["price"],
                    sort_order=start_sort + offset, sku=sku,
                    availability=option["availability"],
                    stock_quantity=option["stock_quantity"],
                )
            except Exception as error:  # noqa: BLE001 - only unique clashes are retried
                ta.rollback_to("cw_option")
                if not _is_unique_violation(error):
                    raise
                taken_codes.add(code.lower())
                taken_skus.add(sku.lower())
                continue
            ta.release("cw_option")
            taken_codes.add(code.lower())
            taken_skus.add(sku.lower())
            created.append(variant_id)
            break
        else:
            raise v.ServiceError(
                f"Could not create a unique code for option \"{option['name']}\". "
                "Rename the option and try again.", 409)
    return created


def create_product_with_options(
    settings: Settings, admin_id: str, tenant_id: str, form: dict[str, Any]
) -> str:
    """Create a product and all its options in one transaction."""
    basics = _product_basics(form)
    options = _new_option_rows(form)
    if not options:
        raise v.ServiceError("Add at least one option with a name and a price.")
    shown = str(form.get("shown") or "") == "1"
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        ta.savepoint("cw_product")
        try:
            product_id = ta.create_product(**basics, is_active=shown)
        except Exception as error:  # noqa: BLE001
            ta.rollback_to("cw_product")
            if _is_unique_violation(error) and "name" in _constraint(error):
                raise v.ServiceError(
                    f"A product called \"{basics['name']}\" already exists.", 409) from None
            raise
        variant_ids = _insert_options(ta, product_id, basics["name"], options)
        audit.record(settings, admin_id, tenant_id, "catalogue.product_created", "product",
                     product_id, {"name": basics["name"], "options": len(variant_ids)})
        for variant_id, option in zip(variant_ids, options, strict=True):
            audit.record(settings, admin_id, tenant_id, "catalogue.variant_created",
                         "product_variant", variant_id,
                         {"product_id": product_id, "name": option["name"],
                          "price": str(option["price"])})
    return product_id


def save_product(
    settings: Settings, admin_id: str, tenant_id: str, product_id: str, form: dict[str, Any]
) -> None:
    """Save the whole product card: details, every posted option row, new option rows.

    Only name, description, category, shown, and each option's name, price, availability,
    stock and shown are read here. SKU, code, sort order and attributes belong to the
    separate Advanced form, so a basic save never changes them.
    """
    product_id = v.uuid_value(product_id, "Product")
    basics = _product_basics(form)
    shown = str(form.get("shown") or "") == "1"
    image_url = product_images.validate_image_url(form.get("image_url")) if "image_url" in form else None
    # T1090: only a form that really carried the checkbox (its hidden marker) may change the switch.
    wa_marker = str(form.get("whatsapp_catalogue_present") or "") == "1"
    wa_included = str(form.get("whatsapp_catalogue") or "") == "1"
    new_options = _new_option_rows(form)
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        product = ta.lock_product(product_id)
        if product is None:
            raise v.ServiceError("Product not found.", 404)
        current = ta.lock_variants(product_id)
        errors: list[str] = []
        updates: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for position, variant in enumerate(current, start=1):
            prefix = f"opt.{variant['id']}"
            if form.get(f"{prefix}.present") != "1":
                continue  # not on the form: leave it exactly as it is
            label = f"Option {position} ({variant['name']})"
            try:
                values = _option_values(form, prefix, label)
            except v.ServiceError as error:
                errors.append(error.message)
                continue
            values["is_active"] = str(form.get(f"{prefix}.shown") or "") == "1"
            changed = {k: val for k, val in values.items() if variant.get(k) != val}
            if changed:
                updates.append((variant, changed))
        if errors:
            raise v.ServiceError(" ".join(errors))

        wanted = {**basics, "is_active": shown}
        attributes = dict(product.get("attributes") or {})
        if "image_url" in form:
            # Same key the Excel import writes. Only a posted field changes it, and the other
            # attributes are kept exactly as they are.
            if image_url is None:
                attributes.pop("image_url", None)
            else:
                attributes["image_url"] = image_url
        if wa_marker:
            _apply_whatsapp_switch(attributes, wa_included)
        if attributes != (product.get("attributes") or {}):
            wanted["attributes"] = attributes
        product_changes = {
            key: value for key, value in wanted.items() if product.get(key) != value
        }
        if product_changes:
            ta.savepoint("cw_product")
            try:
                ta.update_product(product_id, **product_changes)
            except Exception as error:  # noqa: BLE001
                ta.rollback_to("cw_product")
                if _is_unique_violation(error) and "name" in _constraint(error):
                    raise v.ServiceError(
                        f"A product called \"{basics['name']}\" already exists.", 409) from None
                raise
            audit.record(settings, admin_id, tenant_id, "catalogue.product_updated", "product",
                         product_id, {"name": basics["name"],
                                      "fields": sorted(product_changes)})
        for variant, changed in updates:
            ta.update_variant(str(variant["id"]), **changed)
            detail: dict[str, Any] = {"code": variant["code"], "fields": sorted(changed)}
            if "price" in changed:
                detail.update(old_price=str(variant["price"]), price=str(changed["price"]))
            audit.record(settings, admin_id, tenant_id, "catalogue.variant_updated",
                         "product_variant", str(variant["id"]), detail)
        if new_options:
            start = max((int(v_["sort_order"] or 0) for v_ in current), default=-1) + 1
            created = _insert_options(ta, product_id, basics["name"], new_options,
                                      start_sort=start)
            for variant_id, option in zip(created, new_options, strict=True):
                audit.record(settings, admin_id, tenant_id, "catalogue.variant_created",
                             "product_variant", variant_id,
                             {"product_id": product_id, "name": option["name"],
                              "price": str(option["price"])})


def _apply_whatsapp_switch(attributes: dict[str, Any], include: bool) -> None:
    """On = no key (the default); off = ``false``. Every other attribute is left as it is."""
    if include:
        attributes.pop(wa_catalogue.ATTRIBUTE_KEY, None)
    else:
        attributes[wa_catalogue.ATTRIBUTE_KEY] = False


def set_whatsapp_catalogue(settings: Settings, tenant_id: str, product_id: str, include: bool) -> bool:
    """Tenant dashboard (T1090): switch one product in or out of the WhatsApp catalogue. Only
    ``attributes.whatsapp_catalogue`` changes; the product is locked and its other attributes are kept.
    Saving the same value again writes nothing. Tenant-scoped through ``tenant_admin``."""
    product_id = v.uuid_value(product_id, "Product")
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        product = ta.lock_product(product_id)
        if product is None:
            raise v.ServiceError("Product not found.", 404)
        attributes = dict(product.get("attributes") or {})
        _apply_whatsapp_switch(attributes, bool(include))
        if attributes != (product.get("attributes") or {}):
            ta.update_product(product_id, attributes=attributes)
    return bool(include)


def set_product_image(settings: Settings, tenant_id: str, product_id: str, image_url: Any) -> str | None:
    """Tenant dashboard: set or clear only the product photo link (``attributes.image_url``).

    Same validation as the admin editor (https, no credentials, 2000 characters). Other
    attributes are kept. Tenant-scoped through ``tenant_admin``. Returns the stored link.
    """
    product_id = v.uuid_value(product_id, "Product")
    link = product_images.validate_image_url(image_url)
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        product = ta.lock_product(product_id)
        if product is None:
            raise v.ServiceError("Product not found.", 404)
        attributes = dict(product.get("attributes") or {})
        if link is None:
            attributes.pop("image_url", None)
        else:
            attributes["image_url"] = link
        if attributes != (product.get("attributes") or {}):
            ta.update_product(product_id, attributes=attributes)
    return link


def save_advanced(
    settings: Settings, admin_id: str, tenant_id: str, product_id: str, form: dict[str, Any]
) -> None:
    """The Advanced form: sort order and attributes, and each option's SKU/code/sort/attributes."""
    product_id = v.uuid_value(product_id, "Product")
    product_values = {
        "sort_order": v.integer(form.get("sort_order"), "Sort order"),
        "attributes": v.json_object(form.get("attributes"), "Attributes"),
    }
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        product = ta.lock_product(product_id)
        if product is None:
            raise v.ServiceError("Product not found.", 404)
        changes = {k: val for k, val in product_values.items() if product.get(k) != val}
        if changes:
            ta.update_product(product_id, **changes)
            audit.record(settings, admin_id, tenant_id, "catalogue.product_updated", "product",
                         product_id, {"name": product["name"], "fields": sorted(changes)})
        for position, variant in enumerate(ta.lock_variants(product_id), start=1):
            prefix = f"adv.{variant['id']}"
            if form.get(f"{prefix}.present") != "1":
                continue
            label = f"Option {position} ({variant['name']})"
            values = {
                "sku": v.text(form.get(f"{prefix}.sku"), f"{label} SKU", max_length=100),
                "code": v.text(form.get(f"{prefix}.code"), f"{label} code", max_length=100),
                "sort_order": v.integer(form.get(f"{prefix}.sort"), f"{label} sort order"),
                "attributes": v.json_object(form.get(f"{prefix}.attributes"),
                                            f"{label} attributes"),
                "reorder_level": _stock(form.get(f"{prefix}.reorder"), f"{label} reorder level"),
            }
            changed = {k: val for k, val in values.items() if variant.get(k) != val}
            if not changed:
                continue
            ta.savepoint("cw_adv")
            try:
                ta.update_variant(str(variant["id"]), **changed)
            except Exception as error:  # noqa: BLE001
                ta.rollback_to("cw_adv")
                if _is_unique_violation(error):
                    raise v.ServiceError(
                        f"{label}: that SKU or code is already used by another option.",
                        409) from None
                raise
            audit.record(settings, admin_id, tenant_id, "catalogue.variant_updated",
                         "product_variant", str(variant["id"]),
                         {"code": changed.get("code", variant["code"]),
                          "fields": sorted(changed)})


def set_products_shown(settings: Settings, admin_id: str, tenant_id: str,
                       product_ids: list[str], shown: bool) -> int:
    ids = _product_ids(product_ids)
    changed = 0
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        for product_id in ids:
            product = ta.lock_product(product_id)
            if product is None or bool(product["is_active"]) == shown:
                continue
            ta.update_product(product_id, is_active=shown)
            audit.record(settings, admin_id, tenant_id,
                         "catalogue.product_activated" if shown
                         else "catalogue.product_deactivated", "product", product_id)
            changed += 1
    return changed


def _product_ids(values: list[str]) -> list[str]:
    ids: list[str] = []
    for value in values or []:
        product_id = v.uuid_value(value, "Product")
        if product_id not in ids:
            ids.append(product_id)
    if not ids:
        raise v.ServiceError("Select at least one product.")
    if len(ids) > MAX_BULK:
        raise v.ServiceError(f"Select at most {MAX_BULK} products at a time.")
    return ids


def delete_preview(settings: Settings, tenant_id: str, product_ids: list[str]) -> list[dict[str, Any]]:
    """What a delete would remove, for the confirmation page (no JavaScript)."""
    ids = _product_ids(product_ids)
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        waiting = ta.restock_waiting_counts()
        out = []
        for product in ta.list_catalogue():
            if str(product["id"]) in ids:
                out.append({"id": str(product["id"]), "name": product["name"],
                            "options": len(product["variants"]),
                            "waiting": waiting.get(str(product["id"]), 0)})
    if not out:
        raise v.ServiceError("Product not found.", 404)
    return out


class CountRequired(v.ServiceError):
    """A large delete, or one that empties what customers see, needs the count typed."""


def _delete_guard(ta, ids: list[str]) -> dict[str, Any]:
    shown = {str(p["id"]) for p in ta.list_catalogue() if p.get("is_active")}
    empties = bool(shown) and shown <= set(ids)
    return {"count": len(ids), "empties": empties,
            "needs_count": len(ids) >= LARGE_DELETE or empties}


def delete_guard(settings: Settings, tenant_id: str, product_ids: list[str]) -> dict[str, Any]:
    """Whether deleting these products needs the count typed (for the confirmation page)."""
    ids = _product_ids(product_ids)
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        return _delete_guard(ta, ids)


def _check_count(guard: dict[str, Any], confirm_count: Any) -> None:
    if not guard["needs_count"] or str(confirm_count or "").strip() == str(guard["count"]):
        return
    n = guard["count"]
    if guard["empties"]:
        raise CountRequired(f"This would leave customers with no products. Type {n} to "
                            "confirm.", 409)
    raise CountRequired(f"To delete {n} products at once, type {n} to confirm.", 409)


def delete_products(settings: Settings, admin_id: str, tenant_id: str,
                    product_ids: list[str], confirm_count: Any = None) -> list[str]:
    """Delete products for good, after writing a restorable snapshot of each.

    Snapshot first: every row is locked and copied into an append-only audit event
    before the DELETE runs. If the audit write fails, nothing is deleted. If the
    DELETE fails after the snapshot, the product still exists and the snapshot is
    never offered for restore (the list only shows items that no longer exist).
    """
    ids = _product_ids(product_ids)
    names: list[str] = []
    # One bulk delete is one group under "Recently deleted", restorable in one go.
    batch = {"batch": uuid.uuid4().hex, "batch_size": len(ids)} if len(ids) > 1 else {}
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        _check_count(_delete_guard(ta, ids), confirm_count)
        locked: list[tuple[dict[str, Any], list[dict[str, Any]], list[str]]] = []
        for product_id in ids:
            product = ta.lock_product(product_id)
            if product is None:
                raise v.ServiceError("Product not found. Refresh the page.", 404)
            statuses = ta.lock_restock_statuses(product_id)
            if "sending" in statuses:
                raise v.ServiceError(
                    f"A back-in-stock message for \"{product['name']}\" is being sent right "
                    "now. Try again in a minute.", 409)
            locked.append((product, ta.lock_variants(product_id), statuses))
        for product, variants, statuses in locked:
            snapshot = {"product": _jsonable(product), "variants": _jsonable(variants)}
            audit.record(settings, admin_id, tenant_id, PRODUCT_DELETED, "product",
                         str(product["id"]),
                         {"name": product["name"], "options": len(variants),
                          "restock_removed": sum(s in ("offered", "subscribed")
                                                 for s in statuses),
                          "snapshot": snapshot, **batch})
            if not ta.delete_product(str(product["id"])):
                raise v.ServiceError("Product not found. Refresh the page.", 404)
            names.append(str(product["name"]))
    return names


def delete_variant(settings: Settings, admin_id: str, tenant_id: str, variant_id: str) -> str:
    variant_id = v.uuid_value(variant_id, "Option")
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        variant = ta.lock_variant(variant_id)
        if variant is None:
            raise v.ServiceError("Option not found. Refresh the page.", 404)
        product = ta.get_product(str(variant["product_id"]))
        audit.record(settings, admin_id, tenant_id, VARIANT_DELETED, "product_variant",
                     variant_id,
                     {"name": variant["name"], "product_id": str(variant["product_id"]),
                      "product_name": (product or {}).get("name"),
                      "snapshot": {"variant": _jsonable(variant)}})
        if not ta.delete_variant(variant_id):
            raise v.ServiceError("Option not found. Refresh the page.", 404)
    return str(variant["name"])


def _snapshot_rows(event: dict[str, Any], tenant_id: str) -> tuple[dict | None, list[dict]]:
    """Validate a deletion event's snapshot against the event and this tenant."""
    bad = v.ServiceError("That deleted item cannot be restored.", 409)
    metadata = event.get("metadata")
    snapshot = metadata.get("snapshot") if isinstance(metadata, dict) else None
    if not isinstance(snapshot, dict):
        raise bad
    tenant = str(tenant_id)
    if event["action"] == PRODUCT_DELETED:
        product = snapshot.get("product")
        variants = snapshot.get("variants")
        if (event.get("entity_type") != "product" or not isinstance(product, dict)
                or not isinstance(variants, list)
                or str(product.get("id")) != str(event.get("entity_id"))
                or str(product.get("tenant_id")) != tenant):
            raise bad
        for row in variants:
            if (not isinstance(row, dict) or str(row.get("tenant_id")) != tenant
                    or str(row.get("product_id")) != str(product["id"])):
                raise bad
        return product, variants
    variant = snapshot.get("variant")
    if (event.get("entity_type") != "product_variant" or not isinstance(variant, dict)
            or str(variant.get("id")) != str(event.get("entity_id"))
            or str(variant.get("tenant_id")) != tenant):
        raise bad
    return None, [variant]


def _restore_rows(ta, event: dict[str, Any], tenant_id: str) -> tuple[str, int]:
    """Re-insert one deletion event's snapshot (same ids). Returns (label, options)."""
    product, variants = _snapshot_rows(event, tenant_id)
    if product is not None:
        if ta.existing_ids("products", [str(product["id"])]):
            raise v.ServiceError(f"\u201c{product.get('name')}\u201d already exists.", 409)
        ta.savepoint("cw_restore")
        try:
            ta.insert_product_snapshot(product)
        except Exception as error:  # noqa: BLE001
            ta.rollback_to("cw_restore")
            if _is_unique_violation(error):
                raise v.ServiceError(
                    f"A product called \"{product.get('name')}\" exists now. Rename or "
                    "delete it first.", 409) from None
            raise
        label = str(product.get("name"))
    else:
        parent = ta.lock_product(str(variants[0]["product_id"]))
        if parent is None:
            raise v.ServiceError("Its product was deleted too. Restore the product first.", 409)
        if ta.existing_ids("product_variants", [str(variants[0]["id"])]):
            raise v.ServiceError("This option already exists.", 409)
        label = f"{variants[0].get('name')} ({parent['name']})"
    for row in variants:
        ta.savepoint("cw_restore_v")
        try:
            ta.insert_variant_snapshot(row)
        except Exception as error:  # noqa: BLE001
            ta.rollback_to("cw_restore_v")
            if _is_unique_violation(error):
                raise v.ServiceError(
                    f"Option \"{row.get('name')}\" clashes with an option added since "
                    "(same SKU or code). Change that option first.", 409) from None
            raise
    return label, len(variants)


def _record_restore(settings: Settings, admin_id: str, tenant_id: str, event: dict[str, Any],
                    options: int, extra: dict[str, Any] | None = None) -> None:
    is_product = event["action"] == PRODUCT_DELETED
    audit.record(settings, admin_id, tenant_id,
                 "catalogue.product_restored" if is_product else "catalogue.variant_restored",
                 "product" if is_product else "product_variant",
                 str(event["entity_id"]),
                 {"source_audit_id": event["id"], "options": options, **(extra or {})})


def restore_deleted(settings: Settings, admin_id: str, tenant_id: str, audit_id: Any) -> str:
    """Put a deleted product (with its options) or a deleted option back, same ids."""
    try:
        event_id = int(str(audit_id))
    except (TypeError, ValueError):
        raise v.ServiceError("That deleted item was not found.", 404) from None
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        event = ta.audit_event(event_id)
        if (event is None or str(event.get("tenant_id")) != str(tenant_id)
                or event.get("action") not in DELETE_ACTIONS):
            raise v.ServiceError("That deleted item was not found.", 404)
        _snapshot_rows(event, tenant_id)
        latest = ta.latest_delete_ids(DELETE_ACTIONS, [str(event.get("entity_id"))])
        if latest.get(str(event.get("entity_id"))) != event["id"]:
            raise v.ServiceError("A newer deletion of this item exists; restore that one.", 409)
        label, options = _restore_rows(ta, event, tenant_id)
        _record_restore(settings, admin_id, tenant_id, event, options)
    return label


def restore_batch(settings: Settings, admin_id: str, tenant_id: str, batch: Any) -> list[str]:
    """Restore every product of one bulk delete that is still deleted, all or nothing."""
    batch = str(batch or "")
    if not re.fullmatch(r"[0-9a-f]{32}", batch):
        raise v.ServiceError("That deleted group was not found.", 404)
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        events = [e for e in ta.catalogue_batch_events(PRODUCT_DELETED, batch)
                  if str(e.get("tenant_id")) == str(tenant_id)]
        if not events:
            raise v.ServiceError("That deleted group was not found.", 404)
        for event in events:
            _snapshot_rows(event, tenant_id)
        entity_ids = [str(e["entity_id"]) for e in events]
        latest = ta.latest_delete_ids(DELETE_ACTIONS, entity_ids)
        alive = ta.existing_ids("products", entity_ids)
        todo = [e for e in events if latest.get(str(e["entity_id"])) == e["id"]
                and str(e["entity_id"]) not in alive]
        if not todo:
            raise v.ServiceError("Everything in that group is already back.", 409)
        restored = [(event, *_restore_rows(ta, event, tenant_id)) for event in todo]
        for event, _label, options in restored:
            _record_restore(settings, admin_id, tenant_id, event, options, {"batch": batch})
    return [label for _event, label, _options in restored]


def workspace(
    settings: Settings,
    tenant_id: str,
    *,
    token: str | None = None,
    size: int = paging.DEFAULT_PAGE_SIZE,
    search: str = "",
    status: str = "",
    category: str = "",
    open_product: str = "",
) -> dict[str, Any]:
    """Everything the catalogue workspace shows, read in one tenant transaction.

    One keyset page of products (filters and search run in SQL over the whole catalogue),
    never the whole table. ``open_product`` (an id from ``?open=``) opens its edit form only
    when that product is on this page; an off-page product is never added to the page (the
    page-size cap holds), the page gets a link that finds it by name instead.
    """
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        page = ta.list_catalogue_page(token, size, search=search, status=status, category=category)
        products = page.rows
        opened = None
        open_missing = None
        if open_product:
            try:
                open_product = v.uuid_value(open_product, "Product")
            except ServiceError:
                open_product = ""
        if open_product:
            opened = next((p for p in products if str(p["id"]) == open_product), None)
            if opened is None:
                off_page = ta.get_catalogue_product(open_product)
                if off_page is not None:
                    open_missing = {"id": str(off_page["id"]), "name": off_page["name"]}
        currency = str((ta.get_settings() or {}).get("currency") or "")
        waiting = ta.restock_waiting_for([str(p["id"]) for p in products])
        categories = ta.catalogue_categories()
        shown_total = ta.count_shown_products()
        events = ta.catalogue_audit(DELETE_ACTIONS, days=RECENT_DAYS, limit=2000)
        newest: dict[str, dict[str, Any]] = {}
        for event in events:
            newest.setdefault(str(event.get("entity_id")), event)
        alive = ta.existing_ids("products", [e for e, ev in newest.items()
                                             if ev["action"] == PRODUCT_DELETED])
        alive |= ta.existing_ids("product_variants", [e for e, ev in newest.items()
                                                      if ev["action"] == VARIANT_DELETED])
    for product in products:
        prices = [x["price"] for x in product["variants"] if x.get("price") is not None]
        product["price_min"] = min(prices) if prices else None
        product["price_max"] = max(prices) if prices else None
        product["image_url"] = product_images.product_image_url(product)
        product["whatsapp_catalogue"] = wa_catalogue.included(product)
        product["shown_options"] = sum(1 for x in product["variants"] if x.get("is_active"))
        product["waiting"] = waiting.get(str(product["id"]), 0)
    entries: list[dict[str, Any]] = []
    groups: dict[str, dict[str, Any]] = {}
    for entity_id, event in newest.items():  # newest first
        if entity_id in alive:
            continue
        metadata = event.get("metadata") or {}
        item = {
            "audit_id": event["id"],
            "kind": "product" if event["action"] == PRODUCT_DELETED else "option",
            "name": metadata.get("name") or "Item",
            "product_name": metadata.get("product_name"),
            "options": metadata.get("options"),
            "when": event["created_at"],
        }
        batch = metadata.get("batch") if event["action"] == PRODUCT_DELETED else None
        if isinstance(batch, str) and re.fullmatch(r"[0-9a-f]{32}", batch):
            group = groups.get(batch)
            if group is None:
                group = {"kind": "batch", "batch": batch, "items": [], "options": 0,
                         "when": event["created_at"]}
                groups[batch] = group
                entries.append(group)
            group["items"].append(item)
            group["options"] += int(metadata.get("options") or 0)
        else:
            entries.append(item)
    entries = [e["items"][0] if e["kind"] == "batch" and len(e["items"]) == 1 else e
               for e in entries]
    for entry in entries:
        if entry["kind"] == "batch":
            entry["items"].sort(key=lambda i: str(i["name"]).lower())
    return {
        "products": products,
        "page": page,
        "open_product": open_product if opened is not None else "",
        "open_missing": open_missing,
        "categories": sorted(categories, key=str.lower),
        "recently_deleted": entries[:RECENT_SHOWN],
        "recently_deleted_more": max(0, len(entries) - RECENT_SHOWN),
        "shown_total": shown_total,
        "large_delete": LARGE_DELETE,
        "availability_text": AVAILABILITY_TEXT,
        "currency": currency,
    }
