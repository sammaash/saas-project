"""WhatsApp Embedded Signup (v5) for a tenant OWNER, server side.

Flow and security properties: SAMMA_META_MISSION_20261201/EMBEDDED_SIGNUP/DESIGN.md.

* The tenant always comes from the authenticated session (the route's ``owner_required``),
  never from the browser or from Meta's session-info payload.
* ``state`` is 32 random bytes, single-use, bound to tenant + user, 30-minute expiry; only
  its SHA-256 is stored.
* The ids the browser posts are verified against Meta with the NEW business token before
  anything is recorded, so a tampered post cannot attach another business's number.
* The channel is created by ``app.signup_record_channel`` (tenant from context; refuses a
  number or account of another tenant) and the token stored encrypted by
  ``app.signup_store_credential``. Tokens never reach HTML, logs or audit rows.
* Every step after the code exchange is recorded as a stage and is safe to repeat, so an
  interrupted signup resumes from where it stopped without re-using the one-time code.
* T1084: ``purpose="catalogue_access"`` sessions (Give catalogue access) have their OWN completion path
  (``_complete_catalogue``). They are bound at start to the tenant's existing channel
  (``app.signup_attach_channel``, migration 0077); the browser's ids and Meta's event type are not used,
  and the new token is verified against Meta before it is stored as the channel's ``catalogue_token``.
  Nothing about the channel, the business_token, webhooks or registration is touched.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from saas import plans, whatsapp_numbers
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import coexistence, credential_vault, meta_graph
from . import coexistence as coexistence_service
from .validation import ServiceError

logger = logging.getLogger("platform_admin")

SESSION_MINUTES = 30
ES_VERSION = "v5"
FINISH_EVENTS = ("FINISH", "FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING")
CLOSED = ("ready", "cancelled", "expired")
RESUMABLE = ("channel_recorded", "webhook_subscribed", "registered", "action_required", "error")

STATUS_LABELS = {
    "not_connected": "Not connected",
    "started": "Authorisation started",
    "authorised": "Authorisation completed",
    "token_exchanged": "Authorisation completed",
    "channel_recorded": "Account selected",
    "webhook_subscribed": "Webhook connected, registration pending",
    "registered": "Phone number registered",
    "ready": "Connected and ready",
    "action_required": "Action required",
    "cancelled": "Cancelled",
    "error": "Connection error",
    "expired": "Expired",
}

_COLUMNS = ("id", "status", "meta_event", "business_id", "waba_id", "phone_number_id",
            "display_phone_number", "channel_id", "coexistence", "current_step",
            "last_error_code", "last_error_message", "expires_at", "completed_at",
            "created_at", "updated_at", "started_by")
_SELECT = "select " + ", ".join(_COLUMNS) + " from public.whatsapp_signup_sessions"


def _row(values: Any) -> dict[str, Any] | None:
    return dict(zip(_COLUMNS, values, strict=True)) if values else None


def _hash(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


def availability(settings: Settings) -> tuple[bool, str]:
    """(enabled, reason). The page explains a missing piece instead of failing later."""
    cfg = meta_graph.config()
    if not cfg.complete:
        return False, "WhatsApp signup is not configured on this server yet (Meta app settings missing)."
    if not credential_vault.is_configured():
        return False, "WhatsApp signup is not configured on this server yet (credential key missing)."
    return True, ""


def _schema_missing(error: Exception) -> bool:
    return getattr(error, "sqlstate", None) in ("42P01", "42883", "42703")


# --------------------------------------------------------------------------- reads
def _recorded_purpose(cursor: Any, session_id: Any) -> str | None:
    """What a sign-up session was started for, from its ``whatsapp_signup.started`` audit entry (the
    sessions table has no purpose, and both kinds end up with a channel). None: no such entry."""
    cursor.execute(
        "select metadata ->> 'purpose' from public.audit_log where tenant_id = app.current_tenant_id() "
        "and action = 'whatsapp_signup.started' and entity_type = 'whatsapp_signup_session' "
        "and entity_id = %s order by id limit 1", (str(session_id),))
    row = cursor.fetchone()
    if row is None:
        return None
    return PURPOSE_CATALOGUE_ACCESS if row[0] == PURPOSE_CATALOGUE_ACCESS else PURPOSE_CONNECT


def overview(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """Latest connect attempt + the tenant's channels, for the Connect WhatsApp page.

    ``latest`` is never a "Give catalogue access" sign-up. Its ``purpose`` comes from the audit entry
    written when it started: "connect", or None when there is no such entry (then it is not used to
    offer the owner anything)."""
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(_SELECT + " s where tenant_id = app.current_tenant_id() and not exists ("
                           "select 1 from public.audit_log a where a.tenant_id = app.current_tenant_id() "
                           "and a.action = 'whatsapp_signup.started' "
                           "and a.entity_type = 'whatsapp_signup_session' and a.entity_id = s.id::text "
                           "and a.metadata ->> 'purpose' = %s) order by created_at desc limit 1",
                           (PURPOSE_CATALOGUE_ACCESS,))
            latest = _row(cursor.fetchone())
            if latest:
                latest["purpose"] = _recorded_purpose(cursor, latest["id"])
            cursor.execute(
                "select id, phone_number_id, waba_id, display_phone_number, status, created_via, created_at "
                "from public.tenant_channels where tenant_id = app.current_tenant_id() "
                "order by created_at"
            )
            channels = [dict(zip(("id", "phone_number_id", "waba_id", "display_phone_number",
                                  "status", "created_via", "created_at"), r, strict=True))
                        for r in cursor.fetchall()]
    except Exception as error:  # noqa: BLE001
        if _schema_missing(error):
            return {"schema": False, "latest": None, "channels": []}
        raise
    if latest and latest["status"] not in CLOSED + RESUMABLE and latest["expires_at"] <= _now():
        latest["status"] = "expired"
    return {"schema": True, "latest": latest, "channels": channels}


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- start
MODE_NEW_NUMBER = "new_number"
MODE_BUSINESS_APP = "business_app"
#: Meta's feature name for the WhatsApp Business app flow. Embedded Signup v5 turns it ON by default
#: (``featureType`` is a v4-only setting), so every launch except "Business app, coexistence on" must
#: send ``features: [{name, enabled: false}]`` in the extras.
BUSINESS_APP_FEATURE = "whatsapp_business_app_onboarding"
_EVENT_MODE = {"FINISH": MODE_NEW_NUMBER, "FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING": MODE_BUSINESS_APP}


PURPOSE_CONNECT = "connect"
PURPOSE_CATALOGUE_ACCESS = "catalogue_access"
PURPOSES = (PURPOSE_CONNECT, PURPOSE_CATALOGUE_ACCESS)


def _catalogue_access_channel(cursor: Any, coexistence_on: bool,
                              channel_id: str | None = None) -> bool | None:
    found = _catalogue_channel(cursor, coexistence_on, channel_id)
    return None if found is None else found[1]


def _catalogue_channel(cursor: Any, coexistence_on: bool,
                       channel_id: str | None = None) -> tuple[str, bool] | None:
    """For "Give catalogue access": None when the tenant has no active WhatsApp channel (or the given
    ``channel_id`` is not one of its active channels), else whether that channel is a business app
    (coexistence) number. Without ``channel_id`` the default channel is used. Tenant-scoped by RLS and
    filter."""
    cursor.execute(
        "select c.id from public.tenant_channels c where c.tenant_id = app.current_tenant_id() "
        "and c.channel_type = 'whatsapp' and c.status = 'active' "
        "and (%s::uuid is null or c.id = %s::uuid) "
        "order by c.is_default desc, c.created_at limit 1", (channel_id, channel_id))
    row = cursor.fetchone()
    if row is None:
        return None
    if not coexistence_on:
        return str(row[0]), False
    cursor.execute(
        "select exists (select 1 from public.whatsapp_signup_sessions s "
        "where s.channel_id = %s and s.tenant_id = app.current_tenant_id() and s.coexistence)",
        (row[0],))
    return str(row[0]), bool(cursor.fetchone()[0])


def start(settings: Settings, tenant_id: str, user_id: str, mode: str | None = None,
          *, purpose: str = PURPOSE_CONNECT, channel_id: str | None = None) -> dict[str, Any]:
    """Start a signup. ``mode`` is the owner's connect choice; it only matters (and is only
    recorded) while WHATSAPP_COEXISTENCE_ENABLED is on. With the flag off the statement, the
    session and the response are exactly what they were before coexistence existed.

    ``purpose="catalogue_access"`` is the separate catalogue sign-up: it uses the catalogue
    configuration (``META_ES_CATALOGUE_CONFIG_ID``), needs an active WhatsApp channel, ignores
    ``mode`` and derives it from that channel (``channel_id``: the one the page was showing, which must
    be an active channel of the tenant; default channel when omitted) so the launch is a normal reconnect of the same number."""
    if purpose not in PURPOSES:
        raise ServiceError("Unknown signup purpose.", 400)
    enabled, reason = availability(settings)
    if not enabled:
        raise ServiceError(reason, 503)
    cfg = meta_graph.config()
    catalogue_access = purpose == PURPOSE_CATALOGUE_ACCESS
    if catalogue_access and not cfg.es_catalogue_config_id:
        raise ServiceError("Catalogue access is not set up on this server yet. "
                           "Ask your platform administrator.", 503)
    coexistence_on = coexistence.enabled()
    target_channel: str | None = None
    if catalogue_access:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            found = _catalogue_channel(cursor, coexistence_on, channel_id)
        if found is None:
            raise ServiceError("Connect a WhatsApp number first, then give catalogue access.", 400)
        target_channel, business_app = found
        mode = MODE_BUSINESS_APP if (coexistence_on and business_app) else MODE_NEW_NUMBER
    elif coexistence_on:
        mode = mode or MODE_NEW_NUMBER
        if mode not in (MODE_NEW_NUMBER, MODE_BUSINESS_APP):
            raise ServiceError("Choose how your WhatsApp number is set up.", 400)
    state = secrets.token_urlsafe(32)
    try:
        session_id = _insert_session(settings, tenant_id, user_id, state, coexistence_on, mode,
                                     purpose, target_channel)
    except Exception as error:  # noqa: BLE001
        if catalogue_access and getattr(error, "sqlstate", None) in ("42883", "42501", "55000"):
            # 0077 absent (no app.signup_attach_channel) or the channel is no longer usable.
            raise ServiceError("Catalogue access is not set up on this server yet. "
                               "Ask your platform administrator.", 503) from None
        raise
    started = {
        "session_id": session_id,
        "state": state,
        "app_id": cfg.app_id,
        "config_id": cfg.es_catalogue_config_id if catalogue_access else cfg.es_config_id,
        "graph_version": settings.whatsapp_graph_api_version,
        "es_version": ES_VERSION,
    }
    # v5: coexistence is on unless the launch opts out. Only the Business-app choice with the flag on
    # may leave it enabled; flag off or "New number" always carries the opt-out.
    if not (coexistence_on and mode == MODE_BUSINESS_APP):
        started["features"] = [{"name": BUSINESS_APP_FEATURE, "enabled": False}]
    return started


def _insert_session(settings: Settings, tenant_id: str, user_id: str, state: str,
                    coexistence_on: bool, mode: str | None, purpose: str,
                    target_channel: str | None) -> str:
    catalogue_access = purpose == PURPOSE_CATALOGUE_ACCESS
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        if coexistence_on:
            cursor.execute(
                "insert into public.whatsapp_signup_sessions (tenant_id, started_by, state_hash, "
                "expires_at, requested_mode) values (app.current_tenant_id(), %s, %s, "
                "now() + make_interval(mins => %s), %s) returning id",
                (user_id, _hash(state), SESSION_MINUTES, mode),
            )
        else:
            cursor.execute(
                "insert into public.whatsapp_signup_sessions (tenant_id, started_by, state_hash, expires_at) "
                "values (app.current_tenant_id(), %s, %s, now() + make_interval(mins => %s)) returning id",
                (user_id, _hash(state), SESSION_MINUTES),
            )
        session_id = str(cursor.fetchone()[0])
        if catalogue_access and target_channel:
            # The session is bound to the tenant's existing channel now; this is also what marks it as
            # a catalogue session when the browser reports back (a connect session only gets a channel
            # AFTER its code was claimed).
            cursor.execute("select app.signup_attach_channel(%s, %s)", (session_id, target_channel))
        _audit(cursor, user_id, "whatsapp_signup.started", session_id,
               {"purpose": purpose} if catalogue_access else {})
    return session_id


def _audit(cursor: Any, user_id: str | None, action: str, session_id: str,
           metadata: dict[str, Any]) -> None:
    # actor_type 'system' is what the 0024 app_backend audit policy admits; the human
    # actor is still attributed through actor_user_id.
    cursor.execute(
        "insert into public.audit_log (tenant_id, actor_user_id, actor_type, action, entity_type, "
        "entity_id, metadata) values (app.current_tenant_id(), %s, 'system', %s, "
        "'whatsapp_signup_session', %s, %s::jsonb)",
        (user_id, action, session_id, _json(metadata)),
    )


def _json(value: dict[str, Any]) -> str:
    import json  # noqa: PLC0415

    return json.dumps(value, default=str)


# --------------------------------------------------------------------------- complete
def _claim(settings: Settings, tenant_id: str, user_id: str, state: str,
           event: str, data: dict[str, Any]) -> dict[str, Any]:
    """Single-use claim of a started session for this tenant and user."""
    if not state or len(state) > 200:
        raise ServiceError("This signup link is not valid. Start again.", 400)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(_SELECT + " where state_hash = %s and tenant_id = app.current_tenant_id() "
                       "for update", (_hash(state),))
        session = _row(cursor.fetchone())
        if session is None or str(session["started_by"]) != str(user_id):
            raise ServiceError("This signup link is not valid. Start again.", 400)
        if session["status"] != "started":
            raise ServiceError("This signup was already completed or closed. Start again.", 409)
        # A session that was bound to a channel at start is a catalogue sign-up (see start()).
        catalogue = session["channel_id"] is not None
        session["purpose"] = PURPOSE_CATALOGUE_ACCESS if catalogue else PURPOSE_CONNECT
        if session["expires_at"] <= _now():
            # Recorded here and returned; complete() raises the refusal after this
            # transaction has committed, so the 'expired' status is kept.
            cursor.execute("update public.whatsapp_signup_sessions set status = 'expired' "
                           "where id = %s", (session["id"],))
            session["status"] = "expired"
            return session
        if event in ("CANCEL", "ERROR"):
            cursor.execute(
                "update public.whatsapp_signup_sessions set status = %s, meta_event = %s, "
                "current_step = %s, last_error_code = %s, last_error_message = %s, completed_at = now() "
                "where id = %s",
                ("cancelled" if event == "CANCEL" else "error", event,
                 _short(data.get("current_step"), 100), _short(data.get("error_code"), 100),
                 _short(data.get("error_message"), 500), session["id"]),
            )
            _audit(cursor, user_id, f"whatsapp_signup.{event.lower()}", str(session["id"]),
                   {"current_step": _short(data.get("current_step"), 100),
                    "error_code": _short(data.get("error_code"), 100),
                    **({"purpose": PURPOSE_CATALOGUE_ACCESS} if catalogue else {})})
            session["status"] = "cancelled" if event == "CANCEL" else "error"
            return session
        if catalogue:
            # Separate path: no mode check (a General login finishes with a plain FINISH), and neither
            # the browser's ids nor Meta's event type are used or recorded as a WhatsApp number.
            cursor.execute("update public.whatsapp_signup_sessions set status = 'authorised', "
                           "meta_event = %s where id = %s", (event, session["id"]))
            _audit(cursor, user_id, "whatsapp_signup.authorised", str(session["id"]),
                   {"purpose": PURPOSE_CATALOGUE_ACCESS, "event": event})
            session.update(status="authorised", meta_event=event)
            return session
        if coexistence.enabled():
            cursor.execute("select requested_mode from public.whatsapp_signup_sessions "
                           "where id = %s", (session["id"],))
            requested = cursor.fetchone()[0] or MODE_NEW_NUMBER
            if _EVENT_MODE.get(event) != requested:
                # Meta reported a different kind of onboarding than the owner chose: not trusted.
                cursor.execute(
                    "update public.whatsapp_signup_sessions set status = 'error', meta_event = %s, "
                    "last_error_code = 'mode_mismatch', last_error_message = %s, "
                    "completed_at = now() where id = %s",
                    (event, "The WhatsApp setup that finished did not match the option you "
                            "chose. Nothing was connected. Start again.", session["id"]))
                _audit(cursor, user_id, "whatsapp_signup.mode_mismatch", str(session["id"]),
                       {"event": event, "requested_mode": requested})
                session["status"] = "error"
                return session
        waba_id = meta_graph.require_id(data.get("waba_id"), "WhatsApp Business Account")
        phone_number_id = data.get("phone_number_id")
        if phone_number_id or event != "FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING":
            phone_number_id = meta_graph.require_id(phone_number_id, "Phone number")
        else:
            # Meta's Business-app finish event carries only the account id; the number is looked
            # up from the account once the code is exchanged (see _complete_claimed).
            phone_number_id = None
        business_id = data.get("business_id")
        business_id = meta_graph.require_id(business_id, "Business") if business_id else None
        cursor.execute(
            "update public.whatsapp_signup_sessions set status = 'authorised', meta_event = %s, "
            "waba_id = %s, phone_number_id = %s, business_id = %s, coexistence = %s "
            "where id = %s",
            (event, waba_id, phone_number_id, business_id,
             event == "FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING", session["id"]),
        )
        _audit(cursor, user_id, "whatsapp_signup.authorised", str(session["id"]),
               {"waba_id": waba_id, "phone_number_id": phone_number_id, "event": event})
        session.update(status="authorised", meta_event=event, waba_id=waba_id,
                       phone_number_id=phone_number_id, business_id=business_id,
                       coexistence=event == "FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING")
        return session


def _short(value: Any, limit: int) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text[:limit] or None


def _set(settings: Settings, tenant_id: str, session_id: str, **fields: Any) -> None:
    allowed = {"status", "display_phone_number", "last_error_code", "last_error_message",
               "completed_at", "current_step"}
    assert set(fields) <= allowed  # noqa: S101 - programming guard, fixed column list
    assignments = ", ".join(f"{name} = %s" for name in fields)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(f"update public.whatsapp_signup_sessions set {assignments} "  # noqa: S608
                       "where id = %s and tenant_id = app.current_tenant_id()",
                       (*fields.values(), session_id))


def _fail(settings: Settings, tenant_id: str, session_id: str, code: str, message: str,
          *, status: str = "error", diagnosis: str = "") -> dict[str, Any]:
    _set(settings, tenant_id, session_id, status=status, last_error_code=code[:100],
         last_error_message=message[:500])
    if diagnosis:  # T1086: token-free step diagnosis, one compact key=value string
        logger.warning("WhatsApp signup step failed tenant=%s session=%s code=%s diagnosis=%s",
                       tenant_id, session_id, code, diagnosis[:_DIAG_MAX])
    else:
        logger.warning("WhatsApp signup step failed tenant=%s session=%s code=%s",
                       tenant_id, session_id, code)
    return {"status": status, "error_code": code, "message": message}


def complete(settings: Settings, tenant_id: str, user_id: str,
             form: dict[str, Any]) -> dict[str, Any]:
    """Handle the browser's report of Meta's session-info event (+ the code on FINISH)."""
    event = str(form.get("event") or "").strip()
    if event not in FINISH_EVENTS + ("CANCEL", "ERROR"):
        raise ServiceError("Unknown signup event.", 400)
    code = str(form.get("code") or "").strip()
    if event in FINISH_EVENTS and not 0 < len(code) <= 2048:
        # Refused BEFORE the claim, so the state is not consumed by a malformed report.
        raise ServiceError("Meta did not return a valid authorisation code. Start again.", 400)
    session = _claim(settings, tenant_id, user_id, str(form.get("state") or ""), event, form)
    session_id = str(session["id"])
    if session["status"] == "expired":
        raise ServiceError("This signup took too long and expired. Start again.", 410)
    if event in ("CANCEL", "ERROR"):
        return {"status": session["status"], "session_id": session_id}
    if session["status"] == "error":  # mode mismatch (recorded in _claim)
        raise ServiceError("The WhatsApp setup that finished did not match the option you "
                           "chose, so nothing was connected. Start again.", 409)
    # From here the state and the one-time code are spent: ANY failure is recorded on the
    # session ('error', never left looking in progress) before it is surfaced.
    catalogue = session.get("purpose") == PURPOSE_CATALOGUE_ACCESS
    try:
        if catalogue:
            return _complete_catalogue(settings, tenant_id, user_id, session, code)
        return _complete_claimed(settings, tenant_id, user_id, session, code)
    except Exception as error:
        detail = error.message if isinstance(error, ServiceError) else (
            "Giving catalogue access failed." if catalogue else "Connecting the number failed.")
        try:
            _fail(settings, tenant_id, session_id, f"unexpected:{type(error).__name__}"[:100],
                  f"{detail} Start the signup again."[:500])
            if catalogue:
                _audit_session(settings, tenant_id, user_id, "whatsapp_signup.error", session_id,
                               {"purpose": PURPOSE_CATALOGUE_ACCESS,
                                "error_code": f"unexpected:{type(error).__name__}"[:100]})
        except Exception:  # noqa: BLE001,S110 - the database may be the thing that failed
            pass
        raise


CATALOGUE_NO_ACCESS = ("Meta did not give access to a catalogue. "
                       "Press Give catalogue access again and choose your catalogue.")


def _audit_session(settings: Settings, tenant_id: str, user_id: str | None, action: str,
                   session_id: str, metadata: dict[str, Any]) -> None:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        _audit(cursor, user_id, action, session_id, metadata)


CATALOGUE_NOT_APPROVED = ("Meta has not yet approved Samma to manage catalogues for this business. "
                          "This usually clears after Meta's review.")
CATALOGUE_NONE_ATTACHED = ("Meta did not attach a catalogue to this access. "
                           "Press Give catalogue access again and tick your catalogue when Meta asks.")
_DIAG_MAX = 600
CATALOGUE_STEPS = ("waba_catalogs", "owner_business", "owned_catalogs", "debug_token", "granted_ids",
                   "assigned_catalogs", "product_catalog")
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def _safe_name(value: Any) -> str:
    """A Meta-supplied label (scope name, token type) kept only when it looks like a plain identifier."""
    text = value if isinstance(value, str) else ""
    return text if _SAFE_NAME.match(text) else "?"


def _refusal(error: ServiceError) -> dict[str, Any]:
    """Only Meta's numeric code / subcode and the http status of a refusal; never its message."""
    out: dict[str, Any] = {"http": error.status}
    code = getattr(error, "meta_code", None)
    sub = getattr(error, "meta_subcode", None)
    if isinstance(code, int):
        out["code"] = code
    if isinstance(sub, int):
        out["subcode"] = sub
    return out


