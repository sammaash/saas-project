"""Phone push notifications (T1105, step 2 of notifications): devices, choices, the message and the send.

Step 1 (``attention``) shows cards, pop-ups, a sound and a tab count while Samma is open. This module
reaches staff when Samma is closed, with standard Web Push (VAPID + RFC 8291 encryption by the
``pywebpush`` library; nothing is encrypted by hand here).

What lives here: key handling, the strict check of what a browser hands us (the endpoint is
UNTRUSTED), the member's own devices and choices, the notice text, and one ``send`` that talks to the
push service. The background loop is ``push_pump``. Nothing here runs in the WhatsApp webhook or the
reply path, and the only send inside a page request is the "Send a test notification" button.

Secrets: the VAPID private key, every endpoint and every subscription key are sensitive. They never
appear in a log line, an error message, an audit text or a page (the public key is the one exception,
by design: the browser needs it). Log lines carry only exception class names and counts.

Absent migration 0078 (or missing/invalid keys) everything here answers "not set up": no function
raises into a page, and the push loop is never started.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import attention
from .validation import ServiceError

logger = logging.getLogger("platform_admin.web_push")

# ---------------------------------------------------------------------------------------- choices
#: The four choices a member makes per device. ``attention`` covers person, plan_limit, alert_failed,
#: flag and part; ``order`` the new orders; ``hot_lead`` the hot lead card rule; ``handover`` is sent to
#: the OTHER members when a team member takes a chat over (off by default).
CHOICES = ("attention", "order", "hot_lead", "handover")
DEFAULT_CHOICES = {"attention": True, "order": True, "hot_lead": True, "handover": False}
CHOICE_LABELS = {
    "attention": "Needs attention",
    "order": "New order",
    "hot_lead": "Hot lead",
    "handover": "Handed over",
}
CHOICE_HELP = {
    "attention": "A customer asks for a person, a part is not available, a plan limit is reached or a "
                 "team alert failed.",
    "order": "A customer places an order.",
    "hot_lead": "A lead turns Hot (only when lead qualification is on).",
    "handover": "A team member takes over a chat. You are told when someone else does it, never "
                "when you do.",
}
#: Attention kind (``attention.KINDS``) -> the choice that governs it. Reasons and importance are
#: ``attention``'s; this only groups them for the member.
KIND_CHOICE = {"person": "attention", "plan_limit": "attention", "alert_failed": "attention",
               "flag": "attention", "part": "attention", "order": "order", "hot_lead": "hot_lead"}
#: Short reason in a notice. The attention label (the pop-up's heading), never an item's own text,
#: which can hold an order total or a catalogue name.
REASONS = {**attention.LABELS, "handover": "Chat taken over"}

MAX_DEVICES_PER_MEMBER = 10
MAX_AGE_MINUTES = 30            # an item older than this is recorded, not sent
FAILURES_BEFORE_DISABLE = 10
RETRY_WAITS = (30, 120, 480)    # seconds before retry 1, 2 and 3
SEND_TIMEOUT_SECONDS = 5.0
TTL_SECONDS = 3600              # the push service drops an undelivered notice after an hour
MAX_ENDPOINT = 1000
MAX_BODY = 4096

# ---------------------------------------------------------------------------------------- endpoint
#: Hosts of the known push services (exact names or a suffix). Google FCM, Mozilla, Apple, Microsoft WNS.
_EXACT_HOSTS = frozenset({"fcm.googleapis.com", "updates.push.services.mozilla.com", "web.push.apple.com"})
_HOST_SUFFIXES = (".push.services.mozilla.com", ".push.apple.com", ".notify.windows.com")
_B64URL = re.compile(r"^[A-Za-z0-9_-]+$")


def endpoint_allowed(value: Any) -> bool:
    """Is this a push endpoint we are willing to POST to? https only, the default port, no credentials,
    a host on the allow list of the known push services (so never an IP address, a private network or
    an internal name), and a bounded length. A redirect is never followed when sending."""
    if not isinstance(value, str) or not (20 <= len(value) <= MAX_ENDPOINT):
        return False
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in value):
        return False
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or parts.username or parts.password or parts.fragment:
        return False
    if port not in (None, 443) or not host or "." not in host:
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    if host.endswith(".") or ".." in host:
        return False
    return host in _EXACT_HOSTS or host.endswith(_HOST_SUFFIXES)


def _b64url_bytes(text: str) -> bytes | None:
    if not isinstance(text, str) or not _B64URL.match(text):
        return None
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        return None


def keys_valid(p256dh: Any, auth: Any) -> bool:
    """The browser's two subscription keys: P-256 public point (65 bytes, uncompressed) and the 16-byte
    authentication secret, both base64url."""
    point, secret = _b64url_bytes(p256dh) if isinstance(p256dh, str) else None, \
        _b64url_bytes(auth) if isinstance(auth, str) else None
    return bool(point) and len(point) == 65 and point[0] == 4 and bool(secret) and len(secret) == 16


def parse_subscription(payload: Any) -> tuple[str, str, str]:
    """``(endpoint, p256dh, auth)`` from the browser's ``subscription.toJSON()``; ServiceError 400
    (a message that never repeats the values) when anything is off."""
    if not isinstance(payload, Mapping):
        raise ServiceError("This device could not be set up.", 400)
    endpoint = payload.get("endpoint")
    keys = payload.get("keys") if isinstance(payload.get("keys"), Mapping) else {}
    p256dh, auth = keys.get("p256dh"), keys.get("auth")
    if not endpoint_allowed(endpoint):
        raise ServiceError("This browser's notification service is not supported.", 400)
    if not keys_valid(p256dh, auth):
        raise ServiceError("This device could not be set up.", 400)
    return str(endpoint), str(p256dh), str(auth)


def endpoint_only(payload: Any) -> str:
    """The endpoint of a request that only names a device (status, choices, off, test)."""
    endpoint = payload.get("endpoint") if isinstance(payload, Mapping) else None
    if not endpoint_allowed(endpoint):
        raise ServiceError("This device is not recognised.", 400)
    return str(endpoint)


# ---------------------------------------------------------------------------------------- keys
@dataclass(frozen=True)
class VapidState:
    ok: bool
    public_key: str = ""
    contact: str = ""
    signer: Any = None   # py_vapid.Vapid; never rendered, never logged
    problem: str = ""    # a fixed word, never a value


_OFF = VapidState(False, problem="not_set")
_vapid_cache: dict[tuple[str, str, str], VapidState] = {}
_vapid_lock = threading.Lock()


def _derive(private: str, contact: str, public: str) -> VapidState:
    try:
        from py_vapid import Vapid  # noqa: PLC0415 - optional dependency: its absence means "off"
        from cryptography.hazmat.primitives import serialization  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return VapidState(False, problem="library")
    if not (contact.startswith("mailto:") and "@" in contact[7:] or contact.startswith("https://")) \
            or len(contact) > 200 or any(ord(c) < 33 for c in contact):
        return VapidState(False, problem="contact")
    raw_public = _b64url_bytes(public)
    if raw_public is None or len(raw_public) != 65 or raw_public[0] != 4:
        return VapidState(False, problem="public_key")
    signer = None
    try:
        signer = Vapid.from_raw(private.encode("ascii"))
    except Exception:  # noqa: BLE001
        try:
            signer = Vapid.from_string(private)
        except Exception:  # noqa: BLE001
            return VapidState(False, problem="private_key")
    try:
        derived = signer.public_key.public_bytes(serialization.Encoding.X962,
                                                 serialization.PublicFormat.UncompressedPoint)
    except Exception:  # noqa: BLE001
        return VapidState(False, problem="private_key")
    if derived != raw_public:
        return VapidState(False, problem="key_pair")
    return VapidState(True, public_key=public, contact=contact, signer=signer)


def vapid_state(settings: Settings) -> VapidState:
    """Are the three VAPID variables present AND valid (the public key belongs to the private key, the
    contact is a mailto: or https: address)? Anything else is simply "off": no exception, no log of a
    value. Cached per value set."""
    private = str(getattr(settings, "vapid_private_key", None) or "").strip()
    public = str(getattr(settings, "vapid_public_key", None) or "").strip()
    contact = str(getattr(settings, "vapid_contact", None) or "").strip()
    if not (private and public and contact):
        return _OFF
    key = (hashlib.sha256(private.encode()).hexdigest(), public, contact)
    with _vapid_lock:
        hit = _vapid_cache.get(key)
        if hit is None:
            if len(_vapid_cache) > 8:
                _vapid_cache.clear()
            hit = _vapid_cache[key] = _derive(private, contact, public)
    return hit


# ---------------------------------------------------------------------------------------- state
_STATE_TTL = 30.0
_table_cache: dict[str, tuple[bool, float]] = {}


def tables_present(settings: Settings, tenant_id: str) -> bool:
    """Is migration 0078 applied (cached for a few seconds per process)? A read that fails answers
    False, so a page never breaks on it."""
    url = str(settings.app_database_url or "")
    hit = _table_cache.get(url)
    now = time.monotonic()
    if hit is not None and now - hit[1] < _STATE_TTL:
        return hit[0]
    try:
        with tenant_transaction(tenant_id, url) as cursor:
            cursor.execute("select to_regclass('public.push_devices') is not null "
                           "and to_regclass('public.push_deliveries') is not null")
            present = bool(cursor.fetchone()[0])
    except Exception as error:  # noqa: BLE001 - a hiccup: the card says "not set up", nothing breaks
        logger.warning("push: table probe failed error=%s", type(error).__name__)
        return False
    _table_cache[url] = (present, now)
    return present


def forget_table_probe() -> None:
    _table_cache.clear()


def page_state(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """What the Settings card needs: ``ready`` and, when not, the plain reason (``keys`` or ``tables``).
    ``public_key`` is the one value put in the page."""
    vapid = vapid_state(settings)
    if not vapid.ok:
        return {"ready": False, "reason": "keys", "public_key": ""}
    if not tables_present(settings, tenant_id):
        return {"ready": False, "reason": "tables", "public_key": ""}
    return {"ready": True, "reason": "", "public_key": vapid.public_key}


def normalise_choices(raw: Any) -> dict[str, bool]:
    """The four choices as booleans (unknown or missing values take the default)."""
    source = raw if isinstance(raw, Mapping) else {}
    return {name: (source[name] if isinstance(source.get(name), bool) else DEFAULT_CHOICES[name])
            for name in CHOICES}


def choice_for_kind(kind: str) -> str | None:
    return KIND_CHOICE.get(kind)


# ---------------------------------------------------------------------------------------- notices
def _clean(value: Any, limit: int) -> str:
    return attention.clean(value, limit)


def notice_text(*, business_name: str, kind: str, conversation_id: str, name: str) -> dict[str, str]:
    """What one notice says. Title: the business name. Body: the short reason and the customer's display
    name (masked number when unnamed), cleaned like the pop-up's. Never message text, a full number, an
    address, a price or an amount: the reason is the fixed label of the kind, not the item's text.
    This text is never in a push: only :func:`notice` hands it out, to a verified device."""
    reason = REASONS.get(kind, REASONS["flag"])
    shown = _clean(name, 60) or "Customer"
    return {"chat": str(conversation_id), "title": _clean(business_name, 60) or "Samma",
            "body": f"{reason} - {shown}", "tag": f"chat-{conversation_id}"}


def notice_ref(event_key: str) -> str:
    """An opaque reference to an event (a digest: it says nothing about the kind, chat or customer)."""
    return hashlib.sha256(str(event_key).encode("utf-8")).hexdigest()[:32]


def push_payload(*, tenant_id: str, device_id: str, ref: str, count: int = 0) -> dict[str, Any]:
    """Everything a push carries: opaque ids (and, for a summary, how many). No business name, customer,
    reason or chat. The service worker asks :func:`notice` for the text once the push arrived."""
    return {"v": 2, "tenant": str(tenant_id), "device": str(device_id), "ref": str(ref), "count": int(count)}


def notice(settings: Settings, *, tenant_id: str, device_id: str, auth: str, ref: str, count: Any = 0,
           member_id: str | None, browser_id: str | None, session_user_id: str | None = None) -> dict[str, str] | None:
    """The text of a notice, for the service worker of the device it was sent to; None = show nothing.

    Two proofs are needed. The subscription's ``auth`` secret, which only that browser holds; and the
    signed push cookie the server set when notifications were turned on (``member_id``, ``browser_id``),
    which must match the device. The cookie outlives the sign-in (a sign-in lasts an hour, a notice must
    also arrive after that), but signing out or signing in as someone else ends it in the same response.
    A session of ANOTHER member always gets nothing. The device must be enabled, its member and business
    active, and the item still open and wanted."""
    if not member_id or not browser_id:
        return None
    try:
        device = str(uuid.UUID(str(device_id)))
    except ValueError:
        return None
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select d.user_id, d.auth, d.choices, t.name, d.browser_id from public.push_devices d "
            "join public.tenant_users tu on tu.tenant_id = d.tenant_id and tu.user_id = d.user_id "
            "and tu.status = 'active' join public.tenants t on t.id = d.tenant_id and t.status = 'active' "
            "where d.tenant_id = app.current_tenant_id() and d.id = %s and not d.disabled", (device,))
        row = cursor.fetchone()
        if row is None or not auth or not hmac.compare_digest(str(auth).encode(), str(row[1]).encode()):
            return None
        user_id, choices, business = str(row[0]), normalise_choices(row[2]), _clean(row[3], 60) or "Samma"
        if str(member_id) != user_id or row[4] is None or str(row[4]) != str(browser_id):
            return None                                                # signed out here, or someone else's browser
        if session_user_id and str(session_user_id) != user_id:
            return None
        if ref == "test":
            return {"chat": "", "title": business, "body": "Test notification - this device is set up",
                    "tag": "samma-test"}
        if ref == "summary":
            number = max(2, min(int(count), 999)) if str(count).isdigit() else 2
            return {"chat": "", "title": business, "body": f"{number} chats need attention",
                    "tag": "chats-summary"}
        entries = attention.push_candidates(cursor, lead_on=_lead_on(settings, tenant_id, cursor)) \
            + recent_takeovers(cursor)
        for entry in entries:
            if hmac.compare_digest(notice_ref(entry["key"]), str(ref)) if str(ref).isascii() else False:
                if entry["kind"] == "handover":
                    wanted = choices["handover"] and entry["actor"] != user_id
                else:
                    wanted = choices.get(choice_for_kind(entry["kind"]) or "", False)
                return notice_text(business_name=business, kind=entry["kind"], name=entry["name"],
                                   conversation_id=entry["conversation_id"]) if wanted else None
    return None


# ---------------------------------------------------------------------------------------- sending
#: ``sender(subscription_info, payload_json, signer, contact) -> http status`` (0 = no answer).
Sender = Callable[[dict[str, Any], str, Any, str], int]

OK, GONE, TEMPORARY, FAILED = "ok", "gone", "temporary", "failed"


def classify(status: int) -> str:
    """What a push service's answer means for the device."""
    if 200 <= status < 300:
        return OK
    if status in (404, 410):
        return GONE
    if status in (0, 408, 413, 429) or status >= 500:
        return TEMPORARY
    return FAILED  # 400, 401, 403 (key rejected), a redirect, anything else: not retried


