"""Out-of-stock flow (T1060): honest reply + "notify me", team alert, evening summary, and the
"Back in stock" window.

Built on 0057 (``restock_subscriptions``, ``messaging_automations`` kind ``restock``,
``automation_events``, ``restock.py``) and 0076 (``stockout_asks``, ``stockout_notices``,
``stockout_settings``). Nothing here changes who may be messaged: a customer's product-specific
"Notify me" tap is the consent for that one notice (RS-CONSENT, ``restock.handle_tap``), any
opt-out blocks, and each subscription is notified once (``restock.send_next``).

* The owner's switch is the existing ``restock`` automation row ("When something is out of
  stock"). New tenants (created after 0076 was applied) get it ON the first time it is read;
  every earlier tenant stays OFF until its owner turns it on.
* Whole flow is plan-gated like the other automations (``plans.AUTOMATIONS``).
* ``on_customer_ask`` records the ask, alerts the team the first time a product is asked for each
  tenant-local day (one WhatsApp message to the handover contact, never a customer number or any
  message text) and tells the caller what to offer.
* ``send_next`` (called by ``automation_pump``) sends the evening summary once per tenant per day.
* ``window`` / ``mark_back_in_stock`` / ``send_notices`` back the "Back in stock" dashboard page.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable

from saas import plans
from saas.tenant_admin import tenant_admin
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import automations
from . import broadcasts
from . import handover
from . import restock
from .validation import ServiceError

logger = logging.getLogger(__name__)

KIND = restock.KIND
SUMMARY_TIME = time(18, 0)
MAX_SUMMARY_ATTEMPTS = 3
ASK_WINDOW_DAYS = 7
NOTICE_BATCH = 50
NOTIFY_LABEL = "Notify me"
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")

#: A product whose every active option is out of stock (the same rule as restock.unavailable_product).
_ALL_OUT_SQL = (
    "p.is_active and exists (select 1 from public.product_variants v where v.product_id = p.id "
    "  and v.tenant_id = p.tenant_id and v.is_active) "
    "and not exists (select 1 from public.product_variants v where v.product_id = p.id "
    "  and v.tenant_id = p.tenant_id and v.is_active "
    "  and v.availability in ('IN_STOCK', 'MADE_TO_ORDER'))"
)


@dataclass(frozen=True)
class Result:
    subscription_id: str | None
    outcome: str  # idle | sent | skipped | failed
    reason: str | None = None


def _schema_missing(error: Exception) -> bool:
    return automations._schema_missing(error)  # noqa: SLF001


def _clean(name: Any, limit: int = 80) -> str:
    return re.sub(r"\s+", " ", str(name or "")).strip()[:limit] or "this item"


def _people(count: int) -> str:
    return f"{count} customer" + ("" if count == 1 else "s")


def link(settings: Settings, tenant_id: str) -> str | None:
    """The "Back in stock" page address. It is an ordinary dashboard URL: opening it still needs
    the usual sign-in, it never logs anyone in."""
    base = (settings.public_url or "").strip().rstrip("/")
    return f"{base}/t/{tenant_id}/back-in-stock" if base else None


def alert_text(product: str, count: int, url: str | None) -> str:
    tail = f"Update stock: {url}" if url else "Update stock: open Back in stock in your dashboard."
    return (f"Out of stock and asked for: {_clean(product)} - {_people(count)} waiting so far "
            f"today. {tail}")


def summary_text(items: list[tuple[str, int]], url: str | None) -> str:
    shown = [f"{_clean(name, 60)} ({count} waiting)" for name, count in items[:15]]
    if len(items) > 15:
        shown.append(f"and {len(items) - 15} more")
    tail = f"Mark what's back in stock: {url}" if url else \
        "Mark what's back in stock: open Back in stock in your dashboard."
    return f"Today customers asked for these out-of-stock items: {', '.join(shown)}. {tail}"[:4000]


# --------------------------------------------------------------------------- switch + settings
def ensure_default(cursor: Any) -> bool:
    """New tenants start with the switch ON. A tenant created before 0076 was applied has no row
    and is never switched on here (its owner does that on the Catalogue page).

    Returns True only when this call switched the default on (the caller then sets up the
    restock template, after its transaction)."""
    cursor.execute("select 1 from public.messaging_automations "
                   "where tenant_id = app.current_tenant_id() and kind = %s", (KIND,))
    if cursor.fetchone():
        return False
    cursor.execute(
        "insert into public.messaging_automations (tenant_id, kind, enabled) "
        "select t.id, %s, true from public.tenants t, public.stockout_rollout r "
        "where t.id = app.current_tenant_id() and t.created_at >= r.applied_at "
        "on conflict (tenant_id, kind) do nothing returning 1", (KIND,))
    if cursor.fetchone():
        automations.record_event(cursor, KIND, "settings_changed",
                                 detail={"enabled": True, "default_for_new_tenant": True})
        return True
    return False


def effective_enabled(cursor: Any) -> bool:
    """The switch as the owner sees it, without writing anything: the saved value, or - for a tenant
    with no row yet - the new-tenant default (ON only if it was created after 0076 was applied)."""
    cursor.execute("select enabled from public.messaging_automations "
                   "where tenant_id = app.current_tenant_id() and kind = %s", (KIND,))
    row = cursor.fetchone()
    if row is not None:
        return bool(row[0])
    cursor.execute("select exists (select 1 from public.tenants t, public.stockout_rollout r "
                   "where t.id = app.current_tenant_id() and t.created_at >= r.applied_at)")
    return bool(cursor.fetchone()[0])


def check_on(cursor: Any, *, what: str = "out-of-stock flow") -> tuple[bool, bool]:
    """(the switch is on AND the plan includes automations, the default was just switched on)."""
    created = ensure_default(cursor)
    if not automations.load(cursor, KIND)["enabled"]:
        return False, created
    return plans.worker_allows_in(cursor, plans.AUTOMATIONS, what=what), created


def is_on(cursor: Any, *, what: str = "out-of-stock flow") -> bool:
    """The switch is on AND the plan includes automations."""
    return check_on(cursor, what=what)[0]


# --------------------------------------------------------------------------- restock template
#: Shown on the Catalogue card. Honest at every step; no template screen for the business.
TEMPLATE_READY = "Back-in-stock messages outside 24 hours are ready."
TEMPLATE_WAITING = ("Back-in-stock messages outside 24 hours start once WhatsApp approves the "
                    "message (usually minutes to a few hours). Until then they are held, and "
                    "customers who wrote in the last 24 hours still get theirs.")
TEMPLATE_PROBLEM = ("WhatsApp did not approve the standard back-in-stock message, so notices to "
                    "customers who wrote more than 24 hours ago are being held. Please contact "
                    "Samma support.")
TEMPLATE_NOT_SET_UP = ("Back-in-stock messages outside 24 hours are not set up yet. Samma will "
                       "try again when you save or when a notice is waiting.")


def _owner_id(settings: Settings, tenant_id: str) -> str | None:
    """The person recorded as approving the fixed standard wording when nobody is pressing a
    button (the template is made by the platform; its wording is fixed)."""
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute("select user_id from public.tenant_users where tenant_id = "
                       "app.current_tenant_id() and role = 'owner' and status = 'active' "
                       "order by created_at limit 1")
        row = cursor.fetchone()
    return str(row[0]) if row else None


def ensure_template(settings: Settings, tenant_id: str, user_id: str | None = None, *,
                    source: str = "switch") -> dict[str, Any] | None:
    """Set up the standard restock template behind the scenes (best effort, never raises).

    Uses the existing ``starter_templates.ensure_kind``: create, submit to Meta, and assign once
    approved (``auto_assign`` does that on the status webhook). Never assigns over a template
    someone chose. A failure (no WhatsApp number, plan without Automations, Meta error) is logged
    without personal data and returned as None."""
    from . import starter_templates  # noqa: PLC0415

    try:
        who = user_id or _owner_id(settings, tenant_id)
        if not who:
            logger.info("Restock template not set up tenant=%s source=%s: no owner", tenant_id, source)
            return None
        outcome = starter_templates.ensure_kind(settings, tenant_id, who, KIND)
        if outcome.get("outcome") == "failed":
            # Never log the message text: it can come from validation or Meta and may hold personal data.
            logger.info("Restock template not set up tenant=%s source=%s outcome=failed", tenant_id,
                        source)
        return outcome
    except ServiceError as error:
        logger.info("Restock template not set up tenant=%s source=%s error=%s status=%s", tenant_id,
                    source, type(error).__name__, error.status)
    except Exception as error:  # noqa: BLE001 - saving the switch / the customer reply never depends on this
        logger.warning("Restock template setup failed tenant=%s source=%s error=%s", tenant_id,
                       source, type(error).__name__)
    return None


def template_note(settings: Settings, tenant_id: str) -> str | None:
    """One honest sentence about the restock template for the Catalogue card (None: nothing to say)."""
    from . import starter_templates  # noqa: PLC0415

    try:
        info = starter_templates.overview(settings, tenant_id)
        if not info["available"]:
            reason = str(info.get("reason") or "").strip()
            return f"Back-in-stock messages outside 24 hours: {reason}" if reason else None
        item = next((i for i in info["items"] if i["kind"] == KIND), None)
        if item is None:
            return None
        if item["automation_has_template"] and not item["assigned"]:
            return TEMPLATE_READY            # a template someone chose: never touched
        if item["assigned"] and item["state"] == "approved":
            return TEMPLATE_READY
        if item["state"] == "submitted" or (item["state"] == "approved" and not item["assigned"]):
            return TEMPLATE_WAITING
        if item["state"] in ("rejected", "recategorised", "paused"):
            return TEMPLATE_PROBLEM
        return TEMPLATE_NOT_SET_UP
    except Exception as error:  # noqa: BLE001 - the Catalogue page must keep working
        logger.warning("Restock template status failed tenant=%s error=%s", tenant_id,
                       type(error).__name__)
        return None


def load_settings(cursor: Any) -> dict[str, Any]:
    cursor.execute("select summary_enabled, summary_time from public.stockout_settings "
                   "where tenant_id = app.current_tenant_id()")
    row = cursor.fetchone()
    return {"summary_enabled": True if row is None else bool(row[0]),
            "summary_time": SUMMARY_TIME if row is None else row[1]}


def overview(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """What the Catalogue page's switch shows. ``schema`` is False until 0076 is applied."""
    try:
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            enabled = effective_enabled(cursor)      # read only: viewing the page writes nothing
            values = load_settings(cursor)
            allowed = plans.worker_allows_in(cursor, plans.AUTOMATIONS, what="out-of-stock page")
    except Exception as error:  # noqa: BLE001 - the Catalogue page must keep working
        if not _schema_missing(error):
            logger.error("Out-of-stock overview failed tenant=%s error=%s", tenant_id,
                         type(error).__name__)
        return {"schema": False}
    note = template_note(settings, tenant_id) if enabled and allowed else None
    return {"schema": True, "enabled": enabled, "plan_allows": allowed, "template_note": note,
            "summary_enabled": values["summary_enabled"],
            "summary_time": values["summary_time"].strftime("%H:%M")}