@dataclass
class CatalogueCheck:
    """Token-free diagnosis of ``_token_reads_catalogues``. Truthy exactly when the token can read a
    catalogue, so it can be used wherever the T1085 boolean was. Holds step names, outcomes, Meta's
    numeric error codes, scope NAMES and target counts only: never a token, secret, user id or URL."""

    ok: bool = False
    steps: list[dict[str, Any]] = field(default_factory=list)
    debug: dict[str, Any] | None = None

    def __bool__(self) -> bool:
        return self.ok

    def step(self, name: str, outcome: str, **detail: Any) -> None:
        """Record a step at its natural position, so ``steps`` is always in ``CATALOGUE_STEPS`` order
        (repeated steps, such as one product_catalog per granted id, keep their call order)."""
        rank = CATALOGUE_STEPS.index(name)
        at = len(self.steps)
        while at > 0 and CATALOGUE_STEPS.index(self.steps[at - 1]["step"]) > rank:
            at -= 1
        self.steps.insert(at, {"step": name, "outcome": outcome, **detail})

    def refused(self, name: str, error: ServiceError) -> None:
        self.step(name, "refused", **_refusal(error))

    @property
    def no_catalogue_granted(self) -> bool:
        """debug_token was valid for this app and listed no catalogue target id."""
        return bool(self.debug and self.debug.get("is_valid") and self.debug.get("app_match")
                    and not self.debug.get("catalogue_ids")
                    and not any(e["step"] in ("granted_ids", "assigned_catalogs") and e["outcome"] == "refused"
                                for e in self.steps))

    @property
    def not_approved(self) -> bool:
        """T1087: the assigned-catalogue listing was refused with Meta code 10 or 200 (no permission)."""
        return any(e["step"] == "assigned_catalogs" and e["outcome"] == "refused"
                   and e.get("code") in (10, 200) for e in self.steps)

    @property
    def owner_message(self) -> str:
        if self.not_approved:
            return CATALOGUE_NOT_APPROVED
        return CATALOGUE_NONE_ATTACHED if self.no_catalogue_granted else CATALOGUE_NO_ACCESS

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": self.ok, "steps": self.steps}
        if self.debug is not None:
            out["debug_token"] = self.debug
        return out

    def compact(self) -> str:
        """One key=value line, at most ~600 characters."""
        parts = [f"ok={int(self.ok)}"]
        for entry in self.steps:
            text = f"{entry['step']}={entry['outcome']}"
            extra = [f"{k}={entry[k]}" for k in ("http", "code", "subcode", "id", "count") if k in entry]
            parts.append(text + (f"({','.join(extra)})" if extra else ""))
        if self.debug is not None:
            d = self.debug
            parts.append(f"valid={int(bool(d.get('is_valid')))} app_match={int(bool(d.get('app_match')))} "
                         f"type={d.get('type', '?')} scopes={','.join(d.get('scopes', [])) or '-'} "
                         f"granular={','.join(f'{k}:{v}' for k, v in d.get('granular', {}).items()) or '-'} "
                         f"catalogue_ids={','.join(d.get('catalogue_ids', [])) or '-'}")
        return " ".join(parts)[:_DIAG_MAX]