def default_sender(subscription: dict[str, Any], data: str, signer: Any, contact: str) -> int:
    """Encrypt (aes128gcm, by pywebpush) and POST to the push service. Short timeout, redirects never
    followed. Returns the HTTP status, or 0 when there was no answer. Nothing sensitive is logged."""
    import requests  # noqa: PLC0415
    from pywebpush import WebPushException, webpush  # noqa: PLC0415

    class _NoRedirect(requests.Session):
        def request(self, method, url, **kwargs):  # noqa: ANN001
            kwargs["allow_redirects"] = False
            return super().request(method, url, **kwargs)

    session = _NoRedirect()
    session.max_redirects = 0
    try:
        response = webpush(subscription_info=subscription, data=data, vapid_private_key=signer,
                           vapid_claims={"sub": contact}, ttl=TTL_SECONDS,
                           headers={"Urgency": "high"},  # else a sleeping phone may get it late or not at all
                           timeout=SEND_TIMEOUT_SECONDS, requests_session=session)
        return int(getattr(response, "status_code", 201))
    except WebPushException as error:
        response = getattr(error, "response", None)
        return int(getattr(response, "status_code", 0) or 0)
    except Exception as error:  # noqa: BLE001 - timeout, DNS, TLS ...: temporary
        logger.warning("push: send failed error=%s", type(error).__name__)
        return 0
    finally:
        session.close()