def _parse_time(raw: Any) -> time:
    match = re.fullmatch(r"\s*([01]?\d|2[0-3]):([0-5]\d)\s*", str(raw or ""))
    if not match:
        raise ServiceError("Enter the summary time as HH:MM, for example 18:00.", 400)
    return time(int(match.group(1)), int(match.group(2)))


def save_settings(settings: Settings, tenant_id: str, user_id: str, form: Any) -> None:
    """Owner: the one switch, plus the summary's on/off and time of day."""
    enabled = form.get("enabled") == "1"
    summary_enabled = form.get("summary_enabled") == "1"
    summary_time = _parse_time(form.get("summary_time") or "18:00")
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        before = automations.load(cursor, KIND)
        automations._upsert(cursor, KIND, {"enabled": enabled}, user_id)  # noqa: SLF001
        old = load_settings(cursor)
        cursor.execute(
            "insert into public.stockout_settings (tenant_id, summary_enabled, summary_time, "
            "updated_by) values (app.current_tenant_id(), %s, %s, %s) "
            "on conflict (tenant_id) do update set summary_enabled = excluded.summary_enabled, "
            "summary_time = excluded.summary_time, updated_by = excluded.updated_by, "
            "updated_at = now()", (summary_enabled, summary_time, user_id))
        changes = {}
        if bool(before.get("enabled")) != enabled:
            changes["enabled"] = enabled
        if old["summary_enabled"] != summary_enabled:
            changes["summary_enabled"] = summary_enabled
        if old["summary_time"] != summary_time:
            changes["summary_time"] = summary_time.strftime("%H:%M")
        if changes:
            automations.record_event(cursor, KIND, "settings_changed", actor=user_id,
                                     detail=changes)
    if enabled and not before.get("enabled"):
        # Switched on: the standard template is set up behind the scenes, after the switch is
        # saved. Best effort: a failure never undoes or blocks the save.
        ensure_template(settings, tenant_id, user_id, source="switch")