def _debug_summary(info: Mapping[str, Any], app_match: bool, catalogue_ids: list[str]) -> dict[str, Any]:
    scopes = info.get("scopes")
    granular: dict[str, int] = {}
    for entry in info.get("granular_scopes") if isinstance(info.get("granular_scopes"), list) else []:
        if isinstance(entry, Mapping):
            targets = entry.get("target_ids")
            name = _safe_name(entry.get("scope"))
            granular[name] = granular.get(name, 0) + (len(targets) if isinstance(targets, list) else 0)
    return {"is_valid": info.get("is_valid") is True, "app_match": app_match,
            "type": _safe_name(info.get("type")),
            "scopes": [_safe_name(x) for x in scopes][:30] if isinstance(scopes, list) else [],
            "granular": dict(list(granular.items())[:30]), "catalogue_ids": catalogue_ids[:20]}


def _token_reads_catalogues(version: str, token: str, waba_id: str) -> CatalogueCheck:
    """Truthy when the token can read at least one catalogue: those connected to the WABA, or the owning
    business's own catalogues, or (T1085) a catalogue the owner granted to this token, which
    debug_token lists and product_catalog can read. A catalogue-only grant has no WABA asset, so the
    first reads may be refused. Any Meta refusal means "cannot read".

    T1086: the result also records, token-free, what each step did (see ``CatalogueCheck``)."""
    check = CatalogueCheck()
    pending = CATALOGUE_STEPS

    def skip_rest() -> None:
        done = {e["step"] for e in check.steps}
        for name in pending:
            if name not in done:
                check.step(name, "skipped")

    try:
        found = meta_graph.waba_product_catalogs(version, token, waba_id)
        check.step("waba_catalogs", "ok" if found else "empty", **({"count": len(found)} if found else {}))
        if found:
            check.ok = True
            skip_rest()
            return check
    except meta_graph.MetaGraphError as error:
        check.refused("waba_catalogs", error)
    try:
        business_id = meta_graph.waba_owner_business_id(version, token, waba_id)
        check.step("owner_business", "ok" if business_id else "empty")
        if business_id:
            owned = meta_graph.business_owned_catalogs(version, token, business_id)
            check.step("owned_catalogs", "ok" if owned else "empty", **({"count": len(owned)} if owned else {}))
            if owned:
                check.ok = True
                skip_rest()
                return check
    except meta_graph.MetaGraphError as error:
        done = {e["step"] for e in check.steps}
        check.refused("owned_catalogs" if "owner_business" in done else "owner_business", error)
    cfg = meta_graph.config()
    try:
        info = meta_graph.debug_token(version, cfg, token)
        app_match = bool(cfg.app_id) and str(info.get("app_id") or "") == cfg.app_id
    except (meta_graph.MetaGraphError, ServiceError) as error:
        check.refused("debug_token", error)
        skip_rest()
        return check
    valid = info.get("is_valid") is True and app_match
    granted: list[str] = []
    granted_error: ServiceError | None = None
    if valid:
        # Same guard as T1085: a Meta/service error while reading the granted ids means "cannot read".
        try:
            granted = meta_graph.granted_catalog_ids(info)
        except (meta_graph.MetaGraphError, ServiceError) as error:
            granted_error = error
    check.debug = _debug_summary(info, app_match, granted)
    if not valid:
        check.step("debug_token", "refused")
        skip_rest()
        return check
    check.step("debug_token", "ok")
    if granted_error is not None:
        check.refused("granted_ids", granted_error)
        skip_rest()
        return check
    check.step("granted_ids", "ok" if granted else "empty", **({"count": len(granted)} if granted else {}))
    candidates = granted
    if not granted:
        # T1087: Meta does not always list the catalogue in granular_scopes; ask for the catalogues
        # assigned to the token's system user instead (only when granted_ids is empty).
        try:
            candidates = [str(row["id"]) for row in meta_graph.assigned_product_catalogs(version, token)]
        except (meta_graph.MetaGraphError, ServiceError) as error:
            check.refused("assigned_catalogs", error)
            skip_rest()
            return check
        check.step("assigned_catalogs", "ok" if candidates else "empty",
                   **({"count": len(candidates)} if candidates else {}))
        if not candidates:
            skip_rest()
            return check
    for catalog_id in candidates:
        try:
            meta_graph.product_catalog(version, token, catalog_id)
            check.step("product_catalog", "ok", id=catalog_id)
            check.ok = True
            return check
        except (meta_graph.MetaGraphError, ServiceError) as error:
            check.step("product_catalog", "refused", id=catalog_id, **_refusal(error))
    return check