def send_payload(settings: Settings, device: Mapping[str, Any], payload: Mapping[str, Any],
                 sender: Sender | None = None) -> str:
    """Send one notice to one device (never inside a database transaction). Returns ``ok``, ``gone``,
    ``temporary`` or ``failed``. The endpoint is checked again here, whatever the table holds."""
    vapid = vapid_state(settings)
    if not vapid.ok or not endpoint_allowed(device.get("endpoint")) \
            or not keys_valid(device.get("p256dh"), device.get("auth")):
        return FAILED
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
    if len(body) > MAX_BODY:
        return FAILED
    subscription = {"endpoint": device["endpoint"],
                    "keys": {"p256dh": device["p256dh"], "auth": device["auth"]}}
    try:
        status = int((sender or default_sender)(subscription, body, vapid.signer, vapid.contact))
    except Exception as error:  # noqa: BLE001 - never let one device stop the rest
        logger.warning("push: sender raised error=%s", type(error).__name__)
        return TEMPORARY
    return classify(status)


# ---------------------------------------------------------------------------------------- devices
def _lead_on(settings: Settings, tenant_id: str, cursor: Any) -> bool:
    from saas import lead_qualification  # noqa: PLC0415

    try:
        return lead_qualification.ui_state(tenant_id, settings.app_database_url, cursor) == "on"
    except Exception:  # noqa: BLE001 - optional source: no hot lead rule then
        return False


