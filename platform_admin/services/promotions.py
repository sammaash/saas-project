""""Run a promotion" (T1061): the one simple screen that replaces Message templates and Broadcasts
for a business owner.

The owner picks what to promote, writes (or picks) one message and chooses send now or later.
Behind the scenes this module uses ONLY existing services:

* ``message_templates`` -- finds or creates the right MARKETING template for the message, and
  submits it for Meta approval (validate -> owner-approve -> submit);
* ``broadcasts`` -- the existing broadcast pipeline (audience, consent, opt-out, quiet hours,
  pacing, plan limits) sends it once Meta has approved the template.

No sending rule lives here and nothing is migrated: a promotion is a ``broadcasts`` row whose
``audience`` JSON carries a ``promotion`` marker (what the owner asked for and where it is up to).
The row stays a *draft* while WhatsApp reviews the template; ``advance`` confirms it through
``broadcasts.confirm`` as soon as the template is approved (called from the Meta template webhook
and whenever the owner opens the page). Photos and carousels need the product-photo task (T1054);
until it lands the template is text only.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone
from typing import Any

from psycopg.types.json import Jsonb

from saas import plans
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import broadcasts, catalogue as catalogue_service
from . import message_templates as templates
from . import starter_templates
from .validation import ServiceError

logger = logging.getLogger(__name__)

MAX_PRODUCTS = 10
MAX_MESSAGE = 400
MAX_PRODUCT_NAME = 50
FOOTER = "Reply STOP to stop offers"
TEMPLATE_PREFIX = "promo_"
MARKER = "promotion"

#: The three ready suggestions under the message box.
SUGGESTIONS = (
    {"key": "new_stock", "label": "New stock",
     "text": "New stock has just arrived! Come and see what is new."},
    {"key": "offer", "label": "Offer or discount",
     "text": "Special offer this week: ask us about our discounted prices while stock lasts."},
    {"key": "event", "label": "Event or announcement",
     "text": "We have an announcement! Join us at our next event. Message us to find out more."},
)

#: What the owner sees. Nothing here mentions templates, Meta categories or automations.
WAITING = "Waiting for WhatsApp approval (usually minutes to a few hours)"
SENDING = "Sending"
CANCELLED = "Cancelled"
PLAN_MESSAGE = "Run a promotion is available on {plan}."


# --------------------------------------------------------------------------- plan
def plan_lock(settings: Settings, tenant_id: str) -> str | None:
    """The plan that unlocks promotions when this business's plan lacks them (else None).
    Same rule as the broadcast pipeline (``plans.BROADCASTS``); never locks while plan
    enforcement is off. An unreadable plan raises (the caller fails closed)."""
    if not plans.enforcement_enabled():
        return None
    if plans.plan_allows(tenant_id, plans.BROADCASTS, settings.app_database_url):
        return None
    return plans.definition_for(plans.cheapest_plan_for(plans.BROADCASTS)).name


# --------------------------------------------------------------------------- content
def clean_message(raw: Any) -> str:
    text = "\n".join(line.rstrip() for line in str(raw or "").replace("\r", "").strip().split("\n"))
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    if not text:
        raise ServiceError("Write the message your customers will receive.", 400)
    if len(text) > MAX_MESSAGE:
        raise ServiceError(f"Keep the message under {MAX_MESSAGE} characters "
                           f"(it is {len(text)}).", 400)
    if "{{" in text or "}}" in text:
        raise ServiceError("Please remove the double curly brackets from the message.", 400)
    return text


def pick_products(settings: Settings, tenant_id: str, product_ids: list[str]) -> list[dict[str, str]]:
    """The chosen products, resolved from THIS business's catalogue (an id from another
    business, or one that no longer exists, is refused)."""
    ids = list(dict.fromkeys(str(i) for i in product_ids if str(i).strip()))
    if len(ids) > MAX_PRODUCTS:
        raise ServiceError(f"Choose up to {MAX_PRODUCTS} products.", 400)
    if not ids:
        return []
    own = {str(p["id"]): p for p in catalogue_service.list_catalogue(settings, tenant_id)}
    chosen = []
    for product_id in ids:
        product = own.get(product_id)
        if product is None:
            raise ServiceError("One of the chosen products is no longer in your catalogue.", 400)
        chosen.append({"id": product_id, "name": str(product["name"]).strip()[:MAX_PRODUCT_NAME]})
    return chosen


def template_body(message: str, products: list[dict[str, str]]) -> str:
    """The WhatsApp text: the message, then the chosen products as a short list."""
    if not products:
        return message
    return message + "\n\n" + "\n".join("\u2022 " + p["name"] for p in products)


def template_name(channel_id: str, body: str) -> str:
    """Same wording on the same number -> the same template, so a repeat promotion reuses it."""
    digest = hashlib.sha256(f"{channel_id}\n{body}\n{FOOTER}".encode()).hexdigest()[:12]
    return TEMPLATE_PREFIX + digest


def preview_text(message: str, products: list[dict[str, str]]) -> dict[str, str]:
    return {"body": template_body(message, products), "footer": FOOTER}


# --------------------------------------------------------------------------- template
def _find_template(settings: Settings, tenant_id: str, channel_id: str, name: str):
    for item in templates.list_templates(settings, tenant_id)["templates"]:
        if (str(item["channel_id"]) == str(channel_id) and item["name"] == name
                and item["language"] == templates_language()):
            return item
    return None


def templates_language() -> str:
    return starter_templates.LANGUAGE


def _ensure_template(settings: Settings, tenant_id: str, user_id: str, channel_id: str,
                     body: str) -> dict[str, Any]:
    """Reuse the template for this exact wording, or create it and send it for approval."""
    name = template_name(channel_id, body)
    existing = _find_template(settings, tenant_id, channel_id, name)
    if existing is not None and not (existing["status"] in templates.EDITABLE
                                     and not existing["meta_template_id"]):
        return existing      # approved, waiting at WhatsApp, or refused before (same wording)
    if existing is None:
        template_id = templates.save_draft(settings, tenant_id, user_id, {
            "channel_id": channel_id, "name": name, "language": templates_language(),
            "category": "MARKETING", "header_text": "", "body_text": body, "footer_text": FOOTER})
        status = "draft"
    else:                    # an earlier attempt stopped before it reached WhatsApp: carry on
        template_id, status = str(existing["id"]), existing["status"]
    if status == "draft":
        check = templates.validate_template(settings, tenant_id, user_id, template_id)
        if not check.ok:
            raise ServiceError("This message cannot be sent as a promotion: "
                               + " ".join(check.errors), 400)
        status = "validated"
    if status == "validated":
        templates.owner_approve(settings, tenant_id, user_id, template_id)
    result = templates.submit(settings, tenant_id, user_id, template_id)
    if result.get("message"):
        # WhatsApp could not be reached or refused the request: say so plainly.
        raise ServiceError("WhatsApp did not accept the promotion yet: " + str(result["message"]), 409)
    return templates.get_template(settings, tenant_id, template_id)


def _channel_for_templates(settings: Settings, tenant_id: str) -> str:
    channel = starter_templates.primary_channel(settings, tenant_id)
    if channel is None:
        raise ServiceError("Connect your WhatsApp number first.", 409)
    return str(channel["id"])


# --------------------------------------------------------------------------- audience
def audience(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """``{"count", "channel_id"}``: everyone who agreed to receive offers (marketing consent)."""
    try:
        channel_id = _channel_for_templates(settings, tenant_id)
    except ServiceError:
        return {"count": 0, "channel_id": None}
    result = broadcasts.audience_for(settings, tenant_id, channel_id, "MARKETING")
    return {"count": result["count"], "channel_id": channel_id}


# --------------------------------------------------------------------------- create
def create(settings: Settings, tenant_id: str, user_id: str, *, message: Any,
           product_ids: list[str], when: str = "now", scheduled_at: str | None = None,
           now: datetime | None = None) -> dict[str, Any]:
    """Submit a promotion. Returns ``{"id", "state"}`` where state is what the owner sees next."""
    lock = plan_lock(settings, tenant_id)
    if lock:
        raise ServiceError(PLAN_MESSAGE.format(plan=lock), 403)
    text = clean_message(message)
    products = pick_products(settings, tenant_id, product_ids)
    schedule = None
    if when == "later":
        zone = broadcasts.tenant_zone(settings, tenant_id)
        schedule = broadcasts.parse_schedule(scheduled_at, zone, now)
        if schedule is None:
            raise ServiceError("Choose the day and time to send.", 400)
        schedule = broadcasts.check_schedule(schedule, zone, now)
    channel_id = _channel_for_templates(settings, tenant_id)
    template = _ensure_template(settings, tenant_id, user_id, channel_id, template_body(text, products))
    marker = {"message": text, "products": products, "when": "later" if schedule else "now",
              "scheduled_at": schedule.isoformat() if schedule else None, "state": "waiting",
              "kind": "text"}
    name = "Promotion: " + text.replace("\n", " ")[:80]
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "insert into public.broadcasts (tenant_id, channel_id, template_id, name, category, "
            "audience, variable_values, created_by) values (app.current_tenant_id(), %s, %s, %s, "
            "%s, %s, %s, %s) returning id",
            (template["channel_id"], template["id"], name, "MARKETING",
             Jsonb({MARKER: marker}), Jsonb({}), user_id))
        new_id = str(cursor.fetchone()[0])
        broadcasts._event(cursor, new_id, "created", user_id,  # noqa: SLF001
                          {"template": template["name"], "promotion": True})
    return advance(settings, tenant_id, user_id, new_id)


# --------------------------------------------------------------------------- advance
def _load(settings: Settings, tenant_id: str, broadcast_id: str) -> dict[str, Any] | None:
    try:
        row = broadcasts.get_broadcast(settings, tenant_id, broadcast_id)
    except ServiceError:
        return None
    return row if isinstance((row.get("audience") or {}).get(MARKER), dict) else None


def _set_state(settings: Settings, tenant_id: str, broadcast_id: str, **changes: Any) -> None:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute("select audience from public.broadcasts where id = %s "
                       "and tenant_id = app.current_tenant_id() for update", (broadcast_id,))
        found = cursor.fetchone()
        if found is None:
            return
        audience_json = dict(found[0] or {})
        marker = {**(audience_json.get(MARKER) or {}), **changes}
        audience_json[MARKER] = marker
        cursor.execute("update public.broadcasts set audience = %s, updated_at = now() "
                       "where id = %s and tenant_id = app.current_tenant_id()",
                       (Jsonb(audience_json), broadcast_id))


def _plain_reason(template: dict[str, Any]) -> str:
    reason = str(template.get("rejected_reason") or "").strip()
    return reason[:200] if reason else "WhatsApp did not say why"


def advance(settings: Settings, tenant_id: str, user_id: str | None, broadcast_id: str) -> dict[str, Any]:
    """Move one promotion forward if it can move. Never raises for a business reason: the state
    is stored on the promotion and shown in plain words. Returns ``{"id", "state", "detail"}``."""
    row = _load(settings, tenant_id, broadcast_id)
    if row is None:
        raise ServiceError("Promotion not found.", 404)
    marker = row["audience"][MARKER]
    result = {"id": broadcast_id, "state": marker.get("state", "waiting"), "detail": marker.get("detail")}
    if row["status"] != "draft":
        return {**result, "state": row["status"]}
    template = templates.get_template(settings, tenant_id, str(row["template_id"]))
    if template["status"] in ("rejected", "paused", "disabled"):
        detail = _plain_reason(template)
        _set_state(settings, tenant_id, broadcast_id, state="rejected", detail=detail)
        return {**result, "state": "rejected", "detail": detail}
    if not broadcasts.is_sendable(template):
        return {**result, "state": "waiting", "detail": None}
    lock = plan_lock(settings, tenant_id)
    if lock:
        _set_state(settings, tenant_id, broadcast_id, state="locked", detail=PLAN_MESSAGE.format(plan=lock))
        return {**result, "state": "locked", "detail": PLAN_MESSAGE.format(plan=lock)}
    zone = broadcasts.tenant_zone(settings, tenant_id)
    when = None
    if marker.get("scheduled_at"):
        planned = datetime.fromisoformat(marker["scheduled_at"])
        if planned > datetime.now(timezone.utc):    # a time that already passed sends now
            when = planned
    audience_now = broadcasts.preview(settings, tenant_id, broadcast_id)
    if audience_now["count"] < 1:
        _set_state(settings, tenant_id, broadcast_id, state="nobody",
                   detail="Nobody has agreed to receive offers yet.")
        return {**result, "state": "nobody", "detail": "Nobody has agreed to receive offers yet."}
    try:
        outcome = broadcasts.confirm(
            settings, tenant_id, user_id or str(row.get("created_by") or ""), broadcast_id,
            typed=f"SEND {audience_now['count']}", expected_count=audience_now["count"],
            expected_digest=audience_now["digest"], scheduled_at=when)
    except ServiceError as error:
        # Pipeline refusals (plan limit reached, another promotion still going, ...) are shown
        # as they are and retried the next time; the owner is never asked about templates.
        _set_state(settings, tenant_id, broadcast_id, state="held", detail=error.message)
        return {**result, "state": "held", "detail": error.message}
    _set_state(settings, tenant_id, broadcast_id, state=outcome["status"], count=outcome["count"], detail=None)
    return {**result, "state": outcome["status"], "detail": None, "count": outcome["count"]}


def advance_for_template(settings: Settings, tenant_id: str, template_id: str) -> int:
    """Called after Meta approved or rejected a template: advance the promotions waiting on it.
    Never raises (the webhook must be acknowledged whatever happens here)."""
    moved = 0
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(
                "select id, created_by from public.broadcasts where tenant_id = "
                "app.current_tenant_id() and template_id = %s and status = 'draft' "
                "and audience ? %s", (template_id, MARKER))
            waiting = [(str(r[0]), str(r[1]) if r[1] else None) for r in cursor.fetchall()]
        for broadcast_id, owner in waiting:
            advance(settings, tenant_id, owner, broadcast_id)
            moved += 1
    except Exception as error:  # noqa: BLE001
        logger.warning("promotion advance failed tenant=%s error=%s", tenant_id, type(error).__name__)
    return moved


def advance_waiting(settings: Settings, tenant_id: str, user_id: str | None) -> None:
    """Retry every unfinished draft promotion of this business (page view; never raises)."""
    try:
        for item in list_promotions(settings, tenant_id, advance_first=False):
            if item["raw_status"] == "draft" and item["state"] in ("waiting", "held"):
                advance(settings, tenant_id, user_id, item["id"])
    except Exception as error:  # noqa: BLE001
        logger.warning("promotion retry failed tenant=%s error=%s", tenant_id, type(error).__name__)


# --------------------------------------------------------------------------- read
def status_text(state: str, *, count: int | None = None, detail: str | None = None,
                scheduled: str | None = None) -> str:
    """The plain status the owner sees."""
    if state == "rejected":
        return f"Not approved by WhatsApp: {detail or 'no reason given'} - edit and try again"
    if state in ("sending", "paused"):
        return SENDING if state == "sending" else "Paused - Samma is looking into it"
    if state == "scheduled":
        return f"Scheduled for {scheduled}" if scheduled else "Scheduled"
    if state == "completed":
        return f"Sent to {count if count is not None else 0}"
    if state == "cancelled":
        return CANCELLED
    if state == "nobody":
        return detail or "Nobody has agreed to receive offers yet."
    if state == "locked":
        return detail or "Not available on your plan"
    if state == "held":
        return f"Waiting to start: {detail}" if detail else WAITING
    return WAITING


def list_promotions(settings: Settings, tenant_id: str, *, advance_first: bool = False,
                    user_id: str | None = None) -> list[dict[str, Any]]:
    if advance_first:
        advance_waiting(settings, tenant_id, user_id)
    listing = broadcasts.list_broadcasts(settings, tenant_id)
    zone = broadcasts.tenant_zone(settings, tenant_id) if listing["broadcasts"] else None
    items = []
    for row in listing["broadcasts"]:
        marker = (row.get("audience") or {}).get(MARKER)
        if not isinstance(marker, dict):
            continue
        raw = row["status"]
        state = marker.get("state", "waiting") if raw == "draft" else raw
        scheduled = (row["scheduled_at"].astimezone(zone).strftime("%d %b, %H:%M")
                     if row.get("scheduled_at") else None)
        count = row.get("recipient_count")
        if raw in ("completed", "sending", "paused"):
            try:
                count = broadcasts.report(settings, tenant_id, str(row["id"]))["sent"]
            except Exception:  # noqa: BLE001 - a status line never breaks the page
                count = row.get("recipient_count")
        items.append({
            "id": str(row["id"]), "message": marker.get("message", ""),
            "products": marker.get("products") or [], "raw_status": raw, "state": state,
            "status": status_text(state, count=count, detail=marker.get("detail"), scheduled=scheduled),
            "created_at": row.get("created_at"), "count": count,
            "editable": state == "rejected", "cancellable": raw == "draft" and state != "rejected",
        })
    return items


def cancel(settings: Settings, tenant_id: str, user_id: str, broadcast_id: str) -> None:
    """Stop a promotion that is still waiting for WhatsApp (nothing was sent)."""
    row = _load(settings, tenant_id, broadcast_id)
    if row is None:
        raise ServiceError("Promotion not found.", 404)
    if row["status"] != "draft":
        raise ServiceError("This promotion has already started. Samma can pause it for you.", 409)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute("update public.broadcasts set status = 'cancelled', cancelled_at = now(), "
                       "updated_at = now() where id = %s and tenant_id = app.current_tenant_id() "
                       "and status = 'draft'", (broadcast_id,))
        broadcasts._event(cursor, broadcast_id, "cancelled", user_id, {"promotion": True})  # noqa: SLF001