# --------------------------------------------------------------------------- asks + team alert
def tenant_day(settings: Settings, tenant_id: str, now: datetime | None = None) -> date:
    zone = broadcasts.tenant_zone(settings, tenant_id)
    return (now or datetime.now(timezone.utc)).astimezone(zone).date()


def record_ask(cursor: Any, product_id: str, customer_id: str, day: date
               ) -> tuple[str | None, int]:
    """Count this customer's ask. Returns (the alert's ledger id when this is the product's first
    ask of the day, else None; customers who asked for it today)."""
    cursor.execute(
        "insert into public.stockout_asks (tenant_id, product_id, customer_id, asked_on) "
        "values (app.current_tenant_id(), %s, %s, %s) on conflict do nothing",
        (product_id, customer_id, day))
    cursor.execute(
        "insert into public.stockout_notices (tenant_id, kind, product_id, notice_date) "
        "values (app.current_tenant_id(), 'alert', %s, %s) "
        "on conflict (tenant_id, product_id, notice_date) where kind = 'alert' do nothing "
        "returning id", (product_id, day))
    created = cursor.fetchone()
    cursor.execute("select count(*) from public.stockout_asks where tenant_id = "
                   "app.current_tenant_id() and product_id = %s and asked_on = %s",
                   (product_id, day))
    return (str(created[0]) if created else None), int(cursor.fetchone()[0])


