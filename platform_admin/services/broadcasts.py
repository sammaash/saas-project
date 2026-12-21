"""WhatsApp broadcasts to opted-in customers (phases 2-4, migration 0056).

A broadcast sends ONE Meta-approved template from ONE of the tenant's numbers to every
customer of that number who opted in to the template's category. Owner decisions: only the
owner creates, confirms and controls broadcasts; the audience is limited to recorded
opt-ins (phase 1 lets customers opt in and out themselves); STOP opts out of everything.

Lifecycle::

    draft --confirm--> sending | scheduled --(due)--> sending --> completed
                 \\-------------- paused <-> sending / scheduled --------/
    any unfinished state --cancel--> cancelled

* **Audience** (``audience``): customers with an open-or-closed conversation on the
  broadcast's number whose LATEST consent for the category is ``opted_in`` and who have no
  latest ``opted_out`` in any category, optionally narrowed to customers who confirmed an
  order in the last N days. Counted with reasons for everyone left out.
* **Confirmation** (``confirm``): the owner types ``SEND <n>``. Inside one transaction the
  broadcast row is locked, the audience is recomputed and must equal the previewed one
  (count and digest), and the recipients are frozen (one row per customer: nobody can get
  the same broadcast twice).
* **Sending** (``send_next``): paced, one message at a time, by the background sender
  (``broadcast_pump``). Each claim locks the broadcast row, so several processes never
  exceed the per-minute pace or the rolling 24-hour limit per number. Consent and the
  template's Meta status are re-checked just before every send. An outcome that is unknown
  is never resent. Meta's rate-limit and spam signals pause the broadcast automatically.
* **Quiet hours**: nothing is sent between 21:00 and 08:00 in the tenant's timezone.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from psycopg.types.json import Jsonb

from saas import plans, usage
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import message_templates as templates
from . import product_images
from .validation import ServiceError

logger = logging.getLogger(__name__)

MAX_RECIPIENTS = 1000
MAX_TEST_SENDS = 5
SCHEDULE_MAX_DAYS = 30
QUIET_START_HOUR = 21  # no sends from 21:00 ...
QUIET_END_HOUR = 8     # ... until 08:00, tenant local time
DEFAULT_ZONE = "Africa/Nairobi"
#: A claim older than this whose send never reported back is marked unknown (never resent).
STUCK_CLAIM_MINUTES = 10
#: After this many attempts, a failure share above FAILURE_PAUSE_RATIO pauses the broadcast.
FAILURE_PAUSE_MIN_ATTEMPTS = 20
FAILURE_PAUSE_RATIO = 0.3

#: T1049: skip reason for recipients left over when the plan's 150% broadcast limit is reached.
PLAN_LIMIT_SKIP = "plan_limit"

UNFINISHED = ("scheduled", "sending", "paused")
STATUS_LABELS = {
    "draft": "Draft", "scheduled": "Scheduled", "sending": "Sending", "paused": "Paused",
    "completed": "Completed", "cancelled": "Cancelled",
}
SKIP_LABELS = {
    "no_opt_in": "No recorded opt-in for this kind of message",
    "opted_out": "Opted out",
    "no_order": "No confirmed order in the chosen period",
    "no_number": "No WhatsApp number on record",
    "template_unavailable": "The template is no longer approved by Meta",
    "cancelled": "Broadcast cancelled before sending",
    PLAN_LIMIT_SKIP: "Plan limit reached (150%): not sent",
}

#: Meta error codes (Cloud API) that mean "stop this broadcast now".
PAUSE_CODES = {
    "131048": "Meta limited this number for spam reports. Sending is paused.",
    "131031": "Meta locked this WhatsApp account. Sending is paused.",
    "368": "Meta temporarily blocked this account for policy reasons. Sending is paused.",
    "190": "The WhatsApp access token is no longer valid. Sending is paused.",
    "132000": "Meta rejected the template's variables. Sending is paused.",
    "132001": "Meta says the template does not exist in this language. Sending is paused.",
    "132005": "Meta says the filled-in template is too long. Sending is paused.",
    "132007": "Meta says the template breaks its content policy. Sending is paused.",
    "132012": "Meta rejected the template's variable format. Sending is paused.",
    "132015": "Meta paused this template for low quality. Sending is paused.",
    "132016": "Meta disabled this template. Sending is paused.",
}
#: Definite throughput rejections: the message was NOT sent, so it is safe to try later.
RETRY_LATER_CODES = ("130429", "131056")

_PHONE = re.compile(r"^\+?[1-9][0-9]{7,14}$")

_COLUMNS = (
    "id", "channel_id", "template_id", "name", "category", "audience", "variable_values",
    "status", "scheduled_at", "recipient_count", "test_send_count", "paused_reason",
    "created_by", "confirmed_by", "confirmed_at", "started_at", "completed_at",
    "cancelled_at", "last_send_at", "created_at", "updated_at",
)
_SELECT = "select " + ", ".join(_COLUMNS) + " from public.broadcasts"


@dataclass(frozen=True)
class Pacing:
    per_minute: int
    daily_limit: int


def pacing(settings: Settings) -> Pacing:
    return Pacing(per_minute=max(1, int(settings.broadcast_send_per_minute)),
                  daily_limit=max(1, int(settings.broadcast_daily_limit)))


def _row(values: Any) -> dict[str, Any] | None:
    return dict(zip(_COLUMNS, values, strict=True)) if values else None


def _schema_missing(error: Exception) -> bool:
    return getattr(error, "sqlstate", None) in ("42P01", "42883", "42703")


def _event(cursor: Any, broadcast_id: str, event: str, actor: str | None = None,
           detail: dict[str, Any] | None = None) -> None:
    cursor.execute(
        "insert into public.broadcast_events (tenant_id, broadcast_id, event, actor_user_id, "
        "detail) values (app.current_tenant_id(), %s, %s, %s, %s)",
        (broadcast_id, event, actor, Jsonb(detail or {})),
    )


def mask_number(value: Any) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    return f"•••• {digits[-4:]}" if len(digits) >= 4 else "••••"


def tenant_zone(settings: Settings, tenant_id: str) -> ZoneInfo:
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(
                "select timezone from public.tenant_settings "
                "where tenant_id = app.current_tenant_id()")
            row = cursor.fetchone()
        return ZoneInfo(str((row or [None])[0] or DEFAULT_ZONE))
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return ZoneInfo(DEFAULT_ZONE)
    except Exception as error:  # noqa: BLE001 - a missing settings table is not fatal here
        if _schema_missing(error):
            return ZoneInfo(DEFAULT_ZONE)
        raise


def in_quiet_hours(moment: datetime, zone: ZoneInfo) -> bool:
    hour = moment.astimezone(zone).hour
    return hour >= QUIET_START_HOUR or hour < QUIET_END_HOUR


# --------------------------------------------------------------------------- templates
def template_category(template: dict[str, Any]) -> str:
    return str(template.get("meta_category") or template["category"])


def template_variables(template: dict[str, Any]) -> list[str]:
    """The template's variable names, in the order the staff template send uses."""
    return templates.all_placeholders(template)


