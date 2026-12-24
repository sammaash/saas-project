"""Starter templates (T1042): give every business its own copies of the two standard
out-of-window templates and connect them to the automations that need them.

Quotation follow-ups and restock notifications send outside the 24-hour window only with a
Meta-approved template on the business's OWN WhatsApp account, and a template belongs to one
account. This module

* creates the matching starter (``message_templates.STARTERS``, wording and category untouched)
  for each automation the plan includes, and submits it to Meta through the normal
  ``message_templates`` lifecycle (validate -> approve -> submit);
* reports, per template, where it stands (not created / submitted / approved / rejected /
  recategorised) for the Automations page, the admin tenant page and the connection page;
* assigns an approved starter to its automation when Meta's status webhook says so, through
  ``automations.assign_template`` (same checks), only while the automation has no template.

Rules that hold everywhere here: nothing is ever resubmitted by itself (a rejected, paused or
recategorised template waits for a person); an automation is never switched on; no message is
sent; no migration is needed (it uses 0055/0057 tables as they are). The templates are made by
the platform (``created_by`` null), which is what makes them usable on every plan, and are
recognised by the ``starter`` marker in their ``created`` history event.
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Any

from saas import plans
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import automations
from . import message_templates as templates
from .validation import ServiceError

logger = logging.getLogger("platform_admin")

#: automation kind -> key in ``message_templates.STARTERS``. Booking kinds are out of scope.
STARTER_KINDS: dict[str, str] = {"quotation_followup": "quotation_follow_up",
                                 "restock": "restock_notification"}
LANGUAGE = "en"
#: The plan feature each kind needs (kept equal to ``plan_gate.AUTOMATION_KIND_FEATURES``).
KIND_FEATURES: dict[str, str] = {"quotation_followup": plans.AUTOMATIONS, "restock": plans.AUTOMATIONS}

SIGNUP_AUDIT_ACTION = "whatsapp_signup.starter_templates"

STATE_LABELS = {
    "not_created": "Not created",
    "not_submitted": "Not sent to Meta yet",
    "submitted": "Submitted, waiting for Meta",
    "approved": "Approved",
    "rejected": "Rejected by Meta",
    "recategorised": "Recategorised, needs your decision",
    "paused": "Paused or disabled by Meta",
}
_PRE_SUBMIT = ("draft", "validated", "owner_approved")
#: Owner-facing summary of the template behind one automation.
READINESS_LABELS = {"missing": "Template missing", "waiting": "Waiting for Meta", "ready": "Template ready"}


#: The staff alert template is not an automation: it is never listed with ``STARTER_KINDS`` (so no
#: automation page, plan check or "Set up starter templates" button sees it), but it is made by the
#: same create -> validate -> approve -> submit steps below.
STAFF_ALERT_KIND = "staff_alert"
#: Recorded as the approver of the fixed staff alert wording (no person presses a button for it).
SYSTEM_ACTOR = "00000000-0000-0000-0000-000000000000"


def starter(kind: str) -> dict[str, Any]:
    if kind == STAFF_ALERT_KIND:
        return templates.STAFF_ALERT_STARTER
    return templates.STARTERS[STARTER_KINDS[kind]]


def eligible_kinds(settings: Settings, tenant_id: str) -> list[str]:
    """Kinds this business's plan includes. Fails closed: an unreadable plan raises."""
    if not plans.enforcement_enabled():
        return list(STARTER_KINDS)
    info = plans.tenant_plan(tenant_id, settings.app_database_url)
    return [kind for kind in STARTER_KINDS if info.allows(KIND_FEATURES[kind])]


def primary_channel(settings: Settings, tenant_id: str) -> dict[str, Any] | None:
    """The WhatsApp number the starters belong to: the oldest active one that has an account
    id, else the oldest pending one. (Several numbers on ONE account share its templates.)"""
    usable = [c for c in templates.channels(settings, tenant_id)
              if c["status"] in ("active", "pending") and re.fullmatch(r"[0-9]{1,32}", str(c["waba_id"]))]
    usable.sort(key=lambda c: c["status"] != "active")  # stable: creation order within a status
    return usable[0] if usable else None


