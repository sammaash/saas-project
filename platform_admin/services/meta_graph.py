"""Server-to-server calls to Meta's Graph API for Embedded Signup and message templates.

Deliberately a single service module (not a ``platform_admin/meta`` package, which the
October hardening removed and the guard tests forbid). Every call is made with a
tenant's own business token taken from the credential vault, or with the app secret for
the one code exchange; nothing here ever reads another tenant's environment token.

All network I/O goes through :data:`transport`, a single callable, so tests replace it
with a scripted fake of Meta's responses. Production uses :func:`urllib_transport`.

Endpoints and fields follow Meta's official documentation as read on 2026-12-01
(Embedded Signup implementation and Tech Provider onboarding guides; Message Templates
API reference). See SAMMA_META_MISSION_20261201/EMBEDDED_SIGNUP/research_notes_*.md.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .validation import ServiceError

logger = logging.getLogger(__name__)

GRAPH_HOST = "https://graph.facebook.com"
TIMEOUT_SECONDS = 10
_ID_RE = re.compile(r"^[0-9]{1,32}$")


class MetaGraphError(ServiceError):
    """A Graph API failure. ``ambiguous`` means Meta may have acted (never retry blindly)."""

    def __init__(self, message: str, status: int = 502, *, meta_code: int | None = None,
                 meta_subcode: int | None = None, ambiguous: bool = False) -> None:
        super().__init__(message, status)
        self.meta_code = meta_code
        self.meta_subcode = meta_subcode
        self.ambiguous = ambiguous

    @property
    def code_label(self) -> str:
        if self.meta_code is None:
            return "network" if self.ambiguous else "unknown"
        return f"{self.meta_code}" + (f".{self.meta_subcode}" if self.meta_subcode else "")


@dataclass(frozen=True)
class MetaConfig:
    app_id: str
    app_secret: str
    es_config_id: str
    #: Optional second Embedded Signup configuration (WhatsApp accounts + Catalogs assets) used only
    #: by "Give catalogue access". Never part of ``complete``: Connect WhatsApp works without it.
    es_catalogue_config_id: str = ""

    @property
    def complete(self) -> bool:
        return bool(self.app_id and self.app_secret and self.es_config_id)


def _digits(value: str | None) -> str:
    """The value stripped; empty unless it is digits only (a malformed id is treated as unset)."""
    text = (value or "").strip()
    return text if text.isdigit() and text.isascii() else ""


def config(environ: Mapping[str, str] | None = None) -> MetaConfig:
    env = os.environ if environ is None else environ
    return MetaConfig(
        app_id=(env.get("META_APP_ID") or "").strip(),
        app_secret=(env.get("META_APP_SECRET") or "").strip(),
        es_config_id=(env.get("META_ES_CONFIG_ID") or "").strip(),
        es_catalogue_config_id=_digits(env.get("META_ES_CATALOGUE_CONFIG_ID")),
    )


Transport = Callable[..., dict[str, Any]]


def urllib_transport(method: str, url: str, *, token: str | None = None,
                     json_body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Perform one HTTPS call. Raises MetaGraphError with Meta's code when it has one."""
    headers = {"Accept": "application/json"}
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if json_body is not None:
        data = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310
            body = response.read()
    except urllib.error.HTTPError as error:
        try:
            payload = json.loads(error.read() or b"{}")
        except ValueError:
            payload = {}
        err = payload.get("error") if isinstance(payload, dict) else None
        err = err if isinstance(err, dict) else {}
        raise MetaGraphError(
            _safe_message(err.get("error_user_msg") or err.get("message")),
            502 if error.code >= 500 else 400,
            meta_code=err.get("code") if isinstance(err.get("code"), int) else None,
            meta_subcode=err.get("error_subcode") if isinstance(err.get("error_subcode"), int) else None,
            ambiguous=error.code >= 500,
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        # The request may have reached Meta: callers treat this as an unknown outcome.
        raise MetaGraphError("Meta could not be reached.", 504, ambiguous=True) from None
    try:
        parsed = json.loads(body or b"{}")
    except ValueError:
        raise MetaGraphError("Meta returned an unreadable response.", 502, ambiguous=True) from None
    if not isinstance(parsed, dict):
        raise MetaGraphError("Meta returned an unexpected response.", 502, ambiguous=True)
    return parsed


#: Replaced by tests with a scripted fake. Production never reassigns it.
transport: Transport = urllib_transport


def _safe_message(value: Any) -> str:
    text = str(value or "Meta rejected the request.")
    # Never echo anything token-shaped back to a user or a log.
    text = re.sub(r"EAA[A-Za-z0-9]{10,}", "[redacted]", text)
    return text[:300]


def _url(version: str, path: str, query: Mapping[str, str] | None = None) -> str:
    url = f"{GRAPH_HOST}/{version}/{path.lstrip('/')}"
    if query:
        if "?" in path:  # a path that already carries its own query (an upload session id)
            raise ServiceError("Internal error: a second query string.", 500)
        url += "?" + urllib.parse.urlencode(query)
    return url


def require_id(value: Any, label: str) -> str:
    text = str(value or "").strip()
    if not _ID_RE.match(text):
        raise ServiceError(f"{label} is not a valid Meta id.", 400)
    return text


# --------------------------------------------------------------------------- Embedded Signup
def exchange_code(version: str, cfg: MetaConfig, code: str) -> dict[str, Any]:
    """GET /oauth/access_token (Tech Provider guide). Returns {access_token, expires_in?}."""
    if not cfg.complete:
        raise ServiceError("WhatsApp signup is not configured on this server.", 503)
    code = str(code or "").strip()
    if not code or len(code) > 2048:
        raise ServiceError("Meta did not return a valid authorisation code.", 400)
    result = transport("GET", _url(version, "oauth/access_token", {
        "client_id": cfg.app_id, "client_secret": cfg.app_secret, "code": code,
    }))
    token = result.get("access_token")
    if not isinstance(token, str) or not token:
        raise MetaGraphError("Meta did not return an access token.", 502)
    return result


def waba_phone_numbers(version: str, token: str, waba_id: str) -> list[dict[str, Any]]:
    """GET /<WABA_ID>/phone_numbers: the numbers this token can see on that account."""
    result = transport("GET", _url(version, f"{require_id(waba_id, 'Account')}/phone_numbers", {
        "fields": "id,display_phone_number,verified_name,code_verification_status,quality_rating",
    }), token=token)
    data = result.get("data")
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


def request_smb_app_data(version: str, token: str, phone_number_id: str, sync_type: str) -> str:
    """POST /<PHONE_NUMBER_ID>/smb_app_data: ask Meta to start the contacts or history sync of a
    WhatsApp Business app number (coexistence). Meta allows each sync type once per onboarding.
    Returns Meta's request_id (kept for Meta support)."""
    if sync_type not in ("smb_app_state_sync", "history"):
        raise ServiceError("Unknown sync type.", 500)
    result = transport("POST", _url(version, f"{require_id(phone_number_id, 'Phone number')}/smb_app_data"),
                       token=token, json_body={"messaging_product": "whatsapp", "sync_type": sync_type})
    request_id = result.get("request_id")
    if not isinstance(request_id, str) or not request_id.strip():
        raise MetaGraphError("Meta did not confirm the sync request.", 502, ambiguous=True)
    return request_id.strip()[:200]


def subscribe_app(version: str, token: str, waba_id: str) -> None:
    """POST /<WABA_ID>/subscribed_apps: route this account's webhooks to our app."""
    result = transport("POST", _url(version, f"{require_id(waba_id, 'Account')}/subscribed_apps"),
                       token=token)
    if result.get("success") is not True:
        raise MetaGraphError("Meta did not confirm the webhook subscription.", 502)


def register_phone(version: str, token: str, phone_number_id: str, pin: str) -> None:
    """POST /<PHONE_NUMBER_ID>/register with a 6-digit two-step verification PIN."""
    if not re.fullmatch(r"[0-9]{6}", pin or ""):
        raise ServiceError("Invalid registration PIN.", 500)
    result = transport("POST", _url(version, f"{require_id(phone_number_id, 'Phone number')}/register"),
                       token=token, json_body={"messaging_product": "whatsapp", "pin": pin})
    if result.get("success") is not True:
        raise MetaGraphError("Meta did not confirm the phone number registration.", 502)


def phone_number_details(version: str, token: str, phone_number_id: str) -> dict[str, Any]:
    return transport("GET", _url(version, require_id(phone_number_id, "Phone number"), {
        "fields": "display_phone_number,verified_name,code_verification_status,quality_rating,platform_type",
    }), token=token)


def phone_number_status(version: str, token: str, phone_number_id: str) -> dict[str, Any]:
    """GET /<PHONE_NUMBER_ID> (read only): connection status plus the soft-limit fields."""
    return transport("GET", _url(version, require_id(phone_number_id, "Phone number"), {
        "fields": "display_phone_number,verified_name,status,name_status,code_verification_status,"
                  "quality_rating",
    }), token=token)


def subscribed_apps(version: str, token: str, waba_id: str) -> list[dict[str, Any]]:
    """GET /<WABA_ID>/subscribed_apps (read only): the apps this account's webhooks go to."""
    result = transport("GET", _url(version, f"{require_id(waba_id, 'Account')}/subscribed_apps"),
                       token=token)
    data = result.get("data")
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


# --------------------------------------------------------------------------- templates
TEMPLATE_FIELDS = "id,name,language,status,category,rejected_reason,quality_score"


def create_template(version: str, token: str, waba_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """POST /<WABA_ID>/message_templates -> {id, status, category}."""
    return transport("POST", _url(version, f"{require_id(waba_id, 'Account')}/message_templates"),
                     token=token, json_body=body)


def edit_template(version: str, token: str, template_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """POST /<TEMPLATE_ID> (allowed for APPROVED, REJECTED and PAUSED templates)."""
    return transport("POST", _url(version, require_id(template_id, "Template")),
                     token=token, json_body=body)


def get_template(version: str, token: str, template_id: str) -> dict[str, Any]:
    return transport("GET", _url(version, require_id(template_id, "Template"),
                                 {"fields": TEMPLATE_FIELDS}), token=token)


def find_templates(version: str, token: str, waba_id: str, name: str) -> list[dict[str, Any]]:
    """GET /<WABA_ID>/message_templates?name=: resolve an unknown submission outcome."""
    result = transport("GET", _url(version, f"{require_id(waba_id, 'Account')}/message_templates", {
        "name": name, "fields": TEMPLATE_FIELDS, "limit": "100",
    }), token=token)
    data = result.get("data")
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


# --------------------------------------------------------------------------- catalogue (T1055)
# Checked against developers.facebook.com by the owner's side on 22 Dec 2026 and confirmed as coded:
# POST /<CATALOG_ID>/items_batch (item_type PRODUCT_ITEM, requests [{method, data}], at most 5,000
# per request, Meta recommends under 3,000; UPDATE upserts; an empty "handles" array means nothing
# was ingested), GET /<CATALOG_ID>/check_batch_request_status (handle, load_ids_of_invalid_requests),
# and GET / POST /<PHONE_NUMBER_ID>/whatsapp_commerce_settings (is_cart_enabled, is_catalog_visible).
# NOT yet confirmed from Meta's docs (kept cautious, failures give the owner an honest message):
# GET /<WABA_ID>/product_catalogs and the ``catalog_management`` permission it needs. All calls use
# the tenant's own channel token.
CATALOGUE_BATCH_MAX = 5000  # Meta accepts up to 5,000 items per items_batch request.


def waba_product_catalogs(version: str, token: str, waba_id: str) -> list[dict[str, Any]]:
    """GET /<WABA_ID>/product_catalogs (read only): catalogues connected to the account."""
    result = transport("GET", _url(version, f"{require_id(waba_id, 'Account')}/product_catalogs", {
        "fields": "id,name",
    }), token=token)
    data = result.get("data")
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


def waba_owner_business_id(version: str, token: str, waba_id: str) -> str | None:
    """GET /<WABA_ID>?fields=owner_business_info (read only): the id of the business that owns the
    account, or None when Meta does not say."""
    result = transport("GET", _url(version, require_id(waba_id, "Account"), {
        "fields": "owner_business_info"}), token=token)
    info = result.get("owner_business_info")
    value = info.get("id") if isinstance(info, dict) else None
    return str(value) if value and str(value).isdigit() else None


def business_owned_catalogs(version: str, token: str, business_id: str) -> list[dict[str, Any]]:
    """GET /<BUSINESS_ID>/owned_product_catalogs (read only): the business's own catalogues."""
    result = transport("GET", _url(version, f"{require_id(business_id, 'Business')}/owned_product_catalogs", {
        "fields": "id,name"}), token=token)
    data = result.get("data")
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


def _catalog_rows(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Rows of a catalogue list with a digit-only id, one per id (Meta's ``data`` array)."""
    data = result.get("data")
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in data if isinstance(data, list) else []:
        text = str(row.get("id") or "") if isinstance(row, dict) else ""
        if _ID_RE.match(text) and text not in seen:
            seen.add(text)
            rows.append(row)
    return rows[:100]


ASSIGNED_CATALOGS_MAX_PAGES = 10


def _assigned_catalog_pages(version: str, token: str, owner: str) -> list[dict[str, Any]]:
    """Every page of /<owner>/assigned_product_catalogs, up to 100 catalogues. Each request is built
    here from Meta's ``after`` cursor; ``paging.next`` is never requested (it can carry a token)."""
    query = {"fields": "id,name", "limit": "100"}
    rows: list[Any] = []
    seen: set[str] = set()
    for _page in range(ASSIGNED_CATALOGS_MAX_PAGES):
        result = transport("GET", _url(version, f"{owner}/assigned_product_catalogs", query), token=token)
        data = result.get("data")
        rows = _catalog_rows({"data": rows + (data if isinstance(data, list) else [])})
        paging = result.get("paging")
        paging = paging if isinstance(paging, dict) else {}
        cursors = paging.get("cursors")
        after = cursors.get("after") if isinstance(cursors, dict) else None
        if len(rows) >= 100 or not paging.get("next") or not isinstance(after, str) \
                or not after or after in seen:
            break
        seen.add(after)
        query = {**query, "after": after}
    return rows


def assigned_product_catalogs(version: str, token: str) -> list[dict[str, Any]]:
    """GET /me/assigned_product_catalogs (read only, T1087): the catalogues assigned to the token's
    (system) user, for when debug_token lists no ``catalog_management`` target ids. Up to 100 rows with
    digit-only ids. If Meta refuses ``/me`` for this token, falls back to GET /me?fields=id and then
    /<user id>/assigned_product_catalogs (the user id is used only as a path and never logged).
    Any failure is a MetaGraphError."""
    try:
        return _assigned_catalog_pages(version, token, "me")
    except MetaGraphError as first:
        try:
            me = transport("GET", _url(version, "me", {"fields": "id"}), token=token)
        except MetaGraphError:
            raise first from None
        user_id = str(me.get("id") or "")
        if not _ID_RE.match(user_id):
            raise first from None
        return _assigned_catalog_pages(version, token, user_id)


def debug_token(version: str, cfg: MetaConfig, input_token: str) -> dict[str, Any]:
    """GET /debug_token?input_token=...: what Meta says about a token (T1085). Authenticated with the
    app access token ``<app_id>|<app_secret>`` built here; neither token is ever logged. Returns the
    response's ``data`` object; any failure is a MetaGraphError."""
    if not cfg.app_id or not cfg.app_secret:
        raise ServiceError("WhatsApp signup is not configured on this server.", 503)
    input_token = str(input_token or "").strip()
    if not input_token:
        raise MetaGraphError("Meta could not check the access token.", 400)
    result = transport("GET", _url(version, "debug_token", {
        "input_token": input_token, "access_token": f"{cfg.app_id}|{cfg.app_secret}",
    }))
    data = result.get("data")
    if not isinstance(data, dict):
        raise MetaGraphError("Meta did not describe the access token.", 502)
    return data


def granted_catalog_ids(debug_result: Mapping[str, Any] | None) -> list[str]:
    """The digit-only ``target_ids`` of the ``catalog_management`` entry of a debug_token result's
    ``granular_scopes`` (the catalogues the owner chose). Empty when absent or malformed."""
    scopes = debug_result.get("granular_scopes") if isinstance(debug_result, Mapping) else None
    ids: list[str] = []
    for entry in scopes if isinstance(scopes, list) else []:
        if not isinstance(entry, Mapping) or entry.get("scope") != "catalog_management":
            continue
        targets = entry.get("target_ids")
        for target in targets if isinstance(targets, list) else []:
            text = str(target).strip() if isinstance(target, (str, int)) and not isinstance(target, bool) else ""
            if _ID_RE.match(text) and text not in ids:
                ids.append(text)
    return ids


def product_catalog(version: str, token: str, catalog_id: str) -> dict[str, Any]:
    """GET /<CATALOG_ID>?fields=id,name (read only): one catalogue the token can read."""
    result = transport("GET", _url(version, require_id(catalog_id, "Catalogue"), {"fields": "id,name"}),
                       token=token)
    if not _ID_RE.match(str(result.get("id") or "")):
        raise MetaGraphError("Meta did not return the catalogue.", 502)
    return result


def commerce_settings(version: str, token: str, phone_number_id: str) -> dict[str, Any]:
    """GET /<PHONE_NUMBER_ID>/whatsapp_commerce_settings (read only): cart and catalogue visibility."""
    result = transport("GET", _url(
        version, f"{require_id(phone_number_id, 'Phone number')}/whatsapp_commerce_settings"),
        token=token)
    data = result.get("data")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    return result if isinstance(result, dict) else {}


def set_commerce_settings(version: str, token: str, phone_number_id: str, *,
                          cart_enabled: bool, catalog_visible: bool) -> None:
    """POST /<PHONE_NUMBER_ID>/whatsapp_commerce_settings with is_cart_enabled / is_catalog_visible.
    Only ever called from an explicit owner click."""
    result = transport("POST", _url(
        version, f"{require_id(phone_number_id, 'Phone number')}/whatsapp_commerce_settings", {
            "is_cart_enabled": "true" if cart_enabled else "false",
            "is_catalog_visible": "true" if catalog_visible else "false",
        }), token=token)
    if result.get("success") is False:
        raise MetaGraphError("Meta did not confirm the catalogue visibility change.", 502)


def items_batch(version: str, token: str, catalog_id: str,
                requests: list[dict[str, Any]]) -> list[str]:
    """POST /<CATALOG_ID>/items_batch (Catalog Batch API). Returns Meta's batch handles.

    Meta returns an empty ``handles`` array when nothing was ingested (checked 22 Dec 2026); that is
    returned as an empty list so the caller can tell the owner that no items were accepted."""
    if not requests or len(requests) > CATALOGUE_BATCH_MAX:
        raise ServiceError("A catalogue batch must hold between 1 and 5,000 items.", 500)
    result = transport("POST", _url(version, f"{require_id(catalog_id, 'Catalogue')}/items_batch"),
                       token=token, json_body={"item_type": "PRODUCT_ITEM", "requests": requests})
    handles = result.get("handles")
    if isinstance(handles, list) and not handles:
        return []
    if not isinstance(handles, list) or not all(isinstance(h, str) for h in handles):
        raise MetaGraphError("Meta did not accept the catalogue update.", 502, ambiguous=True)
    return handles


def check_batch_request_status(version: str, token: str, catalog_id: str,
                               handle: str) -> dict[str, Any]:
    """GET /<CATALOG_ID>/check_batch_request_status?handle=: per-item errors of one batch."""
    result = transport("GET", _url(
        version, f"{require_id(catalog_id, 'Catalogue')}/check_batch_request_status",
        {"handle": handle[:200], "load_ids_of_invalid_requests": "true"}), token=token)
    data = result.get("data")
    return data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else {}


# --------------------------------------------------------------------------- media (T1054)
BinaryTransport = Callable[..., dict[str, Any]]
#: Meta's real upload session ids look like ``upload:<base64 text>?sig=<token>``: base64 characters
#: (including ``+``, ``/`` and ``=``) plus an optional query part. Nothing else is allowed: no
#: whitespace or control characters, no ``#``, no scheme/host (``//``) and no ``..`` segments.
_UPLOAD_ID_RE = re.compile(r"^upload:[A-Za-z0-9_=:.+/%\-]{1,900}(\?[A-Za-z0-9_=:.+/%&~\-]{1,300})?$")
_UPLOAD_ID_MAX = 1000


class UploadSessionError(MetaGraphError):
    """Step 1 of the upload gave no usable session id. A failure on our side of the exchange."""


def valid_upload_id(value: Any) -> bool:
    """Pure check of an upload session id before it is used as a URL path (no network)."""
    if not isinstance(value, str) or len(value) > _UPLOAD_ID_MAX or not _UPLOAD_ID_RE.match(value):
        return False
    decoded = urllib.parse.unquote(value)
    for text in (value, decoded):
        if "//" in text or ".." in text or "#" in text or any(c.isspace() or ord(c) < 32 for c in text):
            return False
    return True


def _describe_id(value: Any) -> str:
    """A safe outline of a rejected id: its length and character classes, never its content."""
    if not isinstance(value, str):
        return f"type={type(value).__name__}"
    classes = sorted({"upper" if c.isupper() else "lower" if c.islower() else "digit" if c.isdigit()
                      else "space" if c.isspace() else "other" for c in value})
    return f"len={len(value)} classes={','.join(classes) or 'none'}"


def urllib_binary_transport(url: str, *, token: str, data: bytes, headers: Mapping[str, str]
                            ) -> dict[str, Any]:
    """POST raw bytes (the Resumable Upload API's second step). Same error mapping as the JSON one."""
    request = urllib.request.Request(url, data=data, method="POST", headers={
        "Authorization": f"OAuth {token}", "Accept": "application/json", **headers})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            body = response.read()
    except urllib.error.HTTPError as error:
        raise MetaGraphError("Meta refused the image upload.", 502 if error.code >= 500 else 400,
                             ambiguous=error.code >= 500) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise MetaGraphError("Meta could not be reached.", 504, ambiguous=True) from None
    try:
        parsed = json.loads(body or b"{}")
    except ValueError:
        raise MetaGraphError("Meta returned an unreadable response.", 502, ambiguous=True) from None
    if not isinstance(parsed, dict):
        raise MetaGraphError("Meta returned an unexpected response.", 502, ambiguous=True)
    return parsed


#: Replaced by tests with a scripted fake, like ``transport``.
binary_transport: BinaryTransport = urllib_binary_transport


def upload_header_image(version: str, token: str, app_id: str, data: bytes, mime: str,
                        filename: str = "header", *, context: str = "") -> str:
    """Resumable Upload API: create an upload session on the app, send the bytes, return the
    ``header_handle`` ("4::...") Meta wants in a template's ``example.header_handle``.

    Checked against Meta's Graph API Resumable Upload guide on 21 Dec 2026 (v27.0): POST
    /<APP_ID>/uploads?file_name&file_length&file_type -> {"id": "upload:..."}, then POST /<upload
    id> with header ``Authorization: OAuth <token>``, ``file_offset: 0`` and the raw bytes ->
    {"h": "<handle>"}. The real session id carries its own signature query
    (``upload:<base64>?sig=...``); it is posted to exactly as returned. ``context`` is a safe
    label (tenant/template ids) for the diagnostic log only.
    """
    app_id = require_id(app_id, "App")
    if mime not in ("image/jpeg", "image/png") or not data:
        raise ServiceError("The image must be a JPEG or PNG file.", 400)
    session = transport("POST", _url(version, f"{app_id}/uploads", {
        "file_length": str(len(data)), "file_type": mime,
        "file_name": re.sub(r"[^A-Za-z0-9_.-]", "_", filename)[:100] or "header"}), token=token)
    raw_id = session.get("id") if isinstance(session, dict) else None
    upload_id = raw_id if isinstance(raw_id, str) else ""
    if not valid_upload_id(upload_id):
        logger.warning("Meta upload step 1 returned no usable session id (%s; response keys=%s; id %s)",
                       context or "-", sorted(str(k) for k in session)[:20] if isinstance(session, dict)
                       else "n/a", _describe_id(raw_id))
        raise UploadSessionError("The image upload step failed inside Samma.", 502, ambiguous=False)
    result = binary_transport(_url(version, upload_id), token=token, data=data,
                              headers={"file_offset": "0", "Content-Type": mime})
    handle = str(result.get("h") or "")
    if not handle or len(handle) > 2000:
        raise MetaGraphError("Meta returned no image handle.", 502, ambiguous=False)
    return handle