def _items_in(choice_names: set[str], items: list[dict[str, Any]]) -> list[str]:
    return [i["key"] for i in items if KIND_CHOICE.get(i["kind"]) in choice_names]


def _mark_seen(cursor: Any, device_id: str, keys: list[str]) -> None:
    """Record ``keys`` as already seen for the device, so nothing that is open now is ever sent."""
    keys = list(dict.fromkeys(k[:200] for k in keys if k))[:500]
    if not keys:
        return
    cursor.execute(
        "insert into public.push_deliveries (tenant_id, device_id, event_key, status) "
        "select app.current_tenant_id(), %s, k, 'seen' from unnest(%s::text[]) as k "
        "on conflict (tenant_id, device_id, event_key) do nothing", (device_id, keys))


def recent_takeovers(cursor: Any, *, minutes: int = MAX_AGE_MINUTES) -> list[dict[str, Any]]:
    """Chats a team member took over in the last ``minutes``: ``key`` (the takeover event), the actor,
    the chat and the customer's display name. An event with no known actor is not returned."""
    cursor.execute(
        "select e.id, e.actor_user_id, e.conversation_id, cu.name, cu.wa_id, e.created_at "
        "from public.conversation_control_events e join public.conversations c "
        "on c.id = e.conversation_id and c.tenant_id = e.tenant_id join public.customers cu "
        "on cu.id = c.customer_id and cu.tenant_id = c.tenant_id "
        "where e.tenant_id = app.current_tenant_id() and e.event_type = 'human_takeover' "
        "and e.actor_user_id is not null and e.created_at > now() - make_interval(mins => %s) "
        "and not starts_with(cu.wa_id, 'simulator-') order by e.created_at desc, e.id limit 50",
        (int(minutes),))
    out = []
    for event_id, actor, chat, name, wa_id, at in cursor.fetchall():
        from . import chat_view  # noqa: PLC0415

        out.append({"key": f"handover:{event_id}", "kind": "handover", "actor": str(actor),
                    "conversation_id": str(chat), "at": at,
                    "name": _clean(chat_view.display_name(name, wa_id), 60) or "Customer"})
    return out