def _complete_catalogue(settings: Settings, tenant_id: str, user_id: str,
                        session: dict[str, Any], code: str) -> dict[str, Any]:
    """T1084: finish "Give catalogue access". Exchanges the code, checks the new token against Meta and
    stores it as the channel's ``catalogue_token``. Never records a channel, never touches the
    business_token, webhooks, registration or coexistence."""
    session_id = str(session["id"])
    channel_id = str(session["channel_id"])
    version = settings.whatsapp_graph_api_version
    purpose = {"purpose": PURPOSE_CATALOGUE_ACCESS}

    def failed(code_label: str, message: str, check: CatalogueCheck | None = None) -> dict[str, Any]:
        result = _fail(settings, tenant_id, session_id, code_label, message,
                       diagnosis=check.compact() if check is not None else "")
        try:
            _audit_session(settings, tenant_id, user_id, "whatsapp_signup.error", session_id,
                           {**purpose, "error_code": code_label[:100],
                            **({"diagnosis": check.as_dict()} if check is not None else {})})
        except Exception:  # noqa: BLE001,S110 - the failure itself is already recorded
            pass
        return {**result, "session_id": session_id, "purpose": PURPOSE_CATALOGUE_ACCESS}

    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute("select waba_id from public.tenant_channels where id = %s "
                       "and tenant_id = app.current_tenant_id() and channel_type = 'whatsapp'",
                       (channel_id,))
        row = cursor.fetchone()
    waba_id = str(row[0]) if row and row[0] else ""
    if not waba_id:
        return failed("catalogue:no_channel", "This WhatsApp number has no business account yet. "
                                              "Connect WhatsApp first.")
    try:
        exchanged = meta_graph.exchange_code(version, meta_graph.config(), code)
    except meta_graph.MetaGraphError as error:
        return failed(f"exchange:{error.code_label}", "Meta did not accept the authorisation. "
                                                      "Press Give catalogue access again.")
    token = exchanged["access_token"]
    expires_at = None
    if isinstance(exchanged.get("expires_in"), int) and exchanged["expires_in"] > 0:
        expires_at = _now() + timedelta(seconds=exchanged["expires_in"])
    check = _token_reads_catalogues(version, token, waba_id)
    if not check:
        return failed("catalogue:no_access", check.owner_message, check)
    logger.info("Catalogue access verified tenant=%s session=%s diagnosis=%s",
                tenant_id, session_id, check.compact())
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            sealed = credential_vault.encrypt(token, channel_id=channel_id, kind="catalogue_token")
            cursor.execute(
                "select app.signup_store_credential(%s, 'catalogue_token', %s, %s, %s, %s, %s, %s)",
                (session_id, sealed.ciphertext, sealed.nonce, credential_vault.ALGORITHM,
                 sealed.key_ref, sealed.fingerprint, expires_at))
    except Exception as error:  # noqa: BLE001
        if getattr(error, "sqlstate", None) == "22023":  # kind not allowed: 0077 not applied
            return failed("catalogue:not_set_up", "Catalogue access is not set up on this server yet. "
                                                  "Ask your platform administrator.")
        raise
    _set(settings, tenant_id, session_id, status="ready", completed_at=_now(),
         last_error_code=None, last_error_message=None)
    _audit_session(settings, tenant_id, user_id, "whatsapp_signup.ready", session_id,
                   {**purpose, "channel_id": channel_id})
    return {"status": "ready", "session_id": session_id, "purpose": PURPOSE_CATALOGUE_ACCESS}