#: Reserved key of ``variable_values``: the picture chosen for this broadcast's image header.
HEADER_IMAGE_KEY = "__header_image_url"


def header_image_for(broadcast: dict[str, Any], template: dict[str, Any]) -> str | None:
    """The https image an image-header broadcast sends: the one chosen for it, else the template's
    example image. ``None`` for any other template."""
    if templates.header_format(template) != "IMAGE":
        return None
    spec = (broadcast.get("variable_values") or {}).get(HEADER_IMAGE_KEY)
    chosen = product_images.check_image_url(spec.get("value")) if isinstance(spec, dict) else None
    return chosen or product_images.check_image_url(template.get("header_image_url"))


def _send_extras(broadcast: dict[str, Any], template: dict[str, Any]) -> dict[str, Any]:
    image = header_image_for(broadcast, template)
    return {"header_image_url": image} if image else {}


def is_sendable(template: dict[str, Any]) -> bool:
    return (template.get("status") == "approved"
            and template.get("meta_status") in templates.SENDABLE_META
            and template_category(template) in ("UTILITY", "MARKETING"))


def sendable_templates(settings: Settings, tenant_id: str) -> list[dict[str, Any]]:
    listing = templates.list_templates(settings, tenant_id)
    return [t for t in listing["templates"] if is_sendable(t)]


def _clean_values(template: dict[str, Any], form: dict[str, Any]) -> dict[str, Any]:
    """Per-variable source: the customer's name (with a fallback) or one fixed text."""
    values: dict[str, Any] = {}
    for name in template_variables(template):
        source = str(form.get(f"source_{name}") or "fixed")
        if source == "customer_name":
            fallback = str(form.get(f"fallback_{name}") or "").strip()
            if not fallback:
                raise ServiceError(f"Give a fallback for {name} (used when a customer has no "
                                   "name on record), for example \"there\".", 400)
            if "\n" in fallback or len(fallback) > 60:
                raise ServiceError(f"The fallback for {name} must be one short line.", 400)
            values[name] = {"source": "customer_name", "fallback": fallback}
        else:
            value = str(form.get(f"value_{name}") or "").strip()
            if not value:
                raise ServiceError(f"Fill in {name}.", 400)
            if "\n" in value or len(value) > 1024:
                raise ServiceError(f"{name} must be a single line of at most 1024 characters.",
                                   400)
            values[name] = {"source": "fixed", "value": value}
    if templates.header_format(template) == "IMAGE":
        # The picture for this send (a link, e.g. a product's photo); blank = the example image.
        raw = str(form.get("header_image_url") or "").strip()
        if raw:
            image = product_images.validate_image_url(raw, "The header image")
            values[HEADER_IMAGE_KEY] = {"source": "fixed", "value": image}
    return values


def values_for(broadcast: dict[str, Any], template: dict[str, Any],
               customer_name: str | None) -> dict[str, str]:
    """The template parameters for one customer. Every variable must resolve."""
    config = broadcast.get("variable_values") or {}
    resolved: dict[str, str] = {}
    for name in template_variables(template):
        spec = config.get(name)
        if not isinstance(spec, dict):
            raise ServiceError(f"The broadcast has no value for {name}.", 409)
        if spec.get("source") == "customer_name":
            first = (customer_name or "").strip().split(" ")[0][:60]
            resolved[name] = first or str(spec.get("fallback") or "")
        else:
            resolved[name] = str(spec.get("value") or "")
        if not resolved[name]:
            raise ServiceError(f"The broadcast has no value for {name}.", 409)
    return resolved


def _clean_audience(form: dict[str, Any]) -> dict[str, Any]:
    raw = str(form.get("ordered_within_days") or "").strip()
    if not raw:
        return {}
    try:
        days = int(raw)
    except ValueError:
        raise ServiceError("The order period must be a number of days.", 400) from None
    if not 1 <= days <= 365:
        raise ServiceError("The order period must be between 1 and 365 days.", 400)
    return {"ordered_within_days": days}


# --------------------------------------------------------------------------- drafts
def list_broadcasts(settings: Settings, tenant_id: str) -> dict[str, Any]:
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            cursor.execute(_SELECT + " where tenant_id = app.current_tenant_id() "
                           "order by created_at desc limit 200")
            rows = [_row(r) for r in cursor.fetchall()]
    except Exception as error:  # noqa: BLE001
        if _schema_missing(error):
            return {"schema": False, "broadcasts": []}
        raise
    return {"schema": True, "broadcasts": rows}


def _get(cursor: Any, broadcast_id: str, *, lock: bool = False) -> dict[str, Any]:
    cursor.execute(_SELECT + " where id = %s and tenant_id = app.current_tenant_id()"
                   + (" for update" if lock else ""), (broadcast_id,))
    row = _row(cursor.fetchone())
    if row is None:
        raise ServiceError("Broadcast not found.", 404)
    return row


def get_broadcast(settings: Settings, tenant_id: str, broadcast_id: str) -> dict[str, Any]:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        row = _get(cursor, broadcast_id)
        cursor.execute(
            "select event, actor_user_id, detail, created_at from public.broadcast_events "
            "where broadcast_id = %s and tenant_id = app.current_tenant_id() order by id",
            (broadcast_id,))
        row["history"] = [dict(zip(("event", "actor_user_id", "detail", "created_at"), r,
                                   strict=True)) for r in cursor.fetchall()]
    return row


