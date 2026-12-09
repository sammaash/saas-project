"""Per-channel, readiness-checked activation of a WhatsApp channel (platform administrators).

Policy (``PLATFORM_CHANNEL_ACTIVATION``):

* ``off`` (default): the action is refused, whatever the checks say.
* ``checked``: a channel is activated only when every *blocking* readiness check passes.

The checks run on the server, fresh, at the moment of the click; nothing about readiness is
read from the form. Meta is only ever read (never written). A Meta read that fails means "not
ready" (fail closed). Payment-method problems (Meta error 141006) and display-name /
verification limits are WARNINGS: replies to customers keep working without them.

The legacy ``PLATFORM_ALLOW_ACTIVE_CHANNELS`` flag is a separate, unchanged mechanism
(``channels.set_channel_status``); nothing here depends on it.
"""

from __future__ import annotations

import re
from typing import Any

from saas import platform
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import credential_vault, meta_graph
from . import validation as v

PASS, FAIL, WARN, UNCHECKED = "pass", "fail", "warn", "unchecked"
ACTIVATABLE_FROM = ("pending", "disabled")
AUDIT_ACTION = "channel.activated_checked"
PAYMENT_ERROR_CODE = 141006
_FULFILLED_SIGNUP = "ready"


def _check(key: str, status: str, message: str, *, blocking: bool = True) -> dict[str, Any]:
    return {"key": key, "status": status, "message": message, "blocking": blocking}


def mask_number(number: str | None) -> str:
    """``+254700001234`` -> ``**********1234``: only the last four digits are kept."""
    digits = _digits(number)
    return ("*" * max(len(digits) - 4, 0)) + digits[-4:] if digits else ""


def _digits(number: str | None) -> str:
    return re.sub(r"\D", "", str(number or ""))


def last4(number: str | None) -> str:
    return _digits(number)[-4:]


def _channel_row(cursor: Any, channel_id: str) -> dict[str, Any] | None:
    cursor.execute(
        "select id, status, phone_number_id, waba_id, display_phone_number, created_via "
        "from public.tenant_channels where id = %s and tenant_id = app.current_tenant_id()",
        (channel_id,),
    )
    row = cursor.fetchone()
    cols = ("id", "status", "phone_number_id", "waba_id", "display_phone_number", "created_via")
    return dict(zip(cols, row, strict=True)) if row else None


def _signup_status(cursor: Any, channel_id: str) -> str | None:
    """Status of the newest signup session that produced this channel (None: no session)."""
    try:
        cursor.execute(
            "select status from public.whatsapp_signup_sessions "
            "where channel_id = %s and tenant_id = app.current_tenant_id() "
            "order by created_at desc limit 1",
            (channel_id,),
        )
    except Exception as error:  # noqa: BLE001
        if getattr(error, "sqlstate", None) in ("42P01", "42703"):
            return None
        raise
    row = cursor.fetchone()
    return row[0] if row else None