def _complete_claimed(settings: Settings, tenant_id: str, user_id: str,
                      session: dict[str, Any], code: str) -> dict[str, Any]:
    """Steps after a successful FINISH claim. Handled failures return a result."""
    session_id = str(session["id"])
    version = settings.whatsapp_graph_api_version
    # 0. T1049: the plan's WhatsApp-number limit, BEFORE any Meta call so nothing is half-connected.
    #    When the session does not name the number yet it is checked again once Meta shows it.
    #    A session that does not name the number yet is checked as "adding a number" up front. At or
    #    over the limit it may only go on when it is a locally provable reconnect: the tenant has
    #    exactly one WhatsApp channel on this WABA and that channel's phone_number_id is stored.
    #    Meta must then name that same number, otherwise the session is refused (no registration,
    #    no channel write).
    number_named = session["phone_number_id"] is not None
    reconnect_of: str | None = None
    refusal: ServiceError | None = None
    if number_named:
        _check_number_limit(settings, tenant_id, session["phone_number_id"])
    else:
        try:
            _check_number_limit(settings, tenant_id, None)
        except ServiceError as error:
            reconnect_of = _sole_waba_number(settings, tenant_id, session["waba_id"])
            if reconnect_of is None:
                raise
            refusal = error
    # 1. Code -> business token (5-minute TTL; single use).
    try:
        exchanged = meta_graph.exchange_code(version, meta_graph.config(), code)
    except meta_graph.MetaGraphError as error:
        return {**_fail(settings, tenant_id, session_id, f"exchange:{error.code_label}",
                        "Meta did not accept the authorisation. Start the signup again."),
                "session_id": session_id}
    token = exchanged["access_token"]
    expires_at = None
    if isinstance(exchanged.get("expires_in"), int) and exchanged["expires_in"] > 0:
        expires_at = _now() + timedelta(seconds=exchanged["expires_in"])

    # 2. The posted ids must be visible to this token (tamper check).
    try:
        numbers = meta_graph.waba_phone_numbers(version, token, session["waba_id"])
    except meta_graph.MetaGraphError as error:
        return {**_fail(settings, tenant_id, session_id, f"verify:{error.code_label}",
                        "Meta did not let us read the selected WhatsApp account. Start again."),
                "session_id": session_id}
    if session["phone_number_id"] is None:
        # FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING without a phone_number_id: the account must have
        # exactly one number, otherwise nothing is guessed.
        if len(numbers) != 1:
            return {**_fail(settings, tenant_id, session_id,
                            "verify:no_number" if not numbers else "verify:several_numbers",
                            "Meta did not show a WhatsApp number on the shared account. Start again."
                            if not numbers else
                            "The shared WhatsApp account has more than one number, so Samma cannot "
                            "tell which one to connect. Start again and choose one number."),
                    "session_id": session_id}
        try:
            session["phone_number_id"] = meta_graph.require_id(numbers[0].get("id"), "Phone number")
        except ServiceError:
            return {**_fail(settings, tenant_id, session_id, "verify:bad_number",
                            "Meta returned a phone number Samma could not read. Start again."),
                    "session_id": session_id}
        if refusal is not None and session["phone_number_id"] != reconnect_of:
            raise refusal  # over the limit and not the number the tenant already has
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute("update public.whatsapp_signup_sessions set phone_number_id = %s "
                           "where id = %s and tenant_id = app.current_tenant_id()",
                           (session["phone_number_id"], session_id))
    if not number_named:  # reconnect-of-own-WABA path: now that the number is known, re-check
        _check_number_limit(settings, tenant_id, session["phone_number_id"])
    match = next((n for n in numbers if str(n.get("id")) == session["phone_number_id"]), None)
    if match is None:
        return {**_fail(settings, tenant_id, session_id, "verify:ids_mismatch",
                        "The selected phone number does not belong to the shared WhatsApp account."),
                "session_id": session_id}
    display = _e164(match.get("display_phone_number"))

    # 3. Channel + encrypted token (tenant from context; foreign numbers/accounts refused).
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute("update public.whatsapp_signup_sessions set status = 'token_exchanged', "
                           "display_phone_number = %s where id = %s", (display, session_id))
            cursor.execute("select app.signup_record_channel(%s, %s, %s, %s)",
                           (session_id, session["phone_number_id"], session["waba_id"], display))
            channel_id = str(cursor.fetchone()[0])
            if session["coexistence"]:
                coexistence_service_pending(cursor, channel_id)
                coexistence_clear_disconnected(cursor, channel_id)
            sealed = credential_vault.encrypt(token, channel_id=channel_id, kind="business_token")
            cursor.execute(
                "select app.signup_store_credential(%s, 'business_token', %s, %s, %s, %s, %s, %s)",
                (session_id, sealed.ciphertext, sealed.nonce, credential_vault.ALGORITHM,
                 sealed.key_ref, sealed.fingerprint, expires_at),
            )
    except Exception as error:  # noqa: BLE001
        if getattr(error, "sqlstate", None) == "23505":
            with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
                _audit(cursor, user_id, "whatsapp_signup.refused_foreign_account", session_id,
                       {"waba_id": session["waba_id"], "phone_number_id": session["phone_number_id"]})
            return {**_fail(settings, tenant_id, session_id, "channel:already_connected",
                            "This WhatsApp number or account is already connected to another "
                            "business on this platform."),
                    "session_id": session_id}
        raise  # recorded on the session by complete()
    return {**_continue(settings, tenant_id, session_id, channel_id, token,
                        coexistence=bool(session["coexistence"]),
                        waba_id=session["waba_id"], phone_number_id=session["phone_number_id"]),
            "session_id": session_id}