def save_draft(settings: Settings, tenant_id: str, user_id: str, form: dict[str, Any],
               broadcast_id: str | None = None) -> str:
    name = str(form.get("name") or "").strip()
    if not 1 <= len(name) <= 120:
        raise ServiceError("Give the broadcast a name (at most 120 characters).", 400)
    template_id = str(form.get("template_id") or "")
    if not template_id:
        raise ServiceError("Choose an approved template.", 400)
    template = templates.get_template(settings, tenant_id, template_id)
    if not is_sendable(template):
        raise ServiceError("Choose a template that Meta has approved (Utility or Marketing).",
                           409)
    values = _clean_values(template, form)
    audience = _clean_audience(form)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        if broadcast_id:
            current = _get(cursor, broadcast_id, lock=True)
            if current["status"] != "draft":
                raise ServiceError("Only a draft can be edited.", 409)
            cursor.execute(
                "update public.broadcasts set name = %s, template_id = %s, channel_id = %s, "
                "category = %s, audience = %s, variable_values = %s, updated_at = now() "
                "where id = %s and tenant_id = app.current_tenant_id()",
                (name, template_id, template["channel_id"], template_category(template),
                 Jsonb(audience), Jsonb(values), broadcast_id))
            _event(cursor, broadcast_id, "edited", user_id)
            return broadcast_id
        cursor.execute(
            "insert into public.broadcasts (tenant_id, channel_id, template_id, name, category, "
            "audience, variable_values, created_by) values (app.current_tenant_id(), %s, %s, %s, "
            "%s, %s, %s, %s) returning id",
            (template["channel_id"], template_id, name, template_category(template),
             Jsonb(audience), Jsonb(values), user_id))
        new_id = str(cursor.fetchone()[0])
        _event(cursor, new_id, "created", user_id, {"template": template["name"]})
    return new_id


# --------------------------------------------------------------------------- audience
_AUDIENCE_SQL = """
with latest as (
  select distinct on (c.customer_id, c.category) c.customer_id, c.category, c.status
    from public.customer_messaging_consents c
   where c.tenant_id = app.current_tenant_id()
   order by c.customer_id, c.category, c.recorded_at desc, (c.status = 'opted_out') desc, c.id
), people as (
  select distinct cu.id, cu.name, cu.wa_id
    from public.customers cu
    join public.conversations cv
      on cv.customer_id = cu.id and cv.tenant_id = cu.tenant_id and cv.channel_id = %(channel)s
   where cu.tenant_id = app.current_tenant_id()
)
select p.id, p.name, p.wa_id,
       exists (select 1 from latest l where l.customer_id = p.id and l.status = 'opted_out')
         as opted_out,
       exists (select 1 from latest l where l.customer_id = p.id and l.category = %(category)s
               and l.status = 'opted_in') as opted_in,
       (%(days)s::int is null or exists (
          select 1 from public.orders o
           where o.tenant_id = app.current_tenant_id() and o.whatsapp_wa_id = p.wa_id
             and o.confirmed_at is not null
             and o.confirmed_at > now() - make_interval(days => %(days)s::int))) as ordered
  from people p
 order by p.id
"""


def _audience(cursor: Any, broadcast: dict[str, Any]) -> dict[str, Any]:
    days = (broadcast.get("audience") or {}).get("ordered_within_days")
    cursor.execute(_AUDIENCE_SQL, {"channel": str(broadcast["channel_id"]),
                                   "category": broadcast["category"], "days": days})
    eligible: list[dict[str, Any]] = []
    excluded = {"opted_out": 0, "no_opt_in": 0, "no_order": 0, "no_number": 0}
    for customer_id, name, wa_id, opted_out, opted_in, ordered in cursor.fetchall():
        if opted_out:
            excluded["opted_out"] += 1
        elif not opted_in:
            excluded["no_opt_in"] += 1
        elif not ordered:
            excluded["no_order"] += 1
        elif not wa_id:
            excluded["no_number"] += 1
        else:
            eligible.append({"customer_id": str(customer_id), "name": name, "wa_id": wa_id})
    digest = hashlib.sha256(
        "\n".join(e["customer_id"] for e in eligible).encode()).hexdigest()
    return {"eligible": eligible, "count": len(eligible), "excluded": excluded,
            "digest": digest}