def _baseline(settings: Settings, tenant_id: str, cursor: Any, device_id: str, groups: set[str]) -> None:
    """Mark everything open in these choice groups as seen (first turn-on, or a choice switched on)."""
    keys: list[str] = []
    wanted = groups - {"handover"}
    if wanted:
        keys += _items_in(wanted, attention.push_candidates(
            cursor, lead_on=_lead_on(settings, tenant_id, cursor)))
    if "handover" in groups:
        keys += [e["key"] for e in recent_takeovers(cursor)]
    _mark_seen(cursor, device_id, keys)


def _device_dict(row: Any) -> dict[str, Any]:
    return {"id": str(row[0]), "choices": normalise_choices(row[1]), "disabled": bool(row[2])}


def unavailable(error: Exception) -> ServiceError | None:
    if getattr(error, "sqlstate", None) in ("42P01", "42883", "42703"):
        return ServiceError("Phone notifications are not set up on the server yet.", 503)
    return None


def _need_ready(settings: Settings, tenant_id: str) -> None:
    state = page_state(settings, tenant_id)
    if not state["ready"]:
        raise ServiceError("Phone notifications are not set up on the server yet.", 503)


def subscribe(settings: Settings, *, tenant_id: str, user_id: str, subscription: Any,
              replaces: Any = None, browser_id: str | None = None) -> dict[str, Any]:
    """Turn notifications on for this member on this device (the browser asked permission first).

    Stores the subscription (tenant, user and endpoint are unique), switches off every other member's
    row for the same browser (in any business), keeps at most ``MAX_DEVICES_PER_MEMBER`` (the oldest are
    replaced) and marks everything open now as seen. ``replaces`` is the old endpoint when the browser
    renewed its subscription: the row moves, keeping its choices. ``browser_id`` is the id in this browser's
    server-set cookie: without a matching cookie the device never gets a notice's text."""
    _need_ready(settings, tenant_id)
    endpoint, p256dh, auth = parse_subscription(subscription)
    old = str(replaces) if isinstance(replaces, str) and endpoint_allowed(replaces) and replaces != endpoint \
        else None
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            if old:
                cursor.execute(
                    "update public.push_devices set endpoint = %s, p256dh = %s, auth = %s, "
                    "disabled = false, disabled_reason = null, failure_count = 0, updated_at = now() "
                    "where tenant_id = app.current_tenant_id() and user_id = %s and endpoint = %s "
                    "and not exists (select 1 from public.push_devices x where x.tenant_id = "
                    "app.current_tenant_id() and x.user_id = %s and x.endpoint = %s)",
                    (endpoint, p256dh, auth, user_id, old, user_id, endpoint))
            cursor.execute(
                "insert into public.push_devices (tenant_id, user_id, endpoint, p256dh, auth, browser_id) "
                "values (app.current_tenant_id(), %s, %s, %s, %s, %s) "
                "on conflict (tenant_id, user_id, endpoint) do update set p256dh = excluded.p256dh, "
                "auth = excluded.auth, browser_id = excluded.browser_id, disabled = false, "
                "disabled_reason = null, failure_count = 0, updated_at = now() "
                "returning id, choices, disabled", (user_id, endpoint, p256dh, auth, browser_id))
            device = _device_dict(cursor.fetchone())
            # Another member signed in on this same browser earlier (in this or any other business):
            # their rows for this endpoint are switched off by the narrow definer function, so the push
            # service is never sent another of their notices for this browser.
            cursor.execute("select app.push_release_endpoint(%s, %s, %s)", (user_id, endpoint, auth))
            # At most N devices per member: the oldest are replaced.
            cursor.execute(
                "delete from public.push_devices where tenant_id = app.current_tenant_id() and id in "
                "(select id from public.push_devices where tenant_id = app.current_tenant_id() "
                "and user_id = %s and id <> %s order by created_at desc, id desc offset %s)",
                (user_id, device["id"], MAX_DEVICES_PER_MEMBER - 1))
            _baseline(settings, tenant_id, cursor, device["id"], {c for c in CHOICES if device["choices"][c]})
            return device
    except ServiceError:
        raise
    except Exception as error:  # noqa: BLE001
        not_set_up = unavailable(error)
        if not_set_up:
            raise not_set_up from error
        raise