def _settle(settings: Settings, tenant_id: str, notice_id: str, status: str,
            reason: str | None = None) -> None:
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "update public.stockout_notices set status = %s, reason = %s, updated_at = now(), "
            "sent_at = case when %s = 'sent' then now() else sent_at end "
            "where id = %s and tenant_id = app.current_tenant_id()",
            (status, (reason or None) and reason[:120], status, notice_id))


def _alert_team(settings: Settings, tenant_id: str, notice_id: str, *, product_name: str,
                count: int, channel: dict[str, Any], phone_number_id: str,
                document: dict[str, Any]) -> bool:
    """One short staff message through the handover alert path (same target, same sender)."""
    target = handover.staff_target(document)
    if target is None:
        _settle(settings, tenant_id, notice_id, "skipped", "no_staff_contact")
        logger.warning("Out-of-stock alert not sent tenant=%s: no staff contact configured",
                       tenant_id)
        return False
    error = handover._notify(  # noqa: SLF001 - the same sender the handover alerts use
        settings, channel=channel, phone_number_id=phone_number_id, tenant_id=tenant_id,
        target=target, text=alert_text(product_name, count, link(settings, tenant_id)))
    _settle(settings, tenant_id, notice_id, "failed" if error else "sent",
            "not_delivered" if error else None)
    if error:
        logger.error("Out-of-stock alert failed tenant=%s reason=not_delivered", tenant_id)
    return error is None