def evaluate(settings: Settings, admin_id: str, tenant_id: str, channel_id: str,
             *, live: bool = True) -> dict[str, Any]:
    """Run every readiness check now.

    ``live=False`` skips the Meta reads (used to render the page without depending on Meta's
    latency): the Meta checks come back ``unchecked`` and blocking, so ``ready`` is False.
    ``activate`` always evaluates with ``live=True``.
 Raises ServiceError(404) for a foreign/unknown channel.

    Returns ``{"policy", "channel", "checks", "warnings", "ready", "can_activate"}``. ``ready``
    means every blocking check passed; ``can_activate`` additionally needs policy ``checked``.
    """
    channel_id = v.uuid_value(channel_id, "Channel")
    checks: list[dict[str, Any]] = []

    # a. tenant status (read through the platform role, so it is the authoritative row).
    tenant = platform.get_tenant(admin_id, tenant_id, url=settings.platform_database_url)
    if tenant is None:
        raise v.ServiceError("Tenant not found.", 404)
    if tenant.get("status") == "active":
        checks.append(_check("tenant_active", PASS, "The business account is active."))
    else:
        checks.append(_check("tenant_active", FAIL,
                             f"The business account is {tenant.get('status') or 'not active'}; "
                             "it must be active before its channel can go live."))

    # b-d. channel, token, signup session: one tenant-scoped read transaction.
    token: str | None = None
    token_problem: str | None = None
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        channel = _channel_row(cursor, channel_id)
        if channel is None:
            raise v.ServiceError("Channel not found.", 404)
        signup_status = _signup_status(cursor, channel_id)
        try:
            row = credential_vault.read_row(cursor, channel_id, "business_token")
        except Exception as error:  # noqa: BLE001
            if getattr(error, "sqlstate", None) in ("42P01", "42883", "42703"):
                row = None
            else:
                raise
        if row is None:
            token_problem = "No access token is stored for this channel. Connect WhatsApp again."
        else:
            try:
                token = credential_vault.decrypt(row, channel_id=channel_id, kind="business_token")
            except v.ServiceError as error:
                token_problem = error.message

    if channel["status"] in ACTIVATABLE_FROM:
        checks.append(_check("channel_state", PASS, f"The channel is {channel['status']}."))
    else:
        checks.append(_check("channel_state", FAIL,
                             f"The channel is {channel['status']}; only a pending or disabled "
                             "channel can be activated."))

    if len(last4(channel["display_phone_number"])) == 4:
        checks.append(_check("business_number", PASS,
                             f"Business number recorded (ending {last4(channel['display_phone_number'])})."))
    else:
        checks.append(_check("business_number", FAIL,
                             "No business number is recorded for this channel; it is needed to "
                             "confirm the activation."))

    if token_problem is None:
        checks.append(_check("token", PASS, "An encrypted business token is stored."))
    else:
        checks.append(_check("token", FAIL, token_problem))

    if channel["created_via"] == "embedded_signup" or signup_status is not None:
        if signup_status == _FULFILLED_SIGNUP:
            checks.append(_check("signup", PASS, "WhatsApp signup finished: connected and ready."))
        else:
            checks.append(_check(
                "signup", FAIL,
                "WhatsApp signup has not finished (status: "
                f"{signup_status or 'unknown'}). Finish or resume it first."))
    else:
        checks.append(_check("signup", PASS, "Recorded by hand; no signup session to check.",
                             blocking=False))

    # e. live Meta reads, only with a usable token (fail closed otherwise).
    warnings: list[str] = []
    if not live:
        note = "Not checked yet. Press \"Check with Meta\" to read the live status."
        checks.append(_check("meta_phone", UNCHECKED, note))
        checks.append(_check("meta_subscription", UNCHECKED, note))
    elif token is None:
        checks.append(_check("meta_phone", FAIL, "Meta was not checked: no usable token."))
        checks.append(_check("meta_subscription", FAIL, "Meta was not checked: no usable token."))
    elif not channel["waba_id"]:
        checks.append(_check("meta_phone", FAIL, "Meta was not checked: no WABA ID is recorded."))
        checks.append(_check("meta_subscription", FAIL, "Meta was not checked: no WABA ID is recorded."))
    else:
        _meta_checks(settings, token, channel, checks, warnings)

    warnings_checks = [_check("warning", WARN, text, blocking=False) for text in warnings]
    all_checks = checks + warnings_checks
    ready = all(c["status"] == PASS for c in all_checks if c["blocking"])
    # One-click: the button is offered when nothing blocking has FAILED (Meta checks that were
    # not read on a page view are "unchecked"); the click itself re-runs every check live.
    can_submit = all(c["status"] in (PASS, UNCHECKED) for c in all_checks if c["blocking"])
    return {
        "policy": settings.channel_activation,
        "channel": channel,
        "checks": all_checks,
        "warnings": warnings,
        "ready": ready,
        "can_activate": ready and settings.channel_activation == "checked",
        "can_submit": can_submit and settings.channel_activation == "checked",
    }