# --------------------------------------------------------------------------- reads
def _find(cursor: Any, channel_id: str, name: str) -> dict[str, Any] | None:
    cursor.execute(templates._select(cursor) + " where tenant_id = app.current_tenant_id() "  # noqa: SLF001
                   "and channel_id = %s and name = %s and language = %s "
                   "and status <> 'archived_local'", (channel_id, name, LANGUAGE))
    return templates._row(cursor.fetchone())  # noqa: SLF001


def _is_starter(cursor: Any, template: dict[str, Any], kind: str) -> bool:
    """Made by the platform for this kind (never a template a person created by that name)."""
    cursor.execute(
        "select exists (select 1 from public.whatsapp_templates t join "
        "public.whatsapp_template_events e on e.template_id = t.id and e.tenant_id = t.tenant_id "
        "where t.id = %s and t.tenant_id = app.current_tenant_id() and t.created_by is null "
        "and e.event = 'created' and e.detail->>'starter' = %s)", (str(template["id"]), kind))
    return bool(cursor.fetchone()[0])


def state_of(template: dict[str, Any] | None) -> str:
    """not_created / not_submitted / submitted / approved / rejected / recategorised / paused."""
    if template is None:
        return "not_created"
    status = template["status"]
    if status in _PRE_SUBMIT and not template.get("meta_template_id"):
        return "not_submitted"
    if status == "rejected":
        return "rejected"
    if status in ("paused", "disabled"):
        return "paused"
    meta_category = template.get("meta_category")
    if meta_category and meta_category != template["category"]:
        return "recategorised"
    if status == "approved":
        return "approved"
    return "submitted"