@dataclass(frozen=True)
class Ask:
    first_today: bool
    count: int
    alerted: bool


def on_customer_ask(settings: Settings, tenant_id: str, *, product: dict[str, Any],
                    customer_id: str, channel: dict[str, Any], phone_number_id: str,
                    document: dict[str, Any], now: datetime | None = None) -> Ask | None:
    """A customer asked for an out-of-stock product. None when the flow is off for this tenant
    (switch, plan or schema); never raises."""
    try:
        day = tenant_day(settings, tenant_id, now)
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            on, created = check_on(cursor, what="out-of-stock ask")
            if not on:
                return None
            notice_id, count = record_ask(cursor, str(product["id"]), str(customer_id), day)
        if created:
            ensure_template(settings, tenant_id, source="new_tenant_default")
        alerted = False
        if notice_id is not None:
            alerted = _alert_team(settings, tenant_id, notice_id, product_name=str(product["name"]),
                                  count=count, channel=channel, phone_number_id=phone_number_id,
                                  document=document)
        return Ask(notice_id is not None, count, alerted)
    except Exception as error:  # noqa: BLE001 - the customer's answer never depends on this
        if not _schema_missing(error):
            logger.error("Out-of-stock ask not recorded tenant=%s error=%s", tenant_id,
                         type(error).__name__)
        return None


# --------------------------------------------------------------------------- the customer's offer
def similar_products(products: list[dict[str, Any]], product: dict[str, Any]
                     ) -> list[dict[str, Any]]:
    """Same category, in stock (or made to order), not the product itself."""
    category = str(product.get("category") or "").strip().lower()
    if not category:
        return []
    out = []
    for other in products:
        if str(other.get("id")) == str(product.get("id")) or other.get("is_active") is False:
            continue
        if str(other.get("category") or "").strip().lower() != category:
            continue
        if any(v.get("is_active") is not False and
               str(v.get("availability") or "").upper() in ("IN_STOCK", "MADE_TO_ORDER")
               for v in other.get("variants") or []):
            out.append(other)
    return out


def open_offer(cursor: Any, *, customer_id: str, conversation_id: str, channel_id: str,
               product_id: str, respect_quiet: bool) -> tuple[str | None, str]:
    """The restock row a "Notify me" tap will subscribe. Returns (id, state):

    ``offer``       id usable (a new row, or - when the customer explicitly asked, i.e. not
                    ``respect_quiet`` - their still-valid open offer)
    ``subscribed``  already on the list
    ``opted_out``   any recorded opt-out blocks (RS-CONSENT)
    ``quiet``       with ``respect_quiet`` (an offer made after a free-text turn): an offer is
                    pending, or the customer declined / ignored one in the last 30 days
    """
    if automations.opted_out(cursor, customer_id):
        return None, "opted_out"
    cursor.execute(
        "select id, status, created_at > now() - make_interval(days => %s) "
        "from public.restock_subscriptions where tenant_id = app.current_tenant_id() "
        "and customer_id = %s and product_id = %s and status in ('offered', 'subscribed', 'sending') "
        "for update", (restock.OFFER_VALID_DAYS, customer_id, product_id))
    open_row = cursor.fetchone()
    if open_row and open_row[1] in ("subscribed", "sending"):
        return str(open_row[0]), "subscribed"
    if respect_quiet:
        cursor.execute(
            "select exists (select 1 from public.restock_subscriptions "
            "where tenant_id = app.current_tenant_id() and customer_id = %s "
            "and product_id = %s and (status = 'offered' "
            "  and created_at > now() - make_interval(days => %s) "
            "  or (updated_at > now() - make_interval(days => %s) and ("
            "        status in ('declined', 'expired') "
            "        or (status = 'cancelled' and coalesce(reason, '') in ('customer', 'expired'))))))",
            (customer_id, product_id, restock.OFFER_VALID_DAYS + restock.DECLINE_QUIET_DAYS,
             restock.DECLINE_QUIET_DAYS))
        if cursor.fetchone()[0]:
            return None, "quiet"
    elif open_row and open_row[2]:
        return str(open_row[0]), "offer"
    if open_row:  # an unanswered, stale offer is closed first
        cursor.execute("update public.restock_subscriptions set status = 'cancelled', "
                       "reason = 'expired', updated_at = now() where id = %s "
                       "and tenant_id = app.current_tenant_id()", (open_row[0],))
    cursor.execute(
        "insert into public.restock_subscriptions (tenant_id, customer_id, conversation_id, "
        "channel_id, product_id) values (app.current_tenant_id(), %s, %s, %s, %s) "
        "on conflict (tenant_id, customer_id, product_id) "
        "where status in ('offered', 'subscribed', 'sending') do nothing returning id",
        (customer_id, conversation_id, channel_id, product_id))
    created = cursor.fetchone()
    if created is None:
        return None, "quiet"
    automations.record_event(cursor, KIND, "offered", subject_id=str(created[0]),
                             detail={"product_id": str(product_id), "source": "out_of_stock"})
    return str(created[0]), "offer"