def release_other_members(settings: Settings, *, tenant_id: str, user_id: str, subscription: Any) -> int:
    """Another member signed in on this browser: switch off every other member's rows for its
    subscription, in any business. It never turns anything on for the signed-in member. The browser
    sends the whole subscription because its auth secret is what proves it is that browser."""
    endpoint, _p256dh, auth = parse_subscription(subscription)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute("select app.push_release_endpoint(%s, %s, %s)", (user_id, endpoint, auth))
        return int(cursor.fetchone()[0])


def status(settings: Settings, *, tenant_id: str, user_id: str, endpoint: str) -> dict[str, Any]:
    """Is this device on for this member, and with which choices."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select id, choices, disabled from public.push_devices where tenant_id = "
            "app.current_tenant_id() and user_id = %s and endpoint = %s", (user_id, endpoint))
        row = cursor.fetchone()
    if row is None or row[2]:
        return {"on": False, "choices": dict(DEFAULT_CHOICES), "device": ""}
    device = _device_dict(row)
    return {"on": True, "choices": device["choices"], "device": device["id"]}


def set_choices(settings: Settings, *, tenant_id: str, user_id: str, endpoint: str,
                choices: Any) -> dict[str, bool]:
    """Change this member's choices for THIS device. A choice switched on marks what is open in its
    group as seen (no flood of old items)."""
    if not isinstance(choices, Mapping):
        raise ServiceError("Those choices could not be saved.", 400)
    unknown = [k for k in choices if k not in CHOICES]
    if unknown or any(not isinstance(v, bool) for v in choices.values()):
        raise ServiceError("Those choices could not be saved.", 400)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select id, choices, disabled from public.push_devices where tenant_id = "
            "app.current_tenant_id() and user_id = %s and endpoint = %s and not disabled for update",
            (user_id, endpoint))
        row = cursor.fetchone()
        if row is None:
            raise ServiceError("Turn on notifications on this device first.", 404)
        device = _device_dict(row)
        merged = {**device["choices"], **{k: bool(v) for k, v in choices.items()}}
        newly = {c for c in CHOICES if merged[c] and not device["choices"][c]}
        cursor.execute("update public.push_devices set choices = %s::jsonb, updated_at = now() "
                       "where tenant_id = app.current_tenant_id() and id = %s",
                       (json.dumps(merged), device["id"]))
        if newly:
            _baseline(settings, tenant_id, cursor, device["id"], newly)
    return merged


def remove(settings: Settings, *, tenant_id: str, user_id: str, endpoint: str) -> bool:
    """Turn off on this device: the member's own row for this endpoint is deleted. True when one was."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute("delete from public.push_devices where tenant_id = app.current_tenant_id() "
                       "and user_id = %s and endpoint = %s", (user_id, endpoint))
        return cursor.rowcount > 0