def audience_for(settings: Settings, tenant_id: str, channel_id: str,
                 category: str = "MARKETING") -> dict[str, Any]:
    """Who a ``category`` broadcast from ``channel_id`` would reach right now (read-only): the
    same rules and SQL as a real broadcast, for a screen that has no broadcast yet (T1061)."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        return _audience(cursor, {"channel_id": channel_id, "category": category, "audience": {}})


def preview(settings: Settings, tenant_id: str, broadcast_id: str) -> dict[str, Any]:
    """Who would receive the broadcast now, who is left out and why, and sample messages.

    Read-only. ``confirm`` recomputes the audience and refuses if it changed since.
    """
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        broadcast = _get(cursor, broadcast_id)
        audience = _audience(cursor, broadcast)
    template = templates.get_template(settings, tenant_id, str(broadcast["template_id"]))
    samples = []
    for person in audience["eligible"][:3]:
        try:
            values = values_for(broadcast, template, person["name"])
        except ServiceError as error:
            samples.append({"to": mask_number(person["wa_id"]), "error": error.message})
            continue
        rendered = templates.render_preview(template, values)
        samples.append({"to": mask_number(person["wa_id"]), "name": person["name"],
                        "text": "\n".join(p for p in (rendered["header"], rendered["body"],
                                                      rendered["footer"]) if p),
                        "image_url": header_image_for(broadcast, template) or "",
                        "cards": rendered["cards"]})
    return {**audience, "samples": samples, "template": template,
            "too_many": audience["count"] > MAX_RECIPIENTS,
            "sendable": is_sendable(template)}


# --------------------------------------------------------------------------- test send
def test_send(settings: Settings, tenant_id: str, user_id: str, broadcast_id: str,
              phone: str, send: Callable[..., str]) -> str:
    """Send the template once to a number the owner types (their own phone)."""
    number = re.sub(r"[\s()-]", "", str(phone or ""))
    if not _PHONE.fullmatch(number):
        raise ServiceError("Enter your WhatsApp number in international format: a plus sign, "
                           "the country code, then the number.", 400)
    if not settings.whatsapp_send_enabled:
        raise ServiceError("Sending is disabled in this environment.", 503)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        broadcast = _get(cursor, broadcast_id, lock=True)
        if broadcast["status"] != "draft":
            raise ServiceError("Test sends are for drafts.", 409)
        if broadcast["test_send_count"] >= MAX_TEST_SENDS:
            raise ServiceError(f"At most {MAX_TEST_SENDS} test sends per broadcast.", 409)
        cursor.execute("update public.broadcasts set test_send_count = test_send_count + 1, "
                       "updated_at = now() where id = %s and tenant_id = app.current_tenant_id()",
                       (broadcast_id,))
    template = templates.get_template(settings, tenant_id, str(broadcast["template_id"]))
    if not is_sendable(template):
        raise ServiceError("The template is no longer approved by Meta.", 409)
    channel = _channel(settings, tenant_id, str(broadcast["channel_id"]))
    values = values_for(broadcast, template, "Test")
    detail = {"to": mask_number(number)}
    try:
        wamid = send(phone_number_id=str(channel["phone_number_id"]),
                     credentials_ref=channel.get("credentials_ref"), recipient=number.lstrip("+"),
                     template=template, values=values, **_send_extras(broadcast, template))
        detail["result"] = "sent"
    except Exception as error:  # noqa: BLE001 - recorded, then reported to the owner
        detail.update(result="failed", error=str(getattr(error, "provider_code", "") or
                                                 type(error).__name__)[:100])
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            _event(cursor, broadcast_id, "test_send", user_id, detail)
        raise ServiceError("The test message could not be sent: "
                           + str(getattr(error, "provider_message", None)
                                 or getattr(error, "message", None) or type(error).__name__)[:200],
                           502) from error
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        _event(cursor, broadcast_id, "test_send", user_id, detail)
    return wamid


def _channel(settings: Settings, tenant_id: str, channel_id: str) -> dict[str, Any]:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select id, phone_number_id, credentials_ref, status from public.tenant_channels "
            "where id = %s and tenant_id = app.current_tenant_id()", (channel_id,))
        row = cursor.fetchone()
    if row is None:
        raise ServiceError("The broadcast's WhatsApp number no longer exists.", 409)
    return dict(zip(("id", "phone_number_id", "credentials_ref", "status"), row, strict=True))


# --------------------------------------------------------------------------- confirm
def parse_schedule(raw: str | None, zone: ZoneInfo, now: datetime | None = None) -> datetime | None:
    """A local 'YYYY-MM-DDTHH:MM' -> aware UTC instant; None means send now."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        local = datetime.strptime(text, "%Y-%m-%dT%H:%M").replace(tzinfo=zone)
    except ValueError:
        raise ServiceError("Choose a valid date and time.", 400) from None
    return check_schedule(local, zone, now)


def check_schedule(when: datetime, zone: ZoneInfo, now: datetime | None = None) -> datetime:
    """The schedule rule: in the future, at most SCHEDULE_MAX_DAYS ahead, outside quiet hours."""
    if when.tzinfo is None:
        raise ServiceError("Choose a valid date and time.", 400)
    now = now or datetime.now(timezone.utc)
    if when <= now + timedelta(minutes=1):
        raise ServiceError("Choose a time in the future.", 400)
    if when > now + timedelta(days=SCHEDULE_MAX_DAYS):
        raise ServiceError(f"Schedule at most {SCHEDULE_MAX_DAYS} days ahead.", 400)
    if in_quiet_hours(when, zone):
        raise ServiceError("Choose a time between 08:00 and 21:00 (no messages at night).", 400)
    return when.astimezone(timezone.utc)


def confirm(settings: Settings, tenant_id: str, user_id: str, broadcast_id: str, *,
            typed: str, expected_count: Any, expected_digest: str,
            scheduled_at: datetime | None) -> dict[str, Any]:
    """Freeze the previewed audience and start (or schedule) the broadcast."""
    try:
        count = int(expected_count)
    except (TypeError, ValueError):
        raise ServiceError("Preview the audience first.", 400) from None
    if (typed or "").strip() != f"SEND {count}":
        raise ServiceError(f'Type "SEND {count}" exactly to confirm.', 400)
    if scheduled_at is not None:
        # Enforced here too, whatever the caller parsed (review broadcasts-core R1).
        scheduled_at = check_schedule(scheduled_at, tenant_zone(settings, tenant_id))
    template = None
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            broadcast = _get(cursor, broadcast_id, lock=True)
            if broadcast["status"] != "draft":
                raise ServiceError("This broadcast was already confirmed or cancelled.", 409)
            # T1049: at or over 150% of the monthly broadcast limit nothing new starts or is
            # scheduled. Enforcement-gated and fail-open (see usage.broadcast_stopped_in).
            if usage.broadcast_stopped_in(cursor).paused:
                raise ServiceError(usage.BROADCAST_STOP_MESSAGE + ". " + "Ask Samma about "
                                   "upgrading.", 409)
            template = templates.get_template(settings, tenant_id, str(broadcast["template_id"]))
            if not is_sendable(template):
                raise ServiceError("The template is no longer approved by Meta.", 409)
            if template_category(template) != broadcast["category"]:
                raise ServiceError("Meta changed the template's category. Edit the broadcast "
                                   "and preview again.", 409)
            audience = _audience(cursor, broadcast)
            if audience["count"] != count or audience["digest"] != expected_digest:
                raise ServiceError("The audience changed since your preview (someone opted in "
                                   "or out). Preview again.", 409)
            if count < 1:
                raise ServiceError("Nobody is eligible to receive this broadcast.", 409)
            if count > MAX_RECIPIENTS:
                raise ServiceError(f"A broadcast can go to at most {MAX_RECIPIENTS} customers.",
                                   409)
            for person in audience["eligible"]:
                cursor.execute(
                    "insert into public.broadcast_recipients (tenant_id, broadcast_id, "
                    "customer_id) values (app.current_tenant_id(), %s, %s)",
                    (broadcast_id, person["customer_id"]))
            status = "scheduled" if scheduled_at else "sending"
            cursor.execute(
                "update public.broadcasts set status = %s, scheduled_at = %s, "
                "recipient_count = %s, confirmed_by = %s, confirmed_at = now(), "
                "started_at = case when %s = 'sending' then now() end, updated_at = now() "
                "where id = %s and tenant_id = app.current_tenant_id()",
                (status, scheduled_at, count, user_id, status, broadcast_id))
            _event(cursor, broadcast_id, "confirmed", user_id,
                   {"count": count, "digest": expected_digest,
                    "excluded": audience["excluded"],
                    "scheduled_at": scheduled_at.isoformat() if scheduled_at else None})
    except ServiceError:
        raise
    except Exception as error:  # noqa: BLE001
        if getattr(error, "sqlstate", None) == "23505":
            raise ServiceError("Another broadcast on this WhatsApp number is still scheduled, "
                               "sending or paused. Finish or cancel it first.", 409) from error
        raise
    return {"status": status, "count": count}