def reply_text(product_name: str, state: str) -> str:
    """Honest wording: out of stock, no date promised."""
    name = _clean(product_name)
    if state == "subscribed":
        return (f"{name} is out of stock right now. You're already on the list, so we'll message "
                "you here when it's back. I can't say when that will be.")
    if state == "opted_out":
        return (f"{name} is out of stock right now, and I can't say when it will be back. You've "
                "unsubscribed from our messages, so I can't notify you.")
    return (f"{name} is out of stock right now, and I can't say when it will be back. Tap "
            f"\"{NOTIFY_LABEL}\" and I'll message you here when it is.")


def reply_buttons(subscription_id: str | None, state: str, *, product_id: str, menu_on: bool,
                  has_similar: bool) -> list[dict[str, str]]:
    from . import menu as menu_service  # noqa: PLC0415 - menu imports this module lazily

    buttons: list[dict[str, str]] = []
    if state == "offer" and subscription_id:
        buttons.append({"id": f"{restock.PREFIX}yes.{subscription_id}", "title": NOTIFY_LABEL})
        if not menu_on:
            buttons.append({"id": f"{restock.PREFIX}no.{subscription_id}", "title": "No thanks"})
    if menu_on:
        if has_similar:
            buttons.append({"id": menu_service.make_action("similar", str(product_id)),
                            "title": "See similar"})
        buttons.append({"id": menu_service.make_action("staff"), "title": "Talk to staff"})
    return buttons[:3]


# --------------------------------------------------------------------------- evening summary
def _channel(cursor: Any) -> tuple[str, str | None] | None:
    cursor.execute("select phone_number_id, credentials_ref from public.tenant_channels "
                   "where tenant_id = app.current_tenant_id() and channel_type = 'whatsapp' "
                   "and status = 'active' order by is_default desc, created_at limit 1")
    row = cursor.fetchone()
    return (str(row[0]), row[1]) if row else None