def _sole_waba_number(settings: Settings, tenant_id: str, waba_id: str | None) -> str | None:
    """The stored phone_number_id when the tenant has exactly one WhatsApp channel on this WABA
    and that id is known; otherwise None (nothing can be proven locally, or on any read error)."""
    if not waba_id:
        return None
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute("select phone_number_id from public.tenant_channels where tenant_id = "
                           "app.current_tenant_id() and channel_type = 'whatsapp' and waba_id = %s "
                           "limit 2", (str(waba_id),))
            rows = cursor.fetchall()
    except Exception:  # noqa: BLE001
        return None
    if len(rows) != 1 or not rows[0][0]:
        return None
    return str(rows[0][0])


def _check_number_limit(settings: Settings, tenant_id: str, phone_number_id: str | None) -> None:
    """Refuse (409) a signup that would add a number past the plan's limit. Reconnecting a number
    the tenant already has is never refused. Raises before any Meta registration call."""
    try:
        whatsapp_numbers.check_can_add(tenant_id, phone_number_id, settings.app_database_url)
    except plans.PlanLimitError as error:
        raise ServiceError(error.message, 409) from None


def coexistence_service_pending(cursor: Any, channel_id: str) -> None:
    """A Business-app number starts with a 'pending' history-import record (migration 0070).

    Runs in the signup transaction behind a savepoint, so a database without 0070 is unaffected."""
    if not coexistence.enabled():
        return
    cursor.execute("savepoint history_import_row")
    try:
        cursor.execute("insert into public.whatsapp_history_imports (tenant_id, channel_id) "
                       "values (app.current_tenant_id(), %s) on conflict do nothing", (channel_id,))
        cursor.execute("release savepoint history_import_row")
    except Exception:  # noqa: BLE001
        cursor.execute("rollback to savepoint history_import_row")