# --------------------------------------------------------------------------- controls
def _owner_action(fn):
    """Owner controls lock the broadcast row; a send in progress holds it for a moment."""
    import functools  # noqa: PLC0415

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ServiceError:
            raise
        except Exception as error:  # noqa: BLE001
            from saas import db_errors  # noqa: PLC0415
            if db_errors.is_lock_timeout(error):
                raise ServiceError("A message is being sent right now. Try again in a few "
                                   "seconds.", 409) from error
            raise
    return wrapper


@_owner_action
def pause(settings: Settings, tenant_id: str, user_id: str | None, broadcast_id: str,
          reason: str = "Paused by the owner.") -> None:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        broadcast = _get(cursor, broadcast_id, lock=True)
        if broadcast["status"] not in ("sending", "scheduled"):
            raise ServiceError("Only a scheduled or sending broadcast can be paused.", 409)
        _pause(cursor, broadcast_id, reason, user_id)


def _pause(cursor: Any, broadcast_id: str, reason: str, actor: str | None) -> None:
    cursor.execute(
        "update public.broadcasts set status = 'paused', paused_reason = %s, updated_at = now() "
        "where id = %s and tenant_id = app.current_tenant_id() "
        "and status in ('sending', 'scheduled')", (reason[:500], broadcast_id))
    if cursor.rowcount:
        _event(cursor, broadcast_id, "paused" if actor else "auto_paused", actor,
               {"reason": reason[:500]})


@_owner_action
def resume(settings: Settings, tenant_id: str, user_id: str, broadcast_id: str) -> str:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        broadcast = _get(cursor, broadcast_id, lock=True)
        if broadcast["status"] != "paused":
            raise ServiceError("Only a paused broadcast can be resumed.", 409)
        future = broadcast["scheduled_at"] and broadcast["scheduled_at"] > datetime.now(
            timezone.utc) and broadcast["started_at"] is None
        status = "scheduled" if future else "sending"
        cursor.execute(
            "update public.broadcasts set status = %s, paused_reason = null, "
            "started_at = coalesce(started_at, case when %s = 'sending' then now() end), "
            "updated_at = now() where id = %s and tenant_id = app.current_tenant_id()",
            (status, status, broadcast_id))
        _event(cursor, broadcast_id, "resumed", user_id, {"status": status})
    return status