def overview(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """Per eligible kind: the starter's template, its state and whether it is assigned.

    ``available`` is False (with ``reason``) when the action cannot run at all: the schema is
    absent, there is no connected WhatsApp account, or the plan includes neither automation."""
    result: dict[str, Any] = {"available": False, "reason": None, "items": [], "channel": None}
    if not automations.schema_ready(settings, tenant_id):
        result["reason"] = "Automations are not enabled on this server yet."
        return result
    kinds = eligible_kinds(settings, tenant_id)
    channel = primary_channel(settings, tenant_id)
    result["channel"] = channel
    if not kinds:
        result["reason"] = "Your plan does not include these automations."
        return result
    if channel is None:
        result["reason"] = "Connect a WhatsApp number first: templates belong to your WhatsApp account."
        return result
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        for kind in kinds:
            spec = starter(kind)
            template = _find(cursor, str(channel["id"]), spec["name"])
            ours = bool(template) and _is_starter(cursor, template, kind)
            current = automations.load(cursor, kind)
            state = state_of(template)
            result["items"].append({
                "kind": kind, "label": automations.KIND_LABELS[kind], "name": spec["name"],
                "category": spec["category"], "template": template, "ours": ours, "state": state,
                "state_label": STATE_LABELS[state],
                "reason": (template or {}).get("rejected_reason") if state == "rejected" else None,
                "meta_category": (template or {}).get("meta_category"),
                "assigned": bool(current["template_id"]) and bool(template)
                and str(current["template_id"]) == str(template["id"]),
                "automation_has_template": bool(current["template_id"]),
            })
    result["available"] = True
    return result


def readiness(item: dict[str, Any], starter_item: dict[str, Any] | None = None) -> str:
    """missing / waiting / ready for one automation's card (``item`` is from
    ``automations.overview``). An automation with no template yet is "waiting" while its
    starter is with Meta."""
    template = item.get("template")
    if template is None:
        waiting = starter_item is not None and starter_item["state"] == "submitted"
        return "waiting" if waiting else "missing"
    if template.get("status") in ("submitting", "submit_unknown", "pending") or \
            template.get("meta_status") in ("PENDING", "IN_APPEAL"):
        return "waiting"
    if item.get("template_problems"):
        return "missing"
    return "ready"


# --------------------------------------------------------------------------- the action
def _create(settings: Settings, tenant_id: str, channel_id: str, kind: str) -> str | None:
    """Insert the starter as a draft made by the platform. None when it already exists (a
    concurrent press won the unique index)."""
    spec = starter(kind)
    fields = {"name": spec["name"], "language": LANGUAGE, "category": spec["category"],
              "header_text": spec["header_text"], "body_text": spec["body_text"],
              "footer_text": spec["footer_text"], "variables": [dict(v) for v in spec["variables"]],
              "channel_id": channel_id}
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            from psycopg.types.json import Jsonb  # noqa: PLC0415

            cursor.execute(
                "insert into public.whatsapp_templates (tenant_id, channel_id, name, language, "
                "category, header_text, body_text, footer_text, variables, content_hash) "
                "values (app.current_tenant_id(), %s, %s, %s, %s, %s, %s, %s, %s, %s) returning id",
                (channel_id, fields["name"], LANGUAGE, fields["category"], fields["header_text"],
                 fields["body_text"], fields["footer_text"], Jsonb(fields["variables"]),
                 templates.content_hash(fields)))
            template_id = str(cursor.fetchone()[0])
            templates._event(cursor, template_id, "created", to_status="draft",  # noqa: SLF001
                             detail={"starter": kind})
            return template_id
    except Exception as error:  # noqa: BLE001
        if templates._unique_violation(error):  # noqa: SLF001
            return None
        raise


def _audit(settings: Settings, tenant_id: str, user_id: str | None, kind: str, event: str,
           template_id: str, source: str) -> None:
    if kind == STAFF_ALERT_KIND:
        return  # not an automation: the template's own event history records it
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            automations.record_event(cursor, kind, event, subject_id=template_id, actor=user_id,
                                     detail={"source": source, "template": starter(kind)["name"]})
    except Exception as error:  # noqa: BLE001 - the audit row must not undo a submission
        logger.warning("starter template audit failed tenant=%s error=%s", tenant_id,
                       type(error).__name__)


def _ensure(settings: Settings, tenant_id: str, user_id: str, channel: dict[str, Any], kind: str,
            source: str) -> dict[str, Any]:
    """Create (if missing) and submit one starter. Never touches a template that is already
    with Meta, rejected, paused, recategorised, archived or made by a person."""
    out = {"kind": kind, "label": automations.KIND_LABELS.get(kind, starter(kind)["label"]),
           "outcome": "exists", "message": None}
    channel_id = str(channel["id"])
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        existing = _find(cursor, channel_id, starter(kind)["name"])
        resumable = (existing is not None and existing["status"] in _PRE_SUBMIT
                     and not existing["meta_template_id"] and _is_starter(cursor, existing, kind))
    if existing is not None and not resumable:
        return out
    created = existing is None
    template_id = str(existing["id"]) if existing else _create(settings, tenant_id, channel_id, kind)
    if template_id is None:
        return out
    status = "draft" if created else existing["status"]
    try:
        if status == "draft":
            check = templates.validate_template(settings, tenant_id, user_id, template_id)
            if not check.ok:
                raise ServiceError("The standard template does not pass validation: "
                                   + " ".join(check.errors), 409)
            status = "validated"
        if status == "validated":
            templates.owner_approve(settings, tenant_id, user_id, template_id)
        if created:
            _audit(settings, tenant_id, user_id, kind, "starter_template_created", template_id, source)
        result = templates.submit(settings, tenant_id, user_id, template_id)
    except ServiceError as error:
        return {**out, "outcome": "failed", "message": error.message, "template_id": template_id}
    except Exception as error:  # noqa: BLE001 - the other starter must still be tried
        logger.warning("starter template failed tenant=%s kind=%s error=%s", tenant_id, kind,
                       type(error).__name__)
        return {**out, "outcome": "failed", "template_id": template_id,
                "message": "Something went wrong while submitting this template. Try again."}
    if result.get("message"):
        return {**out, "outcome": "failed", "message": result["message"], "template_id": template_id}
    _audit(settings, tenant_id, user_id, kind, "starter_template_submitted", template_id, source)
    return {**out, "outcome": "submitted", "template_id": template_id}


def setup(settings: Settings, tenant_id: str, user_id: str, *, source: str = "button") -> dict[str, Any]:
    """The "Set up starter templates" action. Idempotent: a second run finds the templates
    and does nothing. ``user_id`` (a person: the owner, or the platform admin acting for the
    business) is recorded as approving the fixed starter wording."""
    if not user_id:
        raise ServiceError("Someone must press the button.", 400)
    kinds = eligible_kinds(settings, tenant_id)
    skipped = [k for k in STARTER_KINDS if k not in kinds]
    if not kinds:
        raise ServiceError("Your plan does not include these automations.", 403)
    channel = primary_channel(settings, tenant_id)
    if channel is None:
        raise ServiceError("Connect a WhatsApp number first: templates belong to your WhatsApp account.", 409)
    results = [_ensure(settings, tenant_id, user_id, channel, kind, source) for kind in kinds]
    return {"results": results, "skipped_kinds": skipped}


def ensure_kind(settings: Settings, tenant_id: str, user_id: str, kind: str, *,
                source: str = "dashboard") -> dict[str, Any]:
    """Make sure ONE standard template exists, is submitted to Meta and, once approved, is the
    template of its automation (T1061: the business never sees a template screen).

    Idempotent. Returns ``{"outcome", "message", "assigned"}``: outcome is ``exists`` /
    ``submitted`` / ``failed``. Nothing is assigned over a template someone already chose.
    """
    if kind not in STARTER_KINDS:
        raise ServiceError("Unknown automation.", 404)
    if kind not in eligible_kinds(settings, tenant_id):
        raise ServiceError("Your plan does not include this automation.", 403)
    channel = primary_channel(settings, tenant_id)
    if channel is None:
        raise ServiceError("Connect a WhatsApp number first: templates belong to your WhatsApp account.", 409)
    result = _ensure(settings, tenant_id, user_id, channel, kind, source)
    assigned = False
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        template = _find(cursor, str(channel["id"]), starter(kind)["name"])
        is_ours = template is not None and _is_starter(cursor, template, kind)
    if template is not None and is_ours and state_of(template) == "approved":
        try:
            automations.assign_template(settings, tenant_id, None, kind, str(template["id"]),
                                        system_source="starter_templates", only_if_unassigned=True)
            assigned = True
        except ServiceError:
            assigned = False      # the automation already has a template: leave it alone
    return {"outcome": result["outcome"], "message": result.get("message"), "assigned": assigned,
            "template_id": str(template["id"]) if template else result.get("template_id")}


# --------------------------------------------------------------------------- staff alerts
#: Tenants whose staff alert template was looked at recently by this process, so an alert burst never
#: becomes a burst of Meta calls (a rejected or failed submission waits for a person anyway).
_staff_alert_checked: dict[str, float] = {}
_STAFF_ALERT_RECHECK_SECONDS = 3600.0


def _channel_key(channel: dict[str, Any] | None) -> str:
    """The id of a channel dict, whichever shape it has (``id`` or ``channel_id``)."""
    return str((channel or {}).get("id") or (channel or {}).get("channel_id") or "")


def _alert_channel(settings: Settings, tenant_id: str, channel: dict[str, Any] | None) -> dict[str, Any] | None:
    """The channel the staff alert template belongs to: the SENDING channel when given (a template is
    only valid on the WhatsApp account that sends it), else the tenant's primary channel."""
    wanted = _channel_key(channel)
    if wanted:
        for candidate in templates.channels(settings, tenant_id):
            if str(candidate["id"]) == wanted and re.fullmatch(
                    r"[0-9]{1,32}", str(candidate.get("waba_id") or "")):
                return candidate
        return None   # the sending channel has no usable account: never borrow another account's template
    return primary_channel(settings, tenant_id)


def staff_alert_template(settings: Settings, tenant_id: str,
                         channel: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The tenant's APPROVED staff alert template (made by the platform, category as submitted), or None.

    Reads only; never creates or submits anything. Any problem reading is "no template yet"."""
    try:
        channel = _alert_channel(settings, tenant_id, channel)
        if channel is None:
            return None
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            template = _find(cursor, str(channel["id"]), starter(STAFF_ALERT_KIND)["name"])
            ours = template is not None and _is_starter(cursor, template, STAFF_ALERT_KIND)
        if template is None or not ours or state_of(template) != "approved":
            return None
        return template
    except Exception as error:  # noqa: BLE001 - an alert is still tried as text
        logger.warning("staff alert template lookup failed tenant=%s error=%s", tenant_id,
                       type(error).__name__)
        return None


def ensure_staff_alert(settings: Settings, tenant_id: str, *, source: str = "staff_alert",
                       channel: dict[str, Any] | None = None) -> dict[str, Any]:
    """Make sure the staff alert template exists and is submitted to Meta (once per tenant).

    Idempotent: an existing template (submitted, approved, rejected, paused ...) is never touched, and
    nothing is resubmitted by itself. Approval needs no assignment: the sender finds the approved
    template by its fixed name. Never raises; returns ``{"outcome": exists|submitted|failed|skipped}``.
    """
    try:
        channel = _alert_channel(settings, tenant_id, channel)
        if channel is None:
            return {"outcome": "skipped", "message": "No WhatsApp account is connected yet."}
        return _ensure(settings, tenant_id, SYSTEM_ACTOR, channel, STAFF_ALERT_KIND, source)
    except Exception as error:  # noqa: BLE001
        logger.warning("staff alert template not set up tenant=%s error=%s", tenant_id,
                       type(error).__name__)
        return {"outcome": "failed", "message": "The staff alert template could not be set up."}


def ensure_staff_alert_in_background(settings: Settings, tenant_id: str,
                                     channel: dict[str, Any] | None = None) -> bool:
    """Start ``ensure_staff_alert`` off the request (a slow Meta never delays an alert). At most one
    look per tenant per hour per process. Returns True when one was started."""
    import time  # noqa: PLC0415

    now = time.monotonic()
    key = f"{tenant_id}:{_channel_key(channel)}"
    last = _staff_alert_checked.get(key)
    if last is not None and now - last < _STAFF_ALERT_RECHECK_SECONDS:
        return False
    _staff_alert_checked[key] = now
    try:
        _spawn(ensure_staff_alert, settings, tenant_id, channel=channel)
        return True
    except Exception as error:  # noqa: BLE001
        logger.warning("staff alert template not started tenant=%s error=%s", tenant_id,
                       type(error).__name__)
        return False


def summary_message(outcome: dict[str, Any]) -> tuple[str, str]:
    """(flash text, flash category) for the owner or admin."""
    results = outcome["results"]
    submitted = [r["label"] for r in results if r["outcome"] == "submitted"]
    failed = [r for r in results if r["outcome"] == "failed"]
    parts = []
    if submitted:
        parts.append("Sent to Meta for review: " + ", ".join(submitted) + ".")
    if failed:
        parts.append(" ".join(f"{r['label']}: {r['message']}" for r in failed))
    if not parts:
        parts.append("Nothing new to send: your starter templates already exist.")
    return " ".join(parts), "error" if failed else "ok"


# --------------------------------------------------------------------------- webhook
def auto_assign(settings: Settings, tenant_id: str, template_id: str,
                confirmed_category: str | None = None) -> str | None:
    """Called after Meta's status webhook approved ``template_id``. Assigns it to its
    automation when it is one of our starters, the category Meta just confirmed (``confirmed_category``, from the webhook itself) equals the starter's, and the automation has no
    template yet. Returns the kind assigned, else None. Never enables the automation, never
    raises (the webhook must be acknowledged whatever happens here)."""
    try:
        template = templates.get_template(settings, tenant_id, template_id)
        if template["status"] != "approved" or template.get("language") != LANGUAGE:
            return None
        kind = next((k for k in STARTER_KINDS if starter(k)["name"] == template["name"]), None)
        if kind is None or kind not in eligible_kinds(settings, tenant_id):
            return None
        meta_category = template.get("meta_category")
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            if not confirmed_category:
                # An approval that carries no category: use what an earlier category webhook said
                # (the newest one wins). A submit-time category is never a confirmation.
                cursor.execute(
                    "select detail->>'to' from public.whatsapp_template_events "
                    "where template_id = %s and tenant_id = app.current_tenant_id() "
                    "and event = 'category_changed' and detail->>'source' = 'webhook' "
                    "and coalesce(detail->>'ignored', '') = '' order by created_at desc, id desc limit 1",
                    (template_id,))
                row = cursor.fetchone()
                confirmed_category = str(row[0]).upper() if row and row[0] else None
        if not confirmed_category or confirmed_category != template["category"] \
                or meta_category != confirmed_category:
            # Never confirmed by a webhook, or Meta recategorised it: the owner decides.
            return None
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            if not _is_starter(cursor, template, kind):
                return None
        automations.assign_template(settings, tenant_id, None, kind, template_id,
                                    system_source="starter_templates", only_if_unassigned=True)
        return kind
    except ServiceError as error:
        if error.status != 409 or "already has a template" not in error.message:
            logger.info("starter template not assigned tenant=%s reason=%s", tenant_id, error.message[:120])
        return None
    except Exception as error:  # noqa: BLE001
        logger.warning("starter template auto-assign failed tenant=%s error=%s", tenant_id,
                       type(error).__name__)
        return None


# --------------------------------------------------------------------------- signup
def _spawn(function: Any, *args: Any, **kwargs: Any) -> None:
    """Run off the request so a slow Meta never delays the signup (tests run it inline)."""
    threading.Thread(target=function, args=args, kwargs=kwargs, daemon=True,
                     name="starter-templates").start()


def autosubmit_after_ready(settings: Settings, tenant_id: str, session_id: str) -> None:
    """Signup reached 'ready': when STARTER_TEMPLATES_AUTOSUBMIT is on, run the same action as
    the button in the background. Best effort; never raises."""
    if not getattr(settings, "starter_templates_autosubmit", False):
        return
    try:
        _spawn(_autosubmit, settings, tenant_id, session_id)
    except Exception as error:  # noqa: BLE001
        logger.warning("starter templates not started tenant=%s error=%s", tenant_id, type(error).__name__)
        _record_signup_notice(settings, tenant_id, session_id, [], [
            {"kind": "all", "message": "The submission could not be started. Use Set up starter "
                                       "templates on the Automations page."}])


def _autosubmit(settings: Settings, tenant_id: str, session_id: str) -> None:
    submitted: list[str] = []
    failed: list[dict[str, str]] = []
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute("select started_by from public.whatsapp_signup_sessions where id = %s "
                           "and tenant_id = app.current_tenant_id()", (session_id,))
            row = cursor.fetchone()
        user_id = str(row[0]) if row and row[0] else None
        outcome = setup(settings, tenant_id, user_id or "", source="signup")
        for item in outcome["results"]:
            if item["outcome"] == "submitted":
                submitted.append(item["kind"])
            elif item["outcome"] == "failed":
                failed.append({"kind": item["kind"], "message": str(item["message"])[:200]})
    except ServiceError as error:
        failed.append({"kind": "all", "message": error.message[:200]})
    except Exception as error:  # noqa: BLE001
        logger.warning("starter templates at signup failed tenant=%s session=%s error=%s",
                       tenant_id, session_id, type(error).__name__)
        failed.append({"kind": "all", "message": "Meta could not be reached. Use Set up starter "
                                                 "templates on the Automations page."})
    _record_signup_notice(settings, tenant_id, session_id, submitted, failed)


def _record_signup_notice(settings: Settings, tenant_id: str, session_id: str,
                          submitted: list[str], failed: list[dict[str, str]]) -> None:
    """Write what the signup step did to the audit log so the connection page can show it."""
    if not submitted and not failed:
        return  # everything already existed
    try:
        import json  # noqa: PLC0415

        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(
                "insert into public.audit_log (tenant_id, actor_user_id, actor_type, action, "
                "entity_type, entity_id, metadata) values (app.current_tenant_id(), null, 'system', "
                "%s, 'whatsapp_signup_session', %s, %s::jsonb)",
                (SIGNUP_AUDIT_ACTION, session_id,
                 json.dumps({"submitted": submitted, "failed": failed})))
    except Exception as error:  # noqa: BLE001
        logger.warning("starter templates notice not recorded tenant=%s error=%s", tenant_id,
                       type(error).__name__)


def signup_notice(settings: Settings, tenant_id: str, session_id: Any) -> dict[str, Any] | None:
    """What the starter-template step did for this signup, for the connection page:
    ``{"submitted": n, "failed": [...]}`` or None when it did nothing (flag off, all existed)."""
    if not session_id:
        return None
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(
                "select metadata from public.audit_log where tenant_id = app.current_tenant_id() "
                "and action = %s and entity_type = 'whatsapp_signup_session' and entity_id = %s "
                "order by id desc limit 1", (SIGNUP_AUDIT_ACTION, str(session_id)))
            row = cursor.fetchone()
    except Exception as error:  # noqa: BLE001 - a notice is cosmetic
        logger.warning("starter templates notice unreadable tenant=%s error=%s", tenant_id,
                       type(error).__name__)
        return None
    if not row:
        return None
    data = row[0] if isinstance(row[0], dict) else {}
    return {"submitted": len(data.get("submitted") or []), "failed": list(data.get("failed") or [])}