def coexistence_clear_disconnected(cursor: Any, channel_id: str) -> None:
    """A completed Business-app signup means the number is connected again: clear a leftover
    disconnected mark (and write one audit row) in the signup transaction, so a client who
    reconnects is never left silently blocked. Behind a savepoint, so a database without
    migration 0070 is unaffected; a no-op while WHATSAPP_COEXISTENCE_ENABLED is off."""
    if not coexistence.enabled():
        return
    cursor.execute("savepoint coexistence_reconnect")
    try:
        coexistence.clear_disconnected(cursor, channel_id, "EMBEDDED_SIGNUP_COMPLETED")
        cursor.execute("release savepoint coexistence_reconnect")
    except Exception:  # noqa: BLE001
        cursor.execute("rollback to savepoint coexistence_reconnect")


def _e164(value: Any) -> str | None:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return f"+{digits}" if 7 <= len(digits) <= 15 and digits[0] != "0" else None


def _continue(settings: Settings, tenant_id: str, session_id: str, channel_id: str, token: str,
              *, coexistence: bool, waba_id: str, phone_number_id: str) -> dict[str, Any]:
    """Steps that are safe to repeat: subscribe, register, readiness."""
    version = settings.whatsapp_graph_api_version
    try:
        meta_graph.subscribe_app(version, token, waba_id)
    except meta_graph.MetaGraphError as error:
        return _fail(settings, tenant_id, session_id, f"subscribe:{error.code_label}",
                     "Connecting WhatsApp messages to this platform failed. Try Resume.")
    _set(settings, tenant_id, session_id, status="webhook_subscribed",
         last_error_code=None, last_error_message=None)

    if not coexistence:
        try:
            pin = _registration_pin(settings, tenant_id, session_id, channel_id)
            meta_graph.register_phone(version, token, phone_number_id, pin)
        except meta_graph.MetaGraphError as error:
            return _fail(settings, tenant_id, session_id, f"register:{error.code_label}",
                         "Meta did not register the phone number yet. Try Resume, or finish "
                         "any verification Meta asks for in WhatsApp Manager.",
                         status="action_required")
    _set(settings, tenant_id, session_id, status="registered")

    try:
        details = meta_graph.phone_number_details(version, token, phone_number_id)
    except meta_graph.MetaGraphError as error:
        return _fail(settings, tenant_id, session_id, f"details:{error.code_label}",
                     "Could not confirm the number's status with Meta. Try Resume.")
    verified = str(details.get("code_verification_status") or "").upper()
    if verified not in ("VERIFIED", "EXPIRED") and not coexistence:
        # EXPIRED means the verification code lapsed after a successful verification.
        return _fail(settings, tenant_id, session_id, f"verification:{verified or 'unknown'}",
                     "Meta still needs this phone number verified. Finish verification in "
                     "WhatsApp Manager, then press Resume.", status="action_required")
    _set(settings, tenant_id, session_id, status="ready", completed_at=_now(),
         last_error_code=None, last_error_message=None)
    # T1042: optional, best effort, off by default; it can never fail or delay the signup.
    from . import starter_templates  # noqa: PLC0415

    try:
        starter_templates.autosubmit_after_ready(settings, tenant_id, session_id)
    except Exception:  # noqa: BLE001 - best effort; must not stop the coexistence syncs
        logger.warning("Starter-template autosubmit failed tenant=%s session=%s", tenant_id, session_id)
    if coexistence and coexistence_service.enabled():
        # History and contacts only start after these two once-only calls (Meta: within 24 h of
        # onboarding). Idempotent and never raises: a failure is recorded and shown to the owner.
        try:
            coexistence_service.request_syncs(settings, tenant_id, channel_id, token, phone_number_id)
        except Exception:  # noqa: BLE001 - best effort; must not fail the signup
            logger.warning("Coexistence sync request failed tenant=%s session=%s", tenant_id, session_id)
    return {"status": "ready"}


