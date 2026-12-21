"""When the AI's answer may carry a product photo.

Rule (T1054): only when the tenant turned ``configuration.menu.product_photos`` on, the answer
is the model's own plain reply (not a handover, quotation or blocked text), the grounding guard
did not object, and the reply is about exactly ONE product that

* was returned by the catalogue tool in THIS turn (never a product from older context), and
* has a sendable https image.

"About" means the product's full name appears in the reply. A reply naming two or more
products, or none, gets no photo. Never raises.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from . import menu as menu_service
from . import product_images

MAX_CAPTION = 1024


def _norm(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _mentions(reply_norm: str, name: Any) -> bool:
    n = _norm(name)
    return bool(n) and re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", reply_norm) is not None


def photo_for_reply(
    document: Mapping[str, Any] | None,
    reply_text: str,
    tool_results: Sequence[Mapping[str, Any]] | None,
    *,
    output_blocked: Any = None,
    grounding: Mapping[str, Any] | None = None,
) -> str | None:
    """The https image link to attach to ``reply_text``, or ``None``."""
    try:
        if not menu_service.photos_enabled(dict(document) if document else None):
            return None
        if output_blocked or not str(reply_text or "").strip() or len(reply_text) > MAX_CAPTION:
            return None
        if isinstance(grounding, Mapping) and grounding.get("passed") is False:
            return None
        reply_norm = _norm(reply_text)
        mentioned: list[Mapping[str, Any]] = []
        for result in tool_results or ():
            if not isinstance(result, Mapping) or result.get("tool") != "get_catalogue" \
                    or result.get("ok") is not True:
                continue
            data = result.get("data")
            products = data.get("products") if isinstance(data, Mapping) else None
            for product in products if isinstance(products, list) else []:
                if not isinstance(product, Mapping) or product.get("is_active") is False:
                    continue
                if _mentions(reply_norm, product.get("name")) and not any(
                        str(m.get("id")) == str(product.get("id")) for m in mentioned):
                    mentioned.append(product)
        if len(mentioned) != 1:
            return None
        return product_images.product_image_url(dict(mentioned[0]))
    except Exception:  # noqa: BLE001 - a photo is a nicety; the text reply always goes out
        return None