def send_next(settings: Settings, tenant_id: str, *, send_text: Callable[..., str],
              send_template: Callable[..., str] | None = None,
              dispatch: Callable[..., Any] | None = None,
              now: datetime | None = None) -> Result:
    """The evening summary for this tenant, once per tenant-local day, at or after the set time and
    only when something was asked for while out of stock that day. Never raises past the pump."""
    now = now or datetime.now(timezone.utc)
    try:
        zone = broadcasts.tenant_zone(settings, tenant_id)
        local = now.astimezone(zone)
        day = local.date()
        with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            if not automations.load(cursor, KIND)["enabled"]:
                return Result(None, "idle", "off")
            values = load_settings(cursor)
            if not values["summary_enabled"]:
                return Result(None, "idle", "summary_off")
            if local.time().replace(tzinfo=None) < values["summary_time"]:
                return Result(None, "idle", "not_yet")
            if not plans.worker_allows_in(cursor, plans.AUTOMATIONS, what="out-of-stock summary"):
                return Result(None, "idle", plans.SKIP_REASON)
            cursor.execute(
                "select p.name, count(distinct a.customer_id) from public.stockout_asks a "
                "join public.products p on p.id = a.product_id and p.tenant_id = a.tenant_id "
                "where a.tenant_id = app.current_tenant_id() and a.asked_on = %s "
                "group by p.id, p.name order by count(distinct a.customer_id) desc, p.name", (day,))
            items = [(str(r[0]), int(r[1])) for r in cursor.fetchall()]
            if not items:
                return Result(None, "idle", "nothing_asked")
            # Claim BEFORE sending: a replay, a second worker or a second pass cannot send twice.
            cursor.execute(
                "insert into public.stockout_notices (tenant_id, kind, notice_date) "
                "values (app.current_tenant_id(), 'summary', %s) "
                "on conflict (tenant_id, notice_date) where kind = 'summary' do update "
                "set status = 'sending', attempts = public.stockout_notices.attempts + 1, "
                "updated_at = now() where public.stockout_notices.status = 'failed' "
                "and public.stockout_notices.attempts < %s returning id",
                (day, MAX_SUMMARY_ATTEMPTS))
            claim = cursor.fetchone()
            if claim is None:
                return Result(None, "idle", "already_done")
            notice_id = str(claim[0])
            channel = _channel(cursor)
        from . import menu as menu_service  # noqa: PLC0415

        document = menu_service.load_document(settings, tenant_id) or {}
        target = handover.staff_target(document)
        if target is None or channel is None:
            reason = "no_staff_contact" if target is None else "no_channel"
            _settle(settings, tenant_id, notice_id, "skipped", reason)
            logger.warning("Out-of-stock summary not sent tenant=%s: %s", tenant_id, reason)
            return Result(notice_id, "skipped", reason)
        try:
            send_text(settings, phone_number_id=channel[0], tenant_id=tenant_id,
                      credentials_ref=channel[1], recipient=target,
                      text=summary_text(items, link(settings, tenant_id)))
        except Exception as error:  # noqa: BLE001 - recorded, retried up to MAX_SUMMARY_ATTEMPTS
            _settle(settings, tenant_id, notice_id, "failed", "not_delivered")
            logger.error("Out-of-stock summary failed tenant=%s error=%s", tenant_id,
                         type(error).__name__)
            return Result(notice_id, "failed", "not_delivered")
        _settle(settings, tenant_id, notice_id, "sent")
        return Result(notice_id, "sent")
    except Exception as error:  # noqa: BLE001
        if _schema_missing(error):
            return Result(None, "idle", "schema")
        raise


# --------------------------------------------------------------------------- Back in stock window
def window(settings: Settings, tenant_id: str, now: datetime | None = None) -> dict[str, Any]:
    """Out-of-stock items with waiting customers, and notices waiting to go out."""
    since = tenant_day(settings, tenant_id, now) - timedelta(days=ASK_WINDOW_DAYS)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        enabled = effective_enabled(cursor)
        cursor.execute(
            "select p.id, p.name, "
            "  (select count(*) from public.restock_subscriptions s "
            "    where s.tenant_id = p.tenant_id and s.product_id = p.id "
            "    and s.status in ('subscribed', 'sending')), "
            "  (select count(distinct a.customer_id) from public.stockout_asks a "
            "    where a.tenant_id = p.tenant_id and a.product_id = p.id and a.asked_on >= %s) "
            "from public.products p where p.tenant_id = app.current_tenant_id() and "
            + _ALL_OUT_SQL + " order by p.name", (since,))
        items = [{"id": str(r[0]), "name": str(r[1]), "waiting": int(r[2]), "asked": int(r[3])}
                 for r in cursor.fetchall()]
        items = [i for i in items if i["waiting"] or i["asked"]]
        cursor.execute(
            "select p.id, p.name, count(*) from public.restock_subscriptions s "
            "join public.products p on p.id = s.product_id and p.tenant_id = s.tenant_id "
            "where s.tenant_id = app.current_tenant_id() and s.status = 'subscribed' "
            "and " + restock._AVAILABLE_SQL.format(product="s.product_id")  # noqa: SLF001
            + " group by p.id, p.name order by p.name")
        pending = [{"id": str(r[0]), "name": str(r[1]), "waiting": int(r[2])}
                   for r in cursor.fetchall()]
    return {"enabled": enabled, "items": items, "pending": pending,
            "pending_total": sum(p["waiting"] for p in pending),
            "send_ready": bool(settings.messaging_automations_enabled
                               and settings.whatsapp_send_enabled)}