def _meta_checks(settings: Settings, token: str, channel: dict[str, Any],
                 checks: list[dict[str, Any]], warnings: list[str]) -> None:
    version = settings.whatsapp_graph_api_version

    def note_payment(error: meta_graph.MetaGraphError) -> bool:
        if error.meta_code == PAYMENT_ERROR_CODE:
            warnings.append("Meta reports a payment-method problem on the WhatsApp account "
                            f"(error {PAYMENT_ERROR_CODE}). Replies to customers still work; "
                            "add a payment method in WhatsApp Manager before sending templates.")
            return True
        return False

    # Phone number status.
    try:
        details = meta_graph.phone_number_status(version, token, channel["phone_number_id"])
    except meta_graph.MetaGraphError as error:
        if note_payment(error):
            # A payment-method problem is a warning, never a blocker: Meta answered (so the
            # token works) but declined to report status because of billing.
            checks.append(_check("meta_phone", WARN,
                                 "Meta could not report the number's status because of the "
                                 "payment-method problem above. Not treated as a blocker.",
                                 blocking=False))
        else:
            checks.append(_check("meta_phone", FAIL,
                                 f"Meta could not be read ({error.message}). "
                                 "The number is treated as not ready."))
    else:
        status = str(details.get("status") or "").upper()
        if status == "CONNECTED":
            checks.append(_check("meta_phone", PASS, "Meta reports the phone number as CONNECTED."))
        else:
            checks.append(_check("meta_phone", FAIL,
                                 f"Meta reports the phone number as {status or 'unknown'}, not CONNECTED."))
        name_status = str(details.get("name_status") or "").upper()
        if name_status and name_status not in ("APPROVED", "AVAILABLE_WITHOUT_REVIEW"):
            warnings.append(f"The display name is {name_status} at Meta. Replies still work; "
                            "the name shown to customers may be limited.")
        verification = str(details.get("code_verification_status") or "").upper()
        if verification and verification not in ("VERIFIED", "EXPIRED"):
            warnings.append(f"Meta shows the number's verification as {verification}. Replies "
                            "still work; Meta may apply limits until it is verified.")

    # Webhook subscription of the account to OUR app.
    app_id = meta_graph.config().app_id
    if not app_id:
        checks.append(_check("meta_subscription", FAIL,
                             "This server does not know its Meta app id (META_APP_ID), so the "
                             "webhook subscription cannot be confirmed."))
        return
    try:
        apps = meta_graph.subscribed_apps(version, token, channel["waba_id"])
    except meta_graph.MetaGraphError as error:
        if note_payment(error):
            checks.append(_check("meta_subscription", WARN,
                                 "Meta could not report the webhook subscription because of the "
                                 "payment-method problem above. Not treated as a blocker.",
                                 blocking=False))
        else:
            checks.append(_check("meta_subscription", FAIL,
                                 f"Meta could not be read ({error.message}). Subscription treated "
                                 "as not confirmed."))
        return
    subscribed = any(
        str((entry.get("whatsapp_business_api_data") or {}).get("id") or entry.get("id") or "") == app_id
        for entry in apps
    )
    if subscribed:
        checks.append(_check("meta_subscription", PASS, "The WhatsApp account is subscribed to this platform."))
    else:
        checks.append(_check("meta_subscription", FAIL,
                             "The WhatsApp account is not subscribed to this platform's app, so "
                             "customer messages would not arrive."))


def activate(settings: Settings, admin_id: str, tenant_id: str, channel_id: str,
             confirm_last4: str) -> dict[str, Any]:
    """Re-run the checks and, only if all blocking ones pass, activate in one transaction."""
    if settings.channel_activation != "checked":
        raise v.ServiceError("Activating channels from the dashboard is disabled in this environment.", 403)
    report = evaluate(settings, admin_id, tenant_id, channel_id, live=True)  # 404 for a foreign channel
    channel = report["channel"]
    if not report["ready"]:
        first = next(c for c in report["checks"] if c["blocking"] and c["status"] != PASS)
        error = v.ServiceError(f"Not ready to activate: {first['message']}", 409)
        error.report = report  # the live result, so the page can show every blocker after the click
        raise error
    expected = last4(channel["display_phone_number"])
    if not re.fullmatch(r"[0-9]{4}", (confirm_last4 or "").strip()) or (confirm_last4 or "").strip() != expected:
        raise v.ServiceError("The last 4 digits do not match this channel's business number.", 400)

    metadata = {
        "policy": "checked",
        "masked_number": mask_number(channel["display_phone_number"]),
        "from_status": channel["status"],
        "checks": [{"key": c["key"], "status": c["status"], "blocking": c["blocking"],
                    "message": c["message"]} for c in report["checks"]],
        "warnings": report["warnings"],
    }
    with v.translated():
        # One platform transaction: the status change and the audit record commit together.
        with platform.platform_transaction(admin_id, settings.platform_database_url) as cursor:
            from psycopg.types.json import Jsonb  # noqa: PLC0415

            cursor.execute("select app.platform_set_channel_status(%s, 'active')", (channel["id"],))
            cursor.execute(
                "select app.platform_record_audit(%s, %s, 'tenant_channel', %s, %s)",
                (tenant_id, AUDIT_ACTION, str(channel["id"]), Jsonb(metadata)),
            )
    return report