def forget_everywhere(settings: Settings, *, user_id: str, endpoint: str) -> int:
    """Sign-out on a device: remove this member's rows for this endpoint in every business they
    belong to. Never raises (the sign-out must go on)."""
    from saas import tenant_membership  # noqa: PLC0415

    removed = 0
    try:
        for membership in tenant_membership.list_my_active_tenants(user_id, url=settings.app_database_url):
            tenant_id = membership["tenant_id"]
            if not tables_present(settings, tenant_id):
                continue
            if remove(settings, tenant_id=tenant_id, user_id=user_id, endpoint=endpoint):
                removed += 1
    except Exception as error:  # noqa: BLE001
        logger.warning("push: sign-out cleanup failed error=%s", type(error).__name__)
    return removed


def _in_my_businesses(settings: Settings, user_id: str, statement: str, params: tuple) -> int:
    """Run one statement on this member's own rows in every business they belong to. Never raises."""
    from saas import tenant_membership  # noqa: PLC0415

    changed = 0
    try:
        for membership in tenant_membership.list_my_active_tenants(user_id, url=settings.app_database_url):
            if not tables_present(settings, membership["tenant_id"]):
                break                                                  # migration 0078 absent: nothing to do
            with tenant_transaction(membership["tenant_id"], settings.app_database_url) as cursor:
                cursor.execute(statement, params)
                changed += max(cursor.rowcount, 0)
    except Exception as error:  # noqa: BLE001
        logger.warning("push: device clean-up failed error=%s", type(error).__name__)
    return changed