def mark_back_in_stock(settings: Settings, tenant_id: str, user_id: str,
                       product_id: str) -> str:
    """Set every active out-of-stock option of the product to IN_STOCK, the same availability
    update the catalogue editor makes. Returns the product name."""
    if not _UUID_RE.match(str(product_id or "")):
        raise ServiceError("Product not found.", 404)
    with tenant_admin(tenant_id, settings.app_database_url) as ta:
        product = ta.lock_product(product_id)
        if product is None:
            raise ServiceError("Product not found. Refresh the page.", 404)
        changed = []
        for variant in ta.lock_variants(product_id):
            if variant["is_active"] and str(variant["availability"] or "").upper() == "OUT_OF_STOCK":
                if ta.update_variant(str(variant["id"]), availability="IN_STOCK"):
                    changed.append(str(variant["id"]))
        if not changed:
            raise ServiceError(f"{product['name']} is not marked out of stock.", 409)
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        automations.record_event(cursor, KIND, "back_in_stock", subject_id=str(product_id),
                                 actor=user_id, detail={"variants": changed})
    return str(product["name"])


def send_notices(settings: Settings, tenant_id: str, *, send_text: Callable[..., str],
                 send_template: Callable[..., str], dispatch: Callable[..., Any],
                 now: datetime | None = None, batch: int = NOTICE_BATCH) -> dict[str, int]:
    """Run the existing restock send for what is waiting (in stock again, subscribed). Free text
    inside the 24-hour window, the assigned template outside it, opt-outs skipped, each
    subscription at most once: all of that is ``restock.send_next``. Returns plain counts."""
    counts = {"sent": 0, "unreachable": 0, "held": 0}
    with tenant_transaction(tenant_id, settings.app_database_url) as cursor:
        # Release the 'try again later' pause so this click is not held for an hour.
        cursor.execute(
            "update public.restock_subscriptions set next_check_at = now(), blocked_reason = null "
            "where tenant_id = app.current_tenant_id() and status = 'subscribed' "
            "and next_check_at > now() and " + restock._AVAILABLE_SQL.format(  # noqa: SLF001
                product="product_id"))
    for _ in range(batch):
        result = restock.send_next(settings, tenant_id, send_text=send_text,
                                   send_template=send_template, dispatch=dispatch, now=now)
        if result.outcome == "idle":
            break
        if result.outcome == "sent":
            counts["sent"] += 1
        elif result.outcome in ("failed", "unknown"):
            counts["unreachable"] += 1
        elif result.outcome in ("held", "waiting"):
            counts["held"] += 1
            if result.reason in ("quiet_hours", "template_unavailable", "automation_off"):
                break  # every other notice would be held for the same reason
    return counts


def results_text(counts: dict[str, int]) -> str:
    parts = [f"Sent to {counts['sent']}"]
    if counts["unreachable"]:
        parts.append(f"{counts['unreachable']} could not be reached")
    text = ", ".join(parts)
    if counts["held"]:
        text += f". {counts['held']} will go out automatically a little later"
    return text + "."