@_owner_action
def cancel(settings: Settings, tenant_id: str, user_id: str, broadcast_id: str) -> int:
    """Stop for good. Messages already sent stay sent; the rest are marked skipped."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        broadcast = _get(cursor, broadcast_id, lock=True)
        if broadcast["status"] in ("completed", "cancelled"):
            raise ServiceError("This broadcast has already finished.", 409)
        cursor.execute(
            "update public.broadcast_recipients set status = 'skipped', skip_reason = 'cancelled', "
            "updated_at = now() where broadcast_id = %s and tenant_id = app.current_tenant_id() "
            "and status = 'queued'", (broadcast_id,))
        skipped = cursor.rowcount
        cursor.execute(
            "update public.broadcasts set status = 'cancelled', cancelled_at = now(), "
            "updated_at = now() where id = %s and tenant_id = app.current_tenant_id()",
            (broadcast_id,))
        _event(cursor, broadcast_id, "cancelled", user_id, {"not_sent": skipped})
    return skipped


# --------------------------------------------------------------------------- reports
def report(settings: Settings, tenant_id: str, broadcast_id: str) -> dict[str, Any]:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        broadcast = _get(cursor, broadcast_id)
        cursor.execute(
            "select r.status, count(*) from public.broadcast_recipients r "
            "where r.broadcast_id = %s and r.tenant_id = app.current_tenant_id() "
            "group by r.status", (broadcast_id,))
        by_status = {status: n for status, n in cursor.fetchall()}
        cursor.execute(
            "select coalesce(m.delivery_status, 'sent'), count(*) "
            "from public.broadcast_recipients r join public.messages m "
            "  on m.id = r.message_id and m.tenant_id = r.tenant_id "
            "where r.broadcast_id = %s and r.tenant_id = app.current_tenant_id() "
            "and r.status = 'sent' group by 1", (broadcast_id,))
        delivery = {status: n for status, n in cursor.fetchall()}
        cursor.execute(
            "select count(distinct r.customer_id) from public.broadcast_recipients r "
            "join public.messages sent on sent.id = r.message_id and sent.tenant_id = r.tenant_id "
            "join public.messages m on m.conversation_id = sent.conversation_id "
            "  and m.tenant_id = r.tenant_id "
            "where r.broadcast_id = %s and r.tenant_id = app.current_tenant_id() "
            "and r.status = 'sent' and m.direction = 'inbound' "
            "and (m.payload ->> 'imported_from') is distinct from 'history' "
            "and m.created_at > r.sent_at and m.created_at < r.sent_at + interval '7 days'",
            (broadcast_id,))
        replied = cursor.fetchone()[0]
        cursor.execute(
            "select count(distinct r.customer_id) from public.broadcast_recipients r "
            "join public.customer_messaging_consents c on c.customer_id = r.customer_id "
            "  and c.tenant_id = r.tenant_id "
            "where r.broadcast_id = %s and r.tenant_id = app.current_tenant_id() "
            "and r.status = 'sent' and c.status = 'opted_out' and c.recorded_at > r.sent_at",
            (broadcast_id,))
        opted_out = cursor.fetchone()[0]
        cursor.execute(
            "select count(*) from public.broadcast_recipients r where r.broadcast_id = %s "
            "and r.tenant_id = app.current_tenant_id() and r.skip_reason = %s",
            (broadcast_id, PLAN_LIMIT_SKIP))
        plan_limit_skipped = int(cursor.fetchone()[0])
        cursor.execute(
            "select cu.name, cu.wa_id, r.status, r.skip_reason, r.error_code, r.error_message, "
            "       r.sent_at, m.delivery_status, m.error_code "
            "from public.broadcast_recipients r "
            "join public.customers cu on cu.id = r.customer_id and cu.tenant_id = r.tenant_id "
            "left join public.messages m on m.id = r.message_id and m.tenant_id = r.tenant_id "
            "where r.broadcast_id = %s and r.tenant_id = app.current_tenant_id() "
            "order by r.created_at, r.id limit 500", (broadcast_id,))
        rows = [{"name": name, "to": mask_number(wa_id), "status": status,
                 "skip_reason": SKIP_LABELS.get(skip or "", skip), "error": error_code or
                 delivery_error, "error_message": error_message, "sent_at": sent_at,
                 "delivery": delivery_status}
                for (name, wa_id, status, skip, error_code, error_message, sent_at,
                     delivery_status, delivery_error) in cursor.fetchall()]
    sent = by_status.get("sent", 0)
    delivered = delivery.get("delivered", 0) + delivery.get("read", 0)
    return {
        "broadcast": broadcast,
        "total": sum(by_status.values()),
        "queued": by_status.get("queued", 0) + by_status.get("sending", 0),
        "sent": sent,
        "delivered": delivered,
        "read": delivery.get("read", 0),
        "failed": by_status.get("failed", 0) + delivery.get("failed", 0),
        "unknown": by_status.get("unknown", 0),
        "skipped": by_status.get("skipped", 0),
        "plan_limit_skipped": plan_limit_skipped,
        "replied": replied,
        "opted_out_after": opted_out,
        "rows": rows,
    }


# --------------------------------------------------------------------------- sender
@dataclass
class SendResult:
    broadcast_id: str | None
    outcome: str  # sent | failed | unknown | skipped | waiting | quiet | idle | paused | completed
    detail: str | None = None


def _start_due(cursor: Any) -> None:
    cursor.execute(
        "update public.broadcasts set status = 'sending', started_at = coalesce(started_at, now()), "
        "updated_at = now() where tenant_id = app.current_tenant_id() and status = 'scheduled' "
        "and scheduled_at <= now() returning id")
    for (broadcast_id,) in cursor.fetchall():
        _event(cursor, str(broadcast_id), "started")


def _expire_stuck(cursor: Any) -> None:
    cursor.execute(
        "update public.broadcast_recipients set status = 'unknown', "
        "error_code = coalesce(error_code, 'claim_expired'), "
        "error_message = coalesce(error_message, 'The send did not report back; never resent.'), "
        "updated_at = now() where tenant_id = app.current_tenant_id() and status = 'sending' "
        "and attempted_at < now() - make_interval(mins => %s)", (STUCK_CLAIM_MINUTES,))


def _finish_if_done(cursor: Any, broadcast_id: str) -> bool:
    cursor.execute(
        "update public.broadcasts set status = 'completed', completed_at = now(), "
        "updated_at = now() where id = %s and tenant_id = app.current_tenant_id() "
        "and status = 'sending' and not exists (select 1 from public.broadcast_recipients r "
        "where r.broadcast_id = %s and r.tenant_id = app.current_tenant_id() "
        "and r.status in ('queued', 'sending'))", (broadcast_id, broadcast_id))
    if cursor.rowcount:
        _event(cursor, broadcast_id, "completed")
        return True
    return False


def _stop_for_plan_limit(cursor: Any, broadcast_id: str) -> None:
    """Skip every queued recipient (``plan_limit``) and finish with the stop reason. Recipients
    already sent are untouched; claims still in flight settle on their own. No new status: the
    existing ``completed`` carries the reason in ``paused_reason``."""
    cursor.execute(
        "update public.broadcast_recipients set status = 'skipped', skip_reason = %s, "
        "updated_at = now() where broadcast_id = %s and tenant_id = app.current_tenant_id() "
        "and status = 'queued'", (PLAN_LIMIT_SKIP, broadcast_id))
    skipped = cursor.rowcount
    cursor.execute(
        "update public.broadcasts set paused_reason = %s, updated_at = now() where id = %s "
        "and tenant_id = app.current_tenant_id() and status = 'sending'",
        (usage.BROADCAST_STOP_MESSAGE, broadcast_id))
    if skipped:
        _event(cursor, broadcast_id, "plan_limit_stop", None, {"skipped": skipped})
    _finish_if_done(cursor, broadcast_id)


def _claim(cursor: Any, broadcast: dict[str, Any], limits: Pacing) -> dict[str, Any] | None:
    """Claim the next recipient under the broadcast row lock, within the pace and limit."""
    # (review broadcasts-core R2) The per-minute pace counts PROVIDER CALLS: every call creates
    # its own outbound messages row tagged with the broadcast (a retry creates another), plus
    # claims still in flight (which may not have their row yet; counting both is conservative).
    # The 24-hour limit counts distinct customers, as Meta's messaging limit does.
    channel_id = str(broadcast["channel_id"])
    cursor.execute(
        "select (select count(*) from public.messages m "
        "         where m.tenant_id = app.current_tenant_id() and m.channel_id = %s "
        "           and m.received_at > now() - interval '1 minute' "
        "           and m.direction = 'outbound' and m.payload ? 'broadcast_id') "
        "     + (select count(*) from public.broadcast_recipients r join public.broadcasts b "
        "          on b.id = r.broadcast_id and b.tenant_id = r.tenant_id "
        "         where r.tenant_id = app.current_tenant_id() and b.channel_id = %s "
        "           and r.status = 'sending'), "
        "       (select count(distinct r.customer_id) from public.broadcast_recipients r "
        "          join public.broadcasts b on b.id = r.broadcast_id and b.tenant_id = r.tenant_id "
        "         where r.tenant_id = app.current_tenant_id() and b.channel_id = %s "
        "           and r.attempted_at > now() - interval '24 hours')",
        (channel_id, channel_id, channel_id))
    last_minute, last_day = cursor.fetchone()
    if last_minute >= limits.per_minute:
        return {"wait": "pace"}
    if last_day >= limits.daily_limit:
        return {"wait": "daily_limit"}
    cursor.execute(
        "select r.id, r.customer_id, cu.name, cu.wa_id, r.error_code "
        "from public.broadcast_recipients r "
        "join public.customers cu on cu.id = r.customer_id and cu.tenant_id = r.tenant_id "
        "where r.broadcast_id = %s and r.tenant_id = app.current_tenant_id() "
        "and r.status = 'queued' order by r.created_at, r.id limit 1 for update of r skip locked",
        (str(broadcast["id"]),))
    row = cursor.fetchone()
    if row is None:
        return None
    recipient_id, customer_id, name, wa_id, previous_error = row
    cursor.execute(
        "update public.broadcast_recipients set status = 'sending', attempted_at = now(), "
        "updated_at = now() where id = %s and tenant_id = app.current_tenant_id()",
        (recipient_id,))
    cursor.execute("update public.broadcasts set last_send_at = now(), updated_at = now() "
                   "where id = %s and tenant_id = app.current_tenant_id()", (str(broadcast["id"]),))
    return {"id": str(recipient_id), "customer_id": str(customer_id), "name": name,
            "wa_id": wa_id, "retried": previous_error in RETRY_LATER_CODES}


def _settle(settings: Settings, tenant_id: str, recipient_id: str, *, status: str,
            skip_reason: str | None = None, message_id: str | None = None,
            wamid: str | None = None, error_code: str | None = None,
            error_message: str | None = None) -> None:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "update public.broadcast_recipients set status = %s, skip_reason = %s, "
            "message_id = coalesce(%s::uuid, message_id), provider_message_id = %s, "
            "error_code = %s, error_message = %s, "
            "sent_at = case when %s = 'sent' then now() end, "
            "updated_at = now() where id = %s and tenant_id = app.current_tenant_id() "
            "and status = 'sending'",
            (status, skip_reason, message_id, wamid, (error_code or None) and error_code[:100],
             (error_message or None) and error_message[:500], status, recipient_id))
        if status == "sent" and cursor.rowcount == 1:
            # One broadcast recipient reached: counted once (the recipient id is the key).
            usage.record_in_safely(cursor, usage.BROADCAST_RECIPIENTS, f"broadcast:{recipient_id}")


def send_next(settings: Settings, tenant_id: str, *, send_template: Callable[..., str],
              dispatch: Callable[..., Any], now: datetime | None = None) -> SendResult:
    """Send at most ONE broadcast message for this tenant, if pace and hours allow.

    ``send_template`` performs the Meta call (whatsapp.send_template signature) and
    ``dispatch`` is ``outbound_dispatch.dispatch_reply``; both injected for tests.
    """
    from . import customers  # noqa: PLC0415

    now = now or datetime.now(timezone.utc)
    limits = pacing(settings)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        _start_due(cursor)
        _expire_stuck(cursor)
        cursor.execute(_SELECT + " where tenant_id = app.current_tenant_id() and status = 'sending' "
                       "order by started_at, id limit 1")
        broadcast = _row(cursor.fetchone())
    if broadcast is None:
        return SendResult(None, "idle")
    broadcast_id = str(broadcast["id"])
    if in_quiet_hours(now, tenant_zone(settings, tenant_id)):
        return SendResult(broadcast_id, "quiet")
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute("select 1 from public.broadcasts where id = %s and tenant_id = "
                       "app.current_tenant_id() for update skip locked", (broadcast_id,))
        if cursor.fetchone() is None:  # another sender is sending (or the owner is acting)
            return SendResult(broadcast_id, "waiting", "busy")
        locked = _get(cursor, broadcast_id, lock=True)
        if locked["status"] != "sending":
            return SendResult(broadcast_id, "idle")
        if _finish_if_done(cursor, broadcast_id):
            return SendResult(broadcast_id, "completed")
        if _failure_ratio_exceeded(cursor, broadcast_id):
            _pause(cursor, broadcast_id, "Too many messages failed. Check the report, then "
                   "resume or cancel.", None)
            return SendResult(broadcast_id, "paused", "failure_ratio")
        # T1049: at or over 150% of the monthly broadcast limit, make NO further send: every
        # recipient still queued is skipped for good and the broadcast finishes with the reason.
        # Checked before claiming. Extra AI replies do not raise it; bookings never reach here.
        if usage.broadcast_stopped_in(cursor).paused:
            _stop_for_plan_limit(cursor, broadcast_id)
            return SendResult(broadcast_id, "paused", PLAN_LIMIT_SKIP)
        claim = _claim(cursor, locked, limits)
    if claim is None:
        return SendResult(broadcast_id, "idle")
    if "wait" in claim:
        return SendResult(broadcast_id, "waiting", claim["wait"])
    recipient_id = claim["id"]

    # Re-check everything that can change after confirmation, just before the send. The plan is
    # one of them: a downgrade skips (and logs) every queued recipient, nothing is sent.
    if not plans.worker_allows(tenant_id, plans.BROADCASTS, settings.app_database_url,
                               what="broadcast message"):
        _settle(settings, tenant_id, recipient_id, status="skipped",
                skip_reason=plans.SKIP_REASON)
        return SendResult(broadcast_id, "skipped", plans.SKIP_REASON)
    template = templates.get_template(settings, tenant_id, str(broadcast["template_id"]))
    if not is_sendable(template):
        _settle(settings, tenant_id, recipient_id, status="skipped",
                skip_reason="template_unavailable")
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            _pause(cursor, broadcast_id, "The template is no longer approved by Meta. "
                   "Sending is paused.", None)
        return SendResult(broadcast_id, "paused", "template_unavailable")
    consent = templates.consent_state(settings, tenant_id, claim["customer_id"])
    blocker = templates.send_blocker(template, conversation_channel_id=str(broadcast["channel_id"]),
                                     consent=consent)
    if blocker:
        reason = "opted_out" if "opted_out" in consent.values() else "no_opt_in"
        _settle(settings, tenant_id, recipient_id, status="skipped", skip_reason=reason)
        return SendResult(broadcast_id, "skipped", reason)
    if not claim["wa_id"]:
        _settle(settings, tenant_id, recipient_id, status="skipped", skip_reason="no_number")
        return SendResult(broadcast_id, "skipped", "no_number")
    # (review broadcasts-core R2) The owner's pause / cancel must win over a claim that has not
    # been sent yet. From here until the outcome is settled the sender holds a SHARE lock on the
    # broadcast row and re-checks its status under it; pause / cancel / resume take the row FOR
    # UPDATE, so they wait for an in-flight send (or report "try again") and can never be
    # overtaken by it. Another sender meanwhile reports "busy" instead of waiting (below).
    with tenant_transaction(tenant_id, settings.app_database_url) as guard:
        guard.execute("select status from public.broadcasts where id = %s "
                      "and tenant_id = app.current_tenant_id() for share", (broadcast_id,))
        current = guard.fetchone()[0]
        if current == "paused":
            _settle(settings, tenant_id, recipient_id, status="queued")
            return SendResult(broadcast_id, "paused", "owner")
        if current != "sending":
            _settle(settings, tenant_id, recipient_id, status="skipped", skip_reason="cancelled")
            return SendResult(broadcast_id, "skipped", "cancelled")
        try:
            values = values_for(broadcast, template, claim["name"])
            channel = _channel(settings, tenant_id, str(broadcast["channel_id"]))
            conversation = customers.get_or_create_conversation(
                settings, tenant_id, claim["customer_id"], str(broadcast["channel_id"]))
            preview_text = templates.render_preview(template, values)
            body = templates.plain_text(preview_text)
            row = customers.save_message(
                settings, tenant_id, str(broadcast["channel_id"]), str(conversation["id"]),
                direction="outbound", sender_type="system", message_type="template",
                body_text=body,
                payload={"broadcast_id": broadcast_id, "template": {
                    "id": str(template["id"]), "name": template["name"],
                    "language": template["language"], "values": values}},
            )
        except Exception as error:  # noqa: BLE001 - nothing was sent: a definite failure
            logger.error("Broadcast send preparation failed tenant=%s broadcast=%s error=%s",
                         tenant_id, broadcast_id, type(error).__name__)
            _settle(settings, tenant_id, recipient_id, status="failed",
                    error_code="prepare_failed", error_message=type(error).__name__)
            return SendResult(broadcast_id, "failed", "prepare_failed")
        message_id = str(row["id"])
        try:
            # sender_type 'staff': the owner confirmed this send, so it goes whatever the
            # conversation's AI mode (like a staff template send), but it does NOT take the
            # conversation over. The boundary still locks the conversation row.
            outcome = dispatch(
                settings, tenant_id=tenant_id, conversation_id=str(conversation["id"]),
                message_row_id=message_id, sender_type="staff",
                send=lambda: send_template(
                    settings, phone_number_id=str(channel["phone_number_id"]), tenant_id=tenant_id,
                    credentials_ref=channel.get("credentials_ref"), recipient=claim["wa_id"],
                    template=template, values=values, **_send_extras(broadcast, template)),
            )
        except Exception as error:  # noqa: BLE001 - outcome unknown: never resend
            wamid = getattr(error, "sent_wamid", None)
            _settle(settings, tenant_id, recipient_id, status="sent" if wamid else "unknown",
                    message_id=message_id, wamid=wamid,
                    error_code=None if wamid else "dispatch_error",
                    error_message=None if wamid else type(error).__name__)
            return SendResult(broadcast_id, "sent" if wamid else "unknown")
        if outcome.kind == "sent":
            _settle(settings, tenant_id, recipient_id, status="sent", message_id=message_id,
                    wamid=outcome.wamid)
            return SendResult(broadcast_id, "sent")
        code = str(outcome.error_code or "")
        if outcome.kind == "failed" and code in RETRY_LATER_CODES and not claim["retried"]:
            # Definite throughput rejection: not sent. Put it back (once) and slow down. The row
            # keeps its attempt time, so the rejected attempt still counts toward the pace.
            _settle(settings, tenant_id, recipient_id, status="queued", message_id=message_id,
                    error_code=code, error_message=outcome.error_message)
            return SendResult(broadcast_id, "waiting", code)
        _settle(settings, tenant_id, recipient_id,
                status="failed" if outcome.kind == "failed" else "unknown",
                message_id=message_id, error_code=code or outcome.kind,
                error_message=outcome.error_message)
        if code not in PAUSE_CODES:
            return SendResult(broadcast_id, outcome.kind if outcome.kind in ("failed", "unknown")
                              else "failed", code or None)

    # A pause code: pause in a fresh transaction once the SHARE lock is released.
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        _pause(cursor, broadcast_id, PAUSE_CODES[code], None)
    return SendResult(broadcast_id, "paused", code)

def _failure_ratio_exceeded(cursor: Any, broadcast_id: str) -> bool:
    cursor.execute(
        "select count(*) filter (where r.status in ('sent', 'failed', 'unknown')), "
        "       count(*) filter (where r.status = 'failed' or m.delivery_status = 'failed') "
        "from public.broadcast_recipients r left join public.messages m "
        "  on m.id = r.message_id and m.tenant_id = r.tenant_id "
        "where r.broadcast_id = %s and r.tenant_id = app.current_tenant_id()", (broadcast_id,))
    attempts, failures = cursor.fetchone()
    return attempts >= FAILURE_PAUSE_MIN_ATTEMPTS and failures > attempts * FAILURE_PAUSE_RATIO


def due_tenants(settings: Settings) -> list[str]:
    """Tenant ids with a broadcast sending, or scheduled and due (0056 definer function)."""
    from saas.db import connect  # noqa: PLC0415

    conn = connect(settings.app_database_url)
    try:
        with conn.cursor() as cursor:
            cursor.execute("select * from app.broadcast_due_tenants()")
            rows = [str(r[0]) for r in cursor.fetchall() if r[0] is not None]
        conn.commit()
        return rows
    finally:
        conn.close()


def describe_values(broadcast: dict[str, Any]) -> list[dict[str, str]]:
    out = []
    for name, spec in (broadcast.get("variable_values") or {}).items():
        if not isinstance(spec, dict):
            continue
        if name == HEADER_IMAGE_KEY:
            out.append({"name": "Header image", "text": f"image from {product_images.url_host(spec.get('value'))}"})
            continue
        if spec.get("source") == "customer_name":
            out.append({"name": name, "text": f"Customer's first name (or \"{spec.get('fallback')}\")"})
        else:
            out.append({"name": name, "text": str(spec.get("value") or "")})
    return out


def to_json(value: Any) -> str:
    return json.dumps(value, default=str)