def forget_browser(settings: Settings, *, user_id: str, browser_id: str) -> int:
    """Signed out (or someone else signed in) on this browser: the server removes the member's devices of
    that browser in every business, without any help from the browser. Never raises: the sign-out goes on,
    and the cookie that ends with it already stops every notice's text."""
    return _in_my_businesses(settings, user_id, "delete from public.push_devices where tenant_id = "
                             "app.current_tenant_id() and user_id = %s and browser_id = %s", (user_id, browser_id))


def bind_browser(settings: Settings, *, user_id: str, endpoint: str, browser_id: str) -> int:
    """This member's rows for this browser's endpoint, in every business, follow its (new) cookie."""
    return _in_my_businesses(settings, user_id, "update public.push_devices set browser_id = %s, updated_at = now() "
                             "where tenant_id = app.current_tenant_id() and user_id = %s and endpoint = %s "
                             "and browser_id is distinct from %s", (browser_id, user_id, endpoint, browser_id))


_TEST_GAP = 10.0
_test_last: dict[str, float] = {}


def send_test(settings: Settings, *, tenant_id: str, user_id: str, endpoint: str,
              sender: Sender | None = None) -> str:
    """The "Send a test notification" button: the one send that runs inside a page request (a single
    short call, after the database transaction has closed). Returns ``ok`` or raises ServiceError."""
    _need_ready(settings, tenant_id)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select d.id, d.endpoint, d.p256dh, d.auth from public.push_devices d "
            "join public.tenant_users tu on tu.tenant_id = d.tenant_id and tu.user_id = d.user_id "
            "and tu.status = 'active' where d.tenant_id = app.current_tenant_id() and d.user_id = %s "
            "and d.endpoint = %s and not d.disabled", (user_id, endpoint))
        row = cursor.fetchone()
    if row is None:
        raise ServiceError("Turn on notifications on this device first.", 404)
    device = {"id": str(row[0]), "endpoint": row[1], "p256dh": row[2], "auth": row[3]}
    gate = f"{tenant_id}:{device['id']}"
    now = time.monotonic()
    if now - _test_last.get(gate, -1e9) < _TEST_GAP:
        raise ServiceError("Please wait a few seconds before sending another test.", 429)
    if len(_test_last) > 2000:
        _test_last.clear()
    _test_last[gate] = now
    outcome = send_payload(settings, device, push_payload(
        tenant_id=tenant_id, device_id=device["id"], ref="test"), sender)
    if outcome == GONE:
        remove(settings, tenant_id=tenant_id, user_id=user_id, endpoint=endpoint)
        raise ServiceError("This device is no longer reachable. Turn notifications on again.", 410)
    if outcome != OK:
        raise ServiceError("The test notification could not be sent. Please try again.", 502)
    return OK