def _registration_pin(settings: Settings, tenant_id: str, session_id: str, channel_id: str) -> str:
    """Reuse the stored PIN on resume; otherwise create and store one BEFORE registering."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        row = credential_vault.read_row(cursor, channel_id, "registration_pin")
        if row and row["revoked_at"] is None:
            return credential_vault.decrypt(row, channel_id=channel_id, kind="registration_pin")
        pin = credential_vault.new_registration_pin()
        sealed = credential_vault.encrypt(pin, channel_id=channel_id, kind="registration_pin")
        cursor.execute(
            "select app.signup_store_credential(%s, 'registration_pin', %s, %s, %s, %s, %s, null)",
            (session_id, sealed.ciphertext, sealed.nonce, credential_vault.ALGORITHM,
             sealed.key_ref, sealed.fingerprint),
        )
        return pin


def resume(settings: Settings, tenant_id: str, session_id: str) -> dict[str, Any]:
    """Continue an interrupted signup from the stored credential (never re-uses the code)."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(_SELECT + " where id = %s and tenant_id = app.current_tenant_id()",
                       (session_id,))
        session = _row(cursor.fetchone())
        if session is None:
            raise ServiceError("Signup not found.", 404)
        if session["status"] not in RESUMABLE or session["channel_id"] is None:
            raise ServiceError("This signup cannot be resumed. Start a new one.", 409)
        if _recorded_purpose(cursor, session["id"]) == PURPOSE_CATALOGUE_ACCESS:
            # Resuming runs the WhatsApp connect steps, which are not this sign-up's steps.
            raise ServiceError("Press Give catalogue access on the WhatsApp catalogue page to try again.", 409)
        channel_id = str(session["channel_id"])
        row = credential_vault.read_row(cursor, channel_id, "business_token")
    if row is None:
        raise ServiceError("This signup has no stored credential. Start a new one.", 409)
    token = credential_vault.decrypt(row, channel_id=channel_id, kind="business_token")
    return _continue(settings, tenant_id, str(session["id"]), channel_id, token,
                     coexistence=bool(session["coexistence"]), waba_id=session["waba_id"],
                     phone_number_id=session["phone_number_id"])


def retry_sync(settings: Settings, tenant_id: str, channel_id: str) -> dict[str, str]:
    """The owner's "Request again" for a contacts / history sync that failed (coexistence numbers).

    Meta accepts each sync once and only within 24 hours of onboarding, so this calls only the syncs
    recorded as failed, never ones that succeeded, and only when the owner asks."""
    if not coexistence.enabled():
        raise ServiceError("This option is not available.", 404)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select c.phone_number_id from public.tenant_channels c "
            "join public.whatsapp_signup_sessions s on s.channel_id = c.id and s.tenant_id = c.tenant_id "
            "where c.id = %s and c.tenant_id = app.current_tenant_id() and s.coexistence limit 1",
            (channel_id,))
        row = cursor.fetchone()
        if row is None:
            raise ServiceError("This number was not connected through the WhatsApp Business app.", 404)
        phone_number_id = row[0]
        token_row = credential_vault.read_row(cursor, channel_id, "business_token")
    if token_row is None:
        raise ServiceError("This number has no stored credential. Connect it again.", 409)
    token = credential_vault.decrypt(token_row, channel_id=channel_id, kind="business_token")
    return coexistence.retry_failed_syncs(settings, tenant_id, channel_id, token, phone_number_id)
