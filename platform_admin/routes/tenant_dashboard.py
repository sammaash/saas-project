"""Tenant portal dashboard: read-only views of one tenant's operational data.

Every route runs behind ``member_required``/``owner_required``, which re-check
active membership of the URL's tenant against the database on *every* request;
the services themselves stay inside the per-tenant RLS model
(``tenant_id = app.current_tenant_id()``). Views are read-only: this milestone
adds no writes, no invitations, no member management and no messaging.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import threading
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from functools import wraps
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)

from markupsafe import Markup
from saas import handover as handover_store
from saas import lead_qualification, paging, plans, usage
from saas import quotations as saas_quotations
from saas import tenant_membership
from saas.tenant_context import outside_shared_scope, shared_tenant_scope, tenant_transaction

from .. import business_scope, plan_gate
from ..authz import (
    clear_tenant_session,
    context,
    member_required,
    member_required_shared,
    owner_required,
    tenant_session_required,
)
from ..services import identity as identity_service
from ..services import (
    assistant_summary,
    bot_quality_owner as quality_service,
    automation_pump,
    automations as automations_service,
    booking_reminders as booking_reminders_service,
    booking_staff_alerts as booking_staff_alerts_service,
    attention as attention_service,
    broadcast_pump,
    chat_view,
    feedback as feedback_service,
    menu as menu_service,
    booking_insights as booking_insights_service,
    bookings as bookings_service,
    broadcasts as broadcasts_service,
    quotation_followups as followups_service,
    starter_templates as starter_service,
    restock as restock_service,
    stockout as stockout_service,
    catalogue as catalogue_service,
    conversation_control,
    customers as customers_service,
    coexistence as coexistence_service,
    embedded_signup,
    meta_graph,
    handover as handover_service,
    message_templates as templates_service,
    outbound_dispatch,
    quotations as quotations_service,
    quotation_settings as quotation_settings_service,
    promotions as promotions_service,
    tenant_overview,
    response_times as response_times_service,
    tenants as tenants_service,
    whatsapp as whatsapp_service,
    whatsapp_catalogue as wa_catalogue_service,
)
from ..services import owner_text
from ..services.validation import ServiceError
from .push import card_context as push_card_context

tenant_dashboard_bp = Blueprint("tenant_dashboard", __name__)


@tenant_dashboard_bp.before_request
def _admin_only_pages():
    """T1061: Bot Studio, Message templates, Automations and the Broadcasts builder are for
    platform admins. A business user (any role, GET or POST) who opens one directly is sent to the
    simple page that replaces it. Nothing is rendered and nothing changes, so no membership or plan
    information is revealed; the target page runs its own authorization."""
    target = business_scope.replacement_for(request.endpoint)
    if target is None:
        return None
    return redirect(url_for(target, tenant_id=(request.view_args or {}).get("tenant_id")), 303)

#: Tenant shell profile (T1026 P1-4): the display-only fields every tenant page needs - the
#: business name for the app bar and the timezone for formatting times - from ONE profile read,
#: cached per process. Key = tenant id (read only after the membership check has put the tenant in
#: ``g``), value = non-sensitive display fields only. A short TTL keeps a rename or timezone change
#: current across processes; the admin profile save invalidates this process immediately.
#: Failures are never cached. ``{tenant_id: ({"name": str, "timezone": str|None}, fetched_at)}``.
_NAME_CACHE: dict[str, tuple[dict, float]] = {}
_NAME_TTL_SECONDS = 60
_NAME_CACHE_MAX = 500
_SHELL_LOCK = threading.Lock()
_DEFAULT_ZONE = "Africa/Nairobi"


def invalidate_shell_profile(tenant_id: str | None = None) -> None:
    """Drop the cached shell profile for one tenant (or all), e.g. after a profile save."""
    with _SHELL_LOCK:
        if tenant_id is None:
            _NAME_CACHE.clear()
        else:
            _NAME_CACHE.pop(str(tenant_id), None)


def _shell_profile(settings, tenant_id: str) -> dict:
    """Cached ``{"name", "timezone"}`` for ``tenant_id``. Raises whatever ``get_profile`` raises
    (callers decide the fallback); a failure is not cached."""
    key = str(tenant_id)
    now = time.monotonic()
    with _SHELL_LOCK:
        cached = _NAME_CACHE.get(key)
    if cached and now - cached[1] < _NAME_TTL_SECONDS:
        return cached[0]
    profile = tenants_service.get_profile(settings, key)
    tenant = profile.get("tenant") or {}
    config = profile.get("settings") or {}
    value = {
        "name": str(tenant.get("name") or "").strip() or "Your business",
        "timezone": config.get("timezone"),
    }
    with _SHELL_LOCK:
        if len(_NAME_CACHE) >= _NAME_CACHE_MAX:
            _NAME_CACHE.clear()
        _NAME_CACHE[key] = (value, now)
    return value


@tenant_dashboard_bp.record_once
def _reset_process_caches(_state) -> None:
    """A new app starts with empty display caches (also keeps tests independent)."""
    invalidate_shell_profile()
    _UNREAD_CACHE.clear()
    _BOOKINGS_NAV_CACHE.clear()


@tenant_dashboard_bp.app_context_processor
def _workspace_name() -> dict:
    tenant_id = g.get("tenant_id")
    if not tenant_id:
        return {}
    try:
        name = _shell_profile(context().settings, tenant_id)["name"]
    except Exception:  # noqa: BLE001 - the page must render without the name
        logging.getLogger("platform_admin.tenant_dashboard").warning(
            "business name lookup for the app shell failed")
        return {"workspace_name": "Your business"}
    return {"workspace_name": name}


MESSAGE_PAGE = 50

_UNREAD_CACHE: dict[str, tuple[int, float]] = {}
_UNREAD_TTL_SECONDS = 5


def _unread_total(tenant_id: str) -> int:
    """Chats waiting for a reply, for the badge on the Chats tab. Display only: any failure
    (or a missing database in a test) shows no badge and never breaks the page."""
    settings = context().settings
    if not tenant_id or not getattr(settings, "app_database_url", None):
        return 0
    override = g.get("chat_unread_override")  # (tenant_id, value): this request's own inbox_counts
    if override is not None and str(override[0]) == str(tenant_id):  # never kept, never cross-tenant
        return override[1]
    now = time.monotonic()
    cached = _UNREAD_CACHE.get(tenant_id)
    if cached and now - cached[1] < _UNREAD_TTL_SECONDS:
        return cached[0]
    try:
        value = customers_service.inbox_counts(settings, tenant_id)["unread"]
    except Exception:  # noqa: BLE001
        logging.getLogger("platform_admin.tenant_dashboard").warning("unread badge lookup failed")
        return 0
    if len(_UNREAD_CACHE) > 500:
        _UNREAD_CACHE.clear()
    _UNREAD_CACHE[tenant_id] = (value, now)
    return value


@tenant_dashboard_bp.app_context_processor
def _chat_badge() -> dict:
    """``chat_unread()`` is lazy: pages that never draw the badge never run the query."""
    return {"chat_unread": lambda: _unread_total(g.get("tenant_id"))}


def _tenant_currency(settings) -> str:
    """The business's currency code for prices on a page; empty when it cannot be read (the page
    still opens and shows the amounts alone)."""
    try:
        config = tenants_service.get_profile(settings, g.tenant_id).get("settings") or {}
        return str(config.get("currency") or "")
    except Exception:  # noqa: BLE001 - a display detail must never break the page
        logging.getLogger("platform_admin.tenant_dashboard").warning("currency lookup failed")
        return ""


def _tenant_zone(settings) -> ZoneInfo:
    try:
        name = _shell_profile(settings, g.tenant_id).get("timezone")
        return ZoneInfo(str(name or _DEFAULT_ZONE))
    except (ZoneInfoNotFoundError, ValueError, TypeError, ServiceError):
        return ZoneInfo("UTC")
    except Exception:  # noqa: BLE001 - a display timezone must never break the page
        logging.getLogger("platform_admin.tenant_dashboard").warning(
            "timezone lookup failed; showing UTC"
        )
        return ZoneInfo("UTC")


def _time_formatter(zone: ZoneInfo):
    """Render stored UTC instants in the tenant's timezone: today -> HH:MM."""
    today = datetime.now(zone).date()

    def fmt(value) -> str:
        if not isinstance(value, datetime):
            return str(value or "")
        local = value.astimezone(zone)
        if local.date() == today:
            return local.strftime("%H:%M")
        if local.year == today.year:
            return local.strftime("%d %b %H:%M")
        return local.strftime("%d %b %Y %H:%M")

    return fmt


#: Rows per page for the catalogue and quotation lists (keeps pages and queries small).
LIST_PAGE_SIZE = paging.TENANT_DEFAULT_PAGE_SIZE


def _page_arg() -> int:
    return paging.page_number_arg(request.args.get("page", "1"))


@tenant_dashboard_bp.get("/t/")
@tenant_session_required
def home():
    """Entry point: one membership goes straight to its tenant, several offer a picker."""
    memberships = tenant_membership.list_my_active_tenants(
        g.tenant_user_id, url=context().settings.app_database_url
    )
    if not memberships:
        # Membership revoked mid-session: drop the tenant session entirely.
        clear_tenant_session()
        return redirect(url_for("tenant_auth.login"))
    if len(memberships) == 1:
        return redirect(url_for("tenant_dashboard.inbox", tenant_id=memberships[0]["tenant_id"]))
    # Several businesses: the picker, unless this session already chose one (the last business
    # is remembered in the session and still has to be an ACTIVE membership right now).
    remembered = session.get("t_tenant_id")
    if remembered and any(str(m["tenant_id"]) == str(remembered) for m in memberships):
        return redirect(url_for("tenant_dashboard.inbox", tenant_id=remembered))
    return render_template("tenant/select.html", memberships=memberships)


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/")
@member_required
def tenant_home(tenant_id):
    settings = context().settings
    profile = tenants_service.get_profile(settings, g.tenant_id)
    # The figures are a convenience: if one lookup fails the page still opens,
    # with that section saying it is unavailable rather than showing wrong zeros.
    try:
        stats = tenant_overview.snapshot(settings, g.tenant_id)
    except Exception:  # noqa: BLE001
        logging.getLogger("platform_admin.tenant_dashboard").warning("overview figures failed")
        stats = None
    try:
        alerts_failed = tenant_overview.recent_alert_failures(settings, g.tenant_id)
    except Exception:  # noqa: BLE001 - a warning must never break the page
        logging.getLogger("platform_admin.tenant_dashboard").warning("staff alert failures unreadable")
        alerts_failed = 0
    today_bookings = _try_bookings(bookings_service.todays_bookings)
    try:
        reply_times = response_times_service.last_seven_days(settings, g.tenant_id)
    except Exception:  # noqa: BLE001 - a card must never break the Overview
        logging.getLogger("platform_admin.tenant_dashboard").warning("reply-time card failed")
        reply_times = None
    usage_data = _usage_summary() if g.get("tenant_role") == "owner" else None
    return render_template(
        "tenant/overview.html", whatsapp_disconnects=_whatsapp_disconnects(), reply_times=reply_times, profile=profile, stats=stats, alerts_failed=alerts_failed,
        usage_warnings=_usage_warnings(usage_data), usage=usage_data,
        today_bookings=today_bookings, when=_when_formatter(_tenant_zone(settings)),
    )


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/insights/response-times")
@member_required
def response_times(tenant_id):
    """How fast customers get answers (T1034): read-only, open to every plan."""
    settings = context().settings
    zone = _tenant_zone(settings)
    period = response_times_service.resolve_period(
        request.args.get("days"), _utcnow().astimezone(zone).date())
    try:
        data = response_times_service.response_times(
            settings, g.tenant_id, period["first"], period["last"], now=_utcnow())
    except Exception:  # noqa: BLE001
        logging.getLogger("platform_admin.tenant_dashboard").warning("reply-time page failed")
        data = None
    has_data = bool(data) and any(
        data[kind]["total"]["turns"] or data[kind]["total"]["waiting"] for kind in ("ai", "staff"))
    return render_template(
        "tenant/response_times.html", data=data, has_data=has_data, period=period,
        choices=response_times_service.PERIOD_CHOICES, rt=response_times_service,
        when=_when_formatter(zone)), (200 if data is not None else 503)


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/catalogue")
@member_required
def catalogue(tenant_id):
    page = _page_arg()
    # One extra row tells us whether a next page exists without a separate count query.
    products = catalogue_service.list_catalogue(
        context().settings, g.tenant_id,
        limit=LIST_PAGE_SIZE + 1, offset=(page - 1) * LIST_PAGE_SIZE)
    has_next = len(products) > LIST_PAGE_SIZE
    return render_template(
        "tenant/catalogue.html", products=products[:LIST_PAGE_SIZE], page=page,
        has_next=has_next, endpoint="tenant_dashboard.catalogue",
        currency=_tenant_currency(context().settings),
        stockout=stockout_service.overview(context().settings, g.tenant_id))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/catalogue/out-of-stock")
@owner_required
def catalogue_out_of_stock_settings(tenant_id):
    """The one "When something is out of stock" switch and the evening summary's settings."""
    try:
        stockout_service.save_settings(context().settings, g.tenant_id, str(g.tenant_user_id),
                                       request.form)
    except ServiceError as error:
        flash(error.message, "error")
    except Exception as error:  # noqa: BLE001 - e.g. 0076 not applied yet
        logging.getLogger("platform_admin.tenant_dashboard").error(
            "Out-of-stock settings not saved error=%s", type(error).__name__)
        flash("This could not be saved right now. Please try again shortly.", "error")
    else:
        flash("Saved.")
    return redirect(url_for("tenant_dashboard.catalogue", tenant_id=g.tenant_id))


# --------------------------------------------------------------------------- back in stock
# T1060: the page linked from the team alert and the evening summary. An ordinary dashboard
# page: sign-in and membership are required exactly as for every other page.
def _back_in_stock_redirect():
    return redirect(url_for("tenant_dashboard.back_in_stock", tenant_id=g.tenant_id))


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/back-in-stock")
@member_required
def back_in_stock(tenant_id):
    try:
        data = stockout_service.window(context().settings, g.tenant_id)
    except Exception as error:  # noqa: BLE001 - e.g. 0076 not applied yet
        logging.getLogger("platform_admin.tenant_dashboard").error(
            "Back in stock page failed error=%s", type(error).__name__)
        data = None
    return render_template("tenant/back_in_stock.html", data=data), (
        200 if data is not None else 503)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/back-in-stock/<uuid:product_id>")
@member_required
def back_in_stock_mark(tenant_id, product_id):
    try:
        name = stockout_service.mark_back_in_stock(
            context().settings, g.tenant_id, str(g.tenant_user_id), str(product_id))
    except ServiceError as error:
        flash(error.message, "error")
    else:
        flash(f"{name} is back in stock.")
    return _back_in_stock_redirect()


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/back-in-stock/send")
@member_required
def back_in_stock_send(tenant_id):
    settings = context().settings
    if not automation_pump.enabled(settings):
        flash("Sending notices is not switched on for this service yet.", "error")
        return _back_in_stock_redirect()
    try:
        counts = stockout_service.send_notices(
            settings, g.tenant_id, send_text=whatsapp_service.send_text,
            send_template=whatsapp_service.send_template,
            dispatch=outbound_dispatch.dispatch_reply)
    except Exception as error:  # noqa: BLE001
        logging.getLogger("platform_admin.tenant_dashboard").error(
            "Back in stock notices failed error=%s", type(error).__name__)
        flash("The notices could not be sent right now. Nothing was sent twice; try again shortly.",
              "error")
    else:
        flash(stockout_service.results_text(counts))
    return _back_in_stock_redirect()


# -- WhatsApp catalogue (Meta) link and sync (T1055): tenant OWNERS only -----------------------
def _wa_catalogue_channel(channel_id=None):
    """The tenant's active WhatsApp channel (the given one, else the default) or None."""
    settings = context().settings
    with tenant_transaction(g.tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "select id, phone_number_id, waba_id, display_phone_number, credentials_ref "
            "from public.tenant_channels where tenant_id = app.current_tenant_id() "
            "and channel_type = 'whatsapp' and status = 'active' "
            "and (%s::uuid is null or id = %s::uuid) order by is_default desc, created_at limit 1",
            (channel_id, channel_id))
        row = cursor.fetchone()
        return dict(zip((c.name for c in cursor.description), row, strict=True)) if row else None


def _wa_catalogue_back():
    return redirect(url_for("tenant_dashboard.whatsapp_catalogue", tenant_id=g.tenant_id))


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/catalogue/whatsapp")
@member_required
def whatsapp_catalogue(tenant_id):
    """Owners get the full page. Other members (staff) only learn, when Samma lacks catalogue
    permission, that the business owner must give it; no catalogue data or controls are rendered."""
    settings = context().settings
    is_owner = g.get("tenant_role", "owner") == "owner"
    channel = _wa_catalogue_channel(request.args.get("channel"))
    data, errors, names = None, {}, {}
    catalogue_access = False
    if channel is not None:
        data = wa_catalogue_service.overview(settings, g.tenant_id, channel)
        enabled, _reason = embedded_signup.availability(settings)
        catalogue_access = bool(enabled and meta_graph.config().es_catalogue_config_id)
        if not is_owner:
            # Keep only the permission flag; nothing else from Meta reaches a non-owner.
            data = {"error": None, "permission_error": bool(data.get("error") and data.get("permission_error")),
                    "link": None, "state": None}
            catalogue_access = catalogue_access and data["permission_error"]
        else:
            g.csp_allow_meta_sdk = catalogue_access  # Meta's sign-in script, only when the button can show
            if data.get("link"):
                errors = wa_catalogue_service.item_errors(settings, g.tenant_id, str(channel["id"]))
                names = wa_catalogue_service.item_names(settings, g.tenant_id, list(errors))
    return render_template("tenant/whatsapp_catalogue.html", channel=channel, data=data,
                           item_errors=errors, item_names=names,
                           fmt_time=_time_formatter(_tenant_zone(settings)), catalogue_access=catalogue_access, is_owner=is_owner)


def _wa_catalogue_action(work, done: str):
    """Run one owner click: ``work(channel)``; say what happened (``done``, or the text ``work``
    returns). Nothing changes in Meta unless ``work`` is one of the explicit actions below."""
    channel = _wa_catalogue_channel(request.form.get("channel"))
    if channel is None:
        flash("Connect a WhatsApp number first.", "error")
        return _wa_catalogue_back()
    try:
        result = work(channel)
        flash(result if isinstance(result, str) else done)
    except ServiceError as error:
        flash(error.message, "error")
    except Exception:  # noqa: BLE001 - say so; the page shows the stored state
        logging.getLogger("platform_admin.tenant_dashboard").warning("whatsapp catalogue action failed")
        flash("That did not work. Nothing was changed. Please try again.", "error")
    return _wa_catalogue_back()


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/catalogue/whatsapp/link")
@owner_required
def whatsapp_catalogue_link(tenant_id):
    settings = context().settings
    return _wa_catalogue_action(
        lambda ch: wa_catalogue_service.link_catalogue(
            settings, g.tenant_id, ch, request.form.get("catalog_id", ""), str(g.tenant_user_id)),
        "Catalogue linked. Press Sync now to send your products to WhatsApp.")


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/catalogue/whatsapp/unlink")
@owner_required
def whatsapp_catalogue_unlink(tenant_id):
    settings = context().settings
    return _wa_catalogue_action(
        lambda ch: wa_catalogue_service.unlink_catalogue(settings, g.tenant_id, str(ch["id"])),
        "Catalogue unlinked. Your Meta catalogue was not changed.")


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/catalogue/whatsapp/sync")
@owner_required
def whatsapp_catalogue_sync(tenant_id):
    settings = context().settings

    def work(channel):
        return wa_catalogue_service.sync_message(
            wa_catalogue_service.sync_catalogue(settings, g.tenant_id, channel, force=True))

    return _wa_catalogue_action(work, "Sync finished.")


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/catalogue/whatsapp/sending")
@owner_required
def whatsapp_catalogue_sending(tenant_id):
    settings = context().settings
    enabled = request.form.get("enabled") == "1"
    return _wa_catalogue_action(
        lambda ch: wa_catalogue_service.set_send_enabled(settings, g.tenant_id, str(ch["id"]), enabled),
        "Customers now get product cards." if enabled else "Customers get the text lists again.")


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/catalogue/whatsapp/visibility")
@owner_required
def whatsapp_catalogue_visibility(tenant_id):
    """"Show catalogue in WhatsApp": the ONLY place a Meta commerce setting is changed, and only
    because the owner pressed this button."""
    settings = context().settings
    visible = request.form.get("visible") == "1"
    return _wa_catalogue_action(
        lambda ch: wa_catalogue_service.set_catalogue_visible(settings, g.tenant_id, ch, visible),
        "The catalogue button and cart are now shown in WhatsApp." if visible
        else "The catalogue button and cart are now hidden in WhatsApp.")

@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/catalogue/products/<uuid:product_id>/image")
@owner_required
def catalogue_product_image(tenant_id, product_id):
    """Owner sets or clears one product's photo link (T1054); nothing else on the product changes."""
    try:
        link = catalogue_service.set_product_image(
            context().settings, g.tenant_id, str(product_id), request.form.get("image_url"))
    except ServiceError as error:
        flash(error.message, "error")
    else:
        flash("Photo saved." if link else "Photo removed.")
    return redirect(url_for("tenant_dashboard.catalogue", tenant_id=g.tenant_id))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/catalogue/products/<uuid:product_id>/whatsapp-catalogue")
@owner_required
def catalogue_product_whatsapp(tenant_id, product_id):
    """T1090: the owner switches one product in or out of the WhatsApp catalogue. Samma AI, the text
    menu and quotations keep offering it; only the next sync and product cards change."""
    include = request.form.get("whatsapp_catalogue") == "1"
    try:
        catalogue_service.set_whatsapp_catalogue(
            context().settings, g.tenant_id, str(product_id), include)
    except ServiceError as error:
        if error.status == 404:
            abort(404)
        flash(error.message, "error")
    else:
        flash("This product will be included in your WhatsApp catalogue at the next sync." if include
              else "This product will not be sent to your WhatsApp catalogue. "
                   "Customers still see it in the menu and from Samma AI.")
    return redirect(url_for("tenant_dashboard.catalogue", tenant_id=g.tenant_id))


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/enquiries")
@member_required
def enquiries(tenant_id):
    page = _page_arg()
    settings = context().settings
    lead_state = _lead_state(settings)
    rows, total = customers_service.list_customers(
        settings, g.tenant_id, page=page, hide_simulator=True, lead=lead_state == "on")
    return render_template(
        "tenant/enquiries.html", rows=rows, total=total, page=page, page_size=20,
        fmt_time=_time_formatter(_tenant_zone(settings)), lead_state=lead_state,
    )


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/enquiries/<uuid:customer_id>")
@member_required
def customer_detail(tenant_id, customer_id):
    customer_id = str(customer_id)
    customer = customers_service.get_customer(
        context().settings, g.tenant_id, customer_id
    )
    if customer is None:
        abort(404)
    conversations, _ = customers_service.list_conversations(
        context().settings, g.tenant_id, customer_id=customer_id
    )
    zone = _tenant_zone(context().settings)
    return render_template(
        "tenant/enquiry_detail.html", customer=customer, conversations=conversations,
        identifiers=identity_service.load_identifiers(
            context().settings, g.tenant_id, customer_id),
        fmt_time=_time_formatter(zone), bookings_card=_try_bookings(
            bookings_service.customer_bookings, customer_id), when=_when_formatter(zone),
    )


@tenant_dashboard_bp.get(
    "/t/<uuid:tenant_id>/enquiries/<uuid:customer_id>/conversations/<uuid:conversation_id>"
)
@member_required
def conversation_detail(tenant_id, customer_id, conversation_id):
    customer_id = str(customer_id)
    conversation_id = str(conversation_id)
    conversation = customers_service.get_conversation(
        context().settings, g.tenant_id, conversation_id
    )
    # A conversation may only be viewed under its own customer, and only inside
    # this tenant (RLS already returns None for other tenants' rows).
    if conversation is None or str(conversation.get("customer_id")) != customer_id:
        abort(404)
    messages, _older = customers_service.latest_messages(
        context().settings, g.tenant_id, conversation_id, limit=MESSAGE_PAGE
    )
    return render_template(
        "tenant/conversation_detail.html", conversation=conversation, messages=messages,
        fmt_time=_time_formatter(_tenant_zone(context().settings)),
    )


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/quotations")
@member_required
def quotations(tenant_id):
    page = _page_arg()
    settings = context().settings
    rows = quotations_service.list_quotations(
        settings, g.tenant_id,
        limit=LIST_PAGE_SIZE + 1, offset=(page - 1) * LIST_PAGE_SIZE)
    has_next = len(rows) > LIST_PAGE_SIZE
    rows = rows[:LIST_PAGE_SIZE]
    # T1061: the follow-up card and the Items column. Both are extras: a failure here
    # shows the plain list, never an error page.
    card = items = None
    try:
        card = quotation_settings_service.card(settings, g.tenant_id)
        items = quotation_settings_service.items_summary(settings, g.tenant_id, [r["id"] for r in rows])
    except Exception:  # noqa: BLE001
        logging.getLogger("platform_admin.tenant_dashboard").warning("quotation follow-up card failed")
    try:
        card_lock = quotation_settings_service.plan_lock(settings, g.tenant_id)
    except Exception:  # noqa: BLE001
        card_lock = None
    today = datetime.now(timezone.utc).date()
    return render_template(
        "tenant/quotations.html", rows=rows,
        labels=saas_quotations.LIFECYCLE_LABELS, page=page, has_next=has_next,
        endpoint="tenant_dashboard.quotations", card=card, card_lock=card_lock, items=items or {},
        is_owner=g.get("tenant_role") == "owner", today=today,
        sending_enabled=settings.whatsapp_send_enabled,
    )


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/quotations/followup-settings")
@owner_required
def quotation_followup_settings(tenant_id):
    """The one follow-up choice (T1061): same settings the Automations page wrote."""
    try:
        message = quotation_settings_service.save_card(
            context().settings, g.tenant_id, str(g.tenant_user_id), request.form)
    except ServiceError as error:
        flash(error.message, "error")
    else:
        flash(message)
    return redirect(url_for("tenant_dashboard.quotations", tenant_id=g.tenant_id))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/quotations/<uuid:quotation_id>/follow-up")
@member_required
def quotation_follow_up_now(tenant_id, quotation_id):
    """"Follow up now" on one open quotation (manual mode)."""
    try:
        result = quotation_settings_service.follow_up_now(
            context().settings, g.tenant_id, str(g.tenant_user_id), str(quotation_id))
    except ServiceError as error:
        flash(error.message, "error")
    else:
        if result["outcome"] == "sent":
            flash("Follow-up sent.")
        elif result["outcome"] == "failed":
            flash("The follow-up could not be sent. Use Open chat to message the customer.", "error")
        else:
            flash("WhatsApp did not confirm the follow-up. Check the chat before sending again.", "error")
    return redirect(url_for("tenant_dashboard.quotations", tenant_id=g.tenant_id))


def _quotation_delivery(settings, quotation_id: str) -> tuple[dict, list[dict]]:
    overview = saas_quotations.delivery_overview(settings, g.tenant_id, [quotation_id])
    attempts = saas_quotations.list_deliveries(settings, g.tenant_id, quotation_id)
    return overview.get(quotation_id) or {}, attempts


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/quotations/<uuid:quotation_id>")
@member_required
def quotation_detail(tenant_id, quotation_id):
    settings = context().settings
    quotation = quotations_service.get_quotation(settings, g.tenant_id, str(quotation_id))
    delivery, attempts = _quotation_delivery(settings, quotation["id"])
    lifecycle = saas_quotations.lifecycle_status(
        expiry_date=quotation["expiry_date"],
        delivery_status=delivery.get("delivery_status"),
    )
    return render_template(
        "tenant/quotation_detail.html",
        quotation=quotation,
        delivery=delivery,
        attempts=attempts,
        lifecycle=lifecycle,
        lifecycle_label=saas_quotations.LIFECYCLE_LABELS[lifecycle],
        can_resend=_can_resend(quotation, delivery),
        resend_key=str(uuid.uuid4()),
        sending_enabled=settings.whatsapp_send_enabled,
    )


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/quotations/<uuid:quotation_id>/pdf")
@member_required
def quotation_pdf(tenant_id, quotation_id):
    """View (inline) or download (``?download=1``) the stored quotation PDF.

    Members of this tenant only (owner and staff); another tenant's id is a 404 because
    every read is scoped by ``app.current_tenant_id()``. The stored document is served,
    so staff see exactly what the customer was sent.
    """
    quotation, pdf = quotations_service.document_for(
        context().settings, g.tenant_id, str(quotation_id)
    )
    response = send_file(
        io.BytesIO(pdf),
        mimetype="application/pdf",
        as_attachment=request.args.get("download") == "1",
        download_name=f"{quotation['quotation_number']}.pdf",
        max_age=0,
    )
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _can_resend(quotation: dict, delivery: dict) -> bool:
    """Only a WhatsApp quotation whose latest attempt DEFINITELY failed and that was
    never sent. A pending or uncertain attempt is never resent from the dashboard."""
    return (
        quotation.get("source") == "whatsapp"
        and bool(quotation.get("customer_wa_id"))
        and bool(delivery)
        and delivery.get("delivery_status") == "failed"
    )


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/quotations/<uuid:quotation_id>/resend")
@member_required
def quotation_resend(tenant_id, quotation_id):
    settings = context().settings
    if not settings.whatsapp_send_enabled:
        raise ServiceError(owner_text.SENDING_PAUSED, 503)
    try:
        resend_key = str(uuid.UUID(request.form.get("resend_key") or ""))
    except ValueError:
        raise ServiceError("This resend request is not valid. Reload the page.", 400) from None
    quotation = quotations_service.get_quotation(settings, g.tenant_id, str(quotation_id))
    delivery, attempts = _quotation_delivery(settings, quotation["id"])
    if not _can_resend(quotation, delivery):
        raise ServiceError(
            "Only a quotation whose last send definitely failed can be resent. If the "
            "outcome is unknown, check with the customer before sending again.",
            409,
        )
    latest = attempts[0] if attempts else {}
    conversation_id = latest.get("conversation_id")
    channel_id = latest.get("channel_id")
    channel = (
        whatsapp_service.get_channel(settings, g.tenant_id, str(channel_id))
        if channel_id else None
    )
    if not conversation_id or channel is None or not channel.get("phone_number_id"):
        raise ServiceError("This quotation is not linked to a WhatsApp conversation.", 409)
    from . import _deliver_quotation_pdf  # noqa: PLC0415 - avoid a circular import

    outcome = _deliver_quotation_pdf(
        settings,
        tenant_id=g.tenant_id,
        channel=channel,
        channel_id=str(channel_id),
        conversation={"id": str(conversation_id)},
        customer_key=str(quotation["customer_wa_id"]),
        quotation=quotation,
        inbound_message_id=resend_key,
        idempotency_key=f"staff-resend:{resend_key}",
        caption=f"Quotation {quotation['quotation_number']}",
        sender_type="staff",
    )
    messages = {
        "sent": ("Quotation sent on WhatsApp.", "success"),
        "already": ("This resend was already processed.", "info"),
        "uncertain": (
            "WhatsApp did not confirm the send. It will not be retried automatically; "
            "check with the customer.",
            "error",
        ),
    }
    text, category = messages.get(
        outcome.get("outcome"), ("The quotation could not be sent.", "error")
    )
    flash(text, category)
    return redirect(
        url_for("tenant_dashboard.quotation_detail", tenant_id=g.tenant_id,
                quotation_id=quotation_id)
    )


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/handovers")
@member_required
def handovers(tenant_id):
    """Requests for a person are handled in the chat itself; old links open Chats > Needs you."""
    return redirect(url_for("tenant_dashboard.inbox", tenant_id=g.tenant_id, view="needs_you"))


def _usage_summary() -> dict | None:
    """The Usage card data (plan, limits, used this month, reset date), or None when it cannot be
    read: the page it sits on must open regardless."""
    try:
        return usage.summary(g.tenant_id, context().settings.app_database_url)
    except Exception:  # noqa: BLE001
        logging.getLogger("platform_admin.tenant_dashboard").warning("usage summary failed")
        return None


def _usage_warnings(data: dict | None) -> list[dict]:
    """Soft-limit notices (80% and 100%) for OWNERS only; nothing is ever blocked."""
    if not data or not data.get("enforced") or g.get("tenant_role") != "owner":
        return []
    return usage.warnings(data)


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/settings")
@owner_required
def settings(tenant_id):
    profile = tenants_service.get_profile(context().settings, g.tenant_id)
    usage_data = _usage_summary()
    return render_template("tenant/settings.html", profile=profile, usage=usage_data,
                           usage_warnings=_usage_warnings(usage_data),
                           push=push_card_context(g.tenant_id))


# -- Customer feedback from WhatsApp reactions (T1035): open to every plan -------------------------
@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/insights/feedback")
@member_required
def insights_feedback(tenant_id):
    """👍 / 👎 / other-emoji counts per message kind for the last 30 or 90 days, and the 👎 list."""
    settings = context().settings
    days = feedback_service.resolve_days(request.args.get("days"))
    data = feedback_service.summary(settings, g.tenant_id, days)
    zone = _tenant_zone(settings)
    for item in data["downs"]:
        at = item["at"]
        item["when"] = at.astimezone(zone).strftime("%d %b %Y, %H:%M") if at else ""
    configuration = (menu_service.load_document(settings, g.tenant_id) or {}).get("configuration")
    return render_template(
        "tenant/insights_feedback.html", data=data, windows=feedback_service.WINDOWS,
        prompt_on=feedback_service.prompt_enabled(configuration),
        prompt_label=feedback_service.SETTING_LABEL, prompt_line=feedback_service.PROMPT_LINE)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/insights/feedback/prompt")
@owner_required
def insights_feedback_prompt(tenant_id):
    """Owner switch for the optional line on order and booking confirmations (off by default)."""
    enabled = request.form.get("enabled") == "1"
    try:
        feedback_service.set_prompt_enabled(context().settings, g.tenant_id, enabled)
    except Exception:  # noqa: BLE001 - say so; nothing changed
        logging.getLogger("platform_admin.tenant_dashboard").warning("feedback prompt save failed")
        flash("The setting could not be saved. Please try again.", "error")
        return redirect(url_for("tenant_dashboard.insights_feedback", tenant_id=g.tenant_id))
    flash("The feedback line is on." if enabled else "The feedback line is off.")
    return redirect(url_for("tenant_dashboard.insights_feedback", tenant_id=g.tenant_id))


# -- Bot quality (AI Quality policy v1, decision F): tenant OWNERS only ------------------------
# owner_required re-checks active owner membership in the database on every request; the
# service then checks the separate request/view permissions, and RLS keeps every read inside
# this tenant (another tenant's evaluation id is simply not found).
def _quality_overview(status: int = 200):
    data = quality_service.overview(context().settings, g.tenant_id, g.tenant_role)
    try:
        assistant = assistant_summary.summary(context().settings, g.tenant_id)
    except Exception:  # noqa: BLE001 - the evaluations below must still render
        logging.getLogger("platform_admin.tenant_dashboard").warning("assistant summary failed")
        assistant = None
    return render_template("tenant/bot_quality.html", data=data, assistant=assistant), status


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bot-quality")
@owner_required
def bot_quality(tenant_id):
    return _quality_overview()


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bot-quality/evaluate")
@owner_required
def bot_quality_request(tenant_id):
    try:
        version_id = str(uuid.UUID(request.form.get("version_id") or ""))
    except ValueError:
        raise ServiceError("Choose a bot version to evaluate.", 400) from None
    try:
        evaluation_id = quality_service.request_evaluation(
            context().settings, g.tenant_user_id, g.tenant_id, version_id, g.tenant_role)
    except ServiceError as error:
        if error.status != 429:
            raise
        flash(error.message, "error")
        return _quality_overview(429)
    flash("Evaluation requested. It runs in the background and takes a few minutes.", "success")
    return redirect(url_for("tenant_dashboard.bot_quality_report", tenant_id=g.tenant_id,
                            evaluation_id=evaluation_id))


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bot-quality/evaluations/<uuid:evaluation_id>")
@owner_required
def bot_quality_report(tenant_id, evaluation_id):
    try:
        ev = quality_service.report(context().settings, g.tenant_id, str(evaluation_id), g.tenant_role)
    except ServiceError as error:
        if error.status == 403:
            raise
        abort(404)
    return render_template("tenant/bot_quality_report.html", ev=ev, portal="owner")


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bot-quality/compare")
@owner_required
def bot_quality_compare(tenant_id):
    try:
        before = str(uuid.UUID(request.args.get("before") or ""))
        after = str(uuid.UUID(request.args.get("after") or ""))
    except ValueError:
        abort(404)
    try:
        diff = quality_service.compare(context().settings, g.tenant_id, before, after, g.tenant_role)
    except ServiceError as error:
        if error.status == 403:
            raise
        abort(404)
    return render_template("tenant/bot_quality_compare.html", diff=diff, portal="owner")


def _safe(label: str, work, default):
    """Run an optional read for the chat workspace. Anything that fails degrades to ``default``
    (and is logged without customer data): the chat itself must still open."""
    try:
        return work()
    except Exception:  # noqa: BLE001
        logging.getLogger("platform_admin.tenant_dashboard").warning(
            "chat workspace: %s unavailable", label)
        return default


def _connection_state(settings) -> dict:
    """Is a WhatsApp number connected, and which one? ``connected`` is None when unknown."""
    channels = _safe("whatsapp channels", lambda: customers_service.channel_summary(
        settings, g.tenant_id), None)
    if channels is None:
        return {"connected": None, "number": "", "wa_link": ""}
    active = [c for c in channels if c.get("status") == "active"]
    if not active:
        return {"connected": False, "number": "", "wa_link": ""}
    number = str(active[0].get("display_phone_number") or "").strip()
    digits = "".join(ch for ch in number if ch.isdigit())
    return {"connected": True, "number": number,
            "wa_link": f"https://wa.me/{digits}" if len(digits) >= 8 else ""}


def _newest_live_time(messages: list):
    """Received time of the newest message shown that is not imported history (None if none)."""
    for message in reversed(messages):
        if (message.get("payload") or {}).get("imported_from") == "history":
            continue
        return message.get("received_at")
    return None


def _waiting_in(messages: list) -> int:
    """Customer messages after our last outbound one among the loaded messages."""
    count = 0
    for message in reversed(messages):
        if message.get("direction") == "outbound":
            break
        if message.get("direction") == "inbound":
            count += 1
    return count


#: The regions of the chat workspace that live updates refresh (templates/tenant/_inbox_regions.html).
INBOX_REGIONS = ("count", "chips", "archived", "list", "top", "items", "log", "composer", "placeholder")
_CSRF_VALUE = re.compile(r'(name="csrf_token" value=")[^"]*')
_HAVE_ENTRY = re.compile(r"^([a-z]+)=([0-9a-f]{12})$")
#: Query values that change what the inbox shows (so they are part of the ETag).
_INBOX_VIEW_ARGS = ("q", "status", "view", "page", "before")
#: Lead qualification (T1036) view arguments. Part of the ETag only when present, so the marker of
#: a view that does not use them is exactly what it was before the feature existed.
_LEAD_VIEW_ARGS = ("temp", "sort")


def _render_part(template: str, **values) -> str:
    """Render a part of the chat workspace WITHOUT the app-wide template context processors.

    ``render_template`` runs them on every call and they read the business name, the bookings tab
    and the unread badge for the app shell: ~8 extra connections on a cold cache for markup that
    has no shell. The parts use only ``g`` (tenant id), ``request`` and Jinja globals (``url_for``,
    ``csrf_token``), which are passed here explicitly.
    """
    return current_app.jinja_env.get_template(template).render(g=g, request=request, **values)


_ITEM_START, _ITEM_END = "<!--k-->", "<!--/k-->"
_ROOT_TAG = re.compile(r"^<([A-Za-z][A-Za-z0-9]*)")
_HELD_KEY = re.compile(r"^[0-9a-f]{8}$")
#: A chat row's last-message preview (message content). Fragments never carry it; see _redact_previews.
_PREVIEW = re.compile(r'(<span class="thread-preview">)(?:<span class="you">You: </span>)?[^<]*(</span>)')


def _redact_previews(text: str) -> str:
    """Empty every chat-row preview. Items are keyed and hashed in this form on BOTH the full page and
    the fragment, so a row the browser holds is recognised whichever way it arrived."""
    return _PREVIEW.sub(r"\1\2", text)
MAX_HELD_KEYS = 400


def _keyed(text: str, redact: bool = False):
    """Split a region into ``(head, [(key, html), ...], tail)`` at its item markers.

    Each item (a chat row, a message, a day divider) gets ``data-k`` = a short hash of its own
    markup, so a browser that already holds an item can be told "same as yours" instead of being
    sent it again. ``redact`` drops chat-row previews from the markup (the key never covers them).
    ``None`` when the region has no items (an empty-state screen): it stays whole.
    """
    if _ITEM_START not in text:
        return None
    head, _, rest = text.partition(_ITEM_START)
    body, _, tail = rest.rpartition(_ITEM_END)
    items = []
    for chunk in body.split(_ITEM_START):
        chunk = chunk.strip()
        if not chunk:
            continue
        plain = _redact_previews(chunk)
        key = hashlib.sha256(plain.encode()).hexdigest()[:8]
        keyed, count = _ROOT_TAG.subn(lambda m: f'<{m.group(1)} data-k="{key}"', plain if redact else chunk, 1)
        if not count:
            return None
        items.append((key, keyed))
    return head.strip(), items, tail.strip()


def _render_regions(page_context: dict, skip=(), redact: bool = False) -> tuple[dict, dict, dict]:
    """Render each refreshable region once: ``(html, content hash, keyed items)`` by name.

    The hash ignores the masked CSRF token (it differs on every render), so an unchanged region
    keeps its hash and is not sent again. ``redact`` (fragments) leaves chat-row previews out of the
    markup: message text goes only to the open chat's log; the hash never covers previews. Empty regions (no chat open, ...) are left out.
    """
    html: dict = {}
    hashes: dict = {}
    parts: dict = {}
    for name in INBOX_REGIONS:
        if name in skip:
            continue
        text = _render_part("tenant/_inbox_regions.html", region=name, **page_context).strip()
        keyed = _keyed(text, redact)
        if keyed is not None:
            head, items, tail = keyed
            text = head + "".join(item for _, item in items) + tail
            parts[name] = keyed
        else:
            text = text.replace(_ITEM_START, "").replace(_ITEM_END, "")
        if not text:
            continue
        html[name] = text
        hashes[name] = hashlib.sha256(_CSRF_VALUE.sub(r"\1", _redact_previews(text)).encode()).hexdigest()[:12]
    return html, hashes, parts


def _delta(keyed, held: Counter) -> str:
    """The region with items the browser already holds replaced by ``<i data-k data-same>``."""
    head, items, tail = keyed
    held = Counter(held)  # a copy: each held item can stand in for one occurrence
    out = []
    for key, item in items:
        if held[key] > 0:
            held[key] -= 1
            out.append(f'<i data-k="{key}" data-same></i>')
        else:
            out.append(item)
    return head + "".join(out) + tail


def _parse_held(header: str | None) -> Counter:
    """``X-Inbox-Keys: 1a2b3c4d,...``: the items the browser holds (with repeats)."""
    keys = [k.strip() for k in (header or "").split(",")[:MAX_HELD_KEYS]]
    return Counter(k for k in keys if _HELD_KEY.match(k))


def _inbox_etag(signature: str, selected_id: str | None, settings) -> str:
    """The change marker for this exact view: activity signature + chat + filters + send switch."""
    parts = [signature, selected_id or "", "1" if settings.whatsapp_send_enabled else "0",
             "o" if _is_owner() else "s"]
    parts.extend(request.args.get(key, "") for key in _INBOX_VIEW_ARGS)
    parts.extend(f"{key}={request.args[key]}" for key in _LEAD_VIEW_ARGS if request.args.get(key))
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:24]


def _parse_have(header: str | None) -> dict:
    """``X-Inbox-Have: list=0123456789ab,log=...``: the region hashes the browser already shows."""
    have = {}
    for entry in (header or "").split(",")[: len(INBOX_REGIONS)]:
        match = _HAVE_ENTRY.match(entry.strip())
        if match and match.group(1) in INBOX_REGIONS:
            have[match.group(1)] = match.group(2)
    return have


def _mark_opened_chat_read(settings, page_context: dict) -> None:
    """T1053: the business opened this chat, so store that it is read (shared by the whole team).

    Called only for a chat a user opened (the full page, or the live refresh of the open chat), never
    for list polling, search, a "load earlier" page or the platform admin pages. It is the write a
    read-only request makes, so it runs on its own connection AFTER the page's data was read, and only
    when the shared rule lists the chat as unread (an already-read chat costs nothing). The stored
    time is the newest live message the page SHOWED, not now(): a message that arrives meanwhile
    stays unread. A failure never breaks the page: the chat then stays unread until the next open."""
    up_to = page_context.get("read_up_to")
    selected = page_context.get("selected")
    if selected is None or up_to is None or not page_context.get("selected_unread"):
        return
    try:
        with outside_shared_scope():
            customers_service.mark_conversation_read(
                settings, g.tenant_id, str(selected["id"]), g.get("tenant_user_id"), up_to)
        _UNREAD_CACHE.pop(str(g.tenant_id), None)   # the shell badge of the next page is fresh
    except Exception:  # noqa: BLE001 - read state is a convenience, the chat must still open
        logging.getLogger("platform_admin.tenant_dashboard").warning("storing the read mark failed")


def _render_inbox(selected_id: str | None):
    """The chat workspace. Authorisation (membership) has already run in the route decorator.

    The tenant reads of the page share ONE read-only tenant transaction (T1026-F3): the same role
    check and ``app.current_tenant_id()`` context as before, one SAVEPOINT per read, so an optional
    panel that fails still degrades to its default alone. Rendering happens after the scope has
    closed; nothing is kept for the next request.
    """
    settings = context().settings
    with shared_tenant_scope(g.tenant_id, settings.app_database_url):
        page_context = _inbox_context(settings, selected_id)
    _mark_opened_chat_read(settings, page_context)
    html, hashes, _ = _render_regions(page_context)
    page_context["regions"] = {name: Markup(html.get(name, "")) for name in INBOX_REGIONS}
    page_context["region_hashes"] = ",".join(f"{name}={value}" for name, value in hashes.items())
    page_context["etag"] = _inbox_etag(page_context["signature"], selected_id, settings)
    return render_template("tenant/inbox.html", **page_context)


def _lead_state(settings) -> str:
    """``off`` | ``locked`` | ``on`` for this request (lead qualification, T1036). ``off`` leaves every
    screen exactly as it was; the answer is cached for the request."""
    cached = g.get("_lead_state")
    if cached is not None:
        return cached
    state = lead_qualification.ui_state(g.tenant_id, settings.app_database_url)
    g._lead_state = state
    return state


def _inbox_context(settings, selected_id: str | None, *, fragment: bool = False,
                   signature: str | None = None) -> dict:
    """The page data. ``fragment`` leaves out what only the info panel shows (consent, identifiers,
    the shell's bookings state); ``signature`` reuses a marker the caller already read."""
    search = (request.args.get("q") or "").strip() or None
    status = (request.args.get("status") or "").strip() or None
    view = (request.args.get("view") or "").strip() or None
    page = _page_arg()
    lead_state = _lead_state(settings)
    temp = sort = None
    if lead_state == "on":
        temp = (request.args.get("temp") or "").strip().lower() or None
        if temp not in (None, "hot", "warm", "cold"):
            raise ServiceError("Unknown conversation filter.", 400)
        sort = "hot" if (request.args.get("sort") or "").strip().lower() == "hot" else None
    threads, total = customers_service.inbox_threads(
        settings,
        g.tenant_id,
        search=search,
        status=status,
        view=view,
        page=page,
        hide_simulator=True,
        exclude_archived=True,
        **({"lead": True, "temperature": temp, "hot_first": sort == "hot"}
           if lead_state == "on" else {}),
    )
    zone = _tenant_zone(settings)
    now = datetime.now(timezone.utc)
    # T1104: why each chat needs the business, for the whole page in a fixed number of statements
    # (never one per chat). A failure shows the chats without reasons; it never hides them.
    lead_on = lead_state == "on"
    wanted = [str(t["id"]) for t in threads] + ([selected_id] if selected_id else [])
    open_items = _safe("attention items", lambda: attention_service.for_conversations(
        settings, g.tenant_id, wanted, lead_on=lead_on), {}) if wanted else {}
    for thread in threads:
        thread["indicator"] = conversation_control.indicator(
            thread.get("ai_mode"), thread.get("needs_attention")
        )
        thread.update(chat_view.thread_view(
            thread, zone=zone, now=now, indicator=thread["indicator"],
            attention=open_items.get(str(thread["id"]))))
    selected = None
    messages: list = []
    older = None
    customer = None
    indicator = None
    upcoming_booking = None
    before = (request.args.get("before") or "").strip() or None
    if selected_id is not None:
        # Cross-tenant ids return None here and on the message queries: 404, never data.
        selected = customers_service.get_conversation(settings, g.tenant_id, selected_id)
        if selected is None:
            abort(404)
        # The NEWEST messages, oldest-first on screen; "Load earlier" pages backwards.
        messages, older = customers_service.latest_messages(
            settings, g.tenant_id, selected_id, limit=MESSAGE_PAGE, before=before
        )
        customer = customers_service.get_customer(
            settings, g.tenant_id, str(selected["customer_id"])
        )
        indicator = conversation_control.indicator(
            selected.get("ai_mode"), selected.get("needs_attention")
        )
        if customer is not None:
            upcoming_booking = _try_bookings(
                bookings_service.next_booking_for_customer, str(customer["id"]))
    if signature is None:
        signature = customers_service.inbox_signature(settings, g.tenant_id, selected_id,
                                                      lead=lead_on)
    counts = _safe("inbox counts", lambda: customers_service.inbox_counts(
        settings, g.tenant_id, lead=lead_on), None)
    filtered = bool(search or status or view or temp)
    if counts is not None:
        no_messages = counts["total"] == 0
    else:
        no_messages = total == 0 and not filtered
    chat = {}
    read_up_to = None
    selected_unread = False
    if selected is not None:
        # Opening a chat clears its dot on screen at once; with migration 0073 the read mark is
        # also stored (see _mark_opened_chat_read), without it this is the only effect.
        waiting = _waiting_in(messages)
        if not before:     # a "load earlier" page is not the newest messages: it marks nothing
            read_up_to = _newest_live_time(messages)
            if read_up_to is not None and customers_service.read_marks_known():
                selected_unread = bool(_safe(
                    "unread state", lambda: customers_service.conversation_is_unread(
                        settings, g.tenant_id, str(selected_id)), False))
        for thread in threads:
            if thread["id"] == selected["id"]:
                thread["unread"] = 0
        window = _safe("24-hour window", lambda: templates_service.window_state(
            settings, g.tenant_id, selected_id), None)
        wa_id = str((customer or {}).get("wa_id") or "")
        records = _safe("customer records", lambda: customers_service.recent_records(
            settings, g.tenant_id, wa_id), {"orders": [], "quotations": []}) if wa_id else {
            "orders": [], "quotations": []}
        bookings_card = _try_bookings(bookings_service.customer_bookings, str(customer["id"])) \
            if customer is not None else None
        events = _safe("conversation events", lambda: customers_service.conversation_events(
            settings, g.tenant_id, selected_id), [])
        extra = [{"text": f"Quotation {q['quotation_number']} created", "at": q["created_at"]}
                 for q in records["quotations"]]
        if bookings_card:
            for booking in bookings_card.get("upcoming", []) + bookings_card.get("history", []):
                if booking.get("created_at"):
                    extra.append({"text": f"Booking created: {booking.get('service_name') or 'Booking'}",
                                  "at": booking["created_at"]})
        chat = {
            "timeline": chat_view.build_timeline(
                messages, zone=zone, now=now, events=events, extra_chips=extra,
                event_labels=customers_service.EVENT_CHIP_LABELS),
            "window_open": True if window is None else bool(window["open"]),
            "name": chat_view.display_name(
                (customer or {}).get("name"), (customer or {}).get("wa_id")),
            "consent": _safe("consent", lambda: templates_service.consent_state(
                settings, g.tenant_id, str(customer["id"])), {}) if customer and not fragment else {},
            "identifiers": _safe("identifiers", lambda: identity_service.load_identifiers(
                settings, g.tenant_id, str(customer["id"])), None) if customer and not fragment else None,
            "records": records,
            "bookings_card": bookings_card,
            "waiting": waiting,
        }
        if lead_state == "on" and customer is not None and not fragment:
            chat["lead"] = _safe("lead profile", lambda: _lead_profile(settings, str(customer["id"])),
                                 None)
        if lead_state == "on" and customer is not None:
            chat["hot_alert_sent_at"] = _safe(
                "hot lead alert chip", lambda: _hot_alert_sent_at(settings, str(customer["id"])), None)
        if lead_state == "on" and not fragment:
            chat["lead_alerts"] = _safe("lead alert setting", lambda: _lead_alert_setting(settings),
                                        {"enabled": False, "has_contact": False})
        chat["initials"] = chat_view.initials(chat["name"])
        chat["masked_id"] = identity_service.mask_identifier(wa_id)
    # The count was read before the mark is stored, so the open chat is taken out of it here, on
    # screen: with 0073 only when the shared rule counted it, without 0073 when it is waiting.
    if customers_service.read_marks_known():
        on_screen = 1 if selected_unread else 0
    else:
        on_screen = 1 if chat.get("waiting") else 0
    unread_total = max(0, counts["unread"] - on_screen) if counts else 0
    if counts is not None:
        # The badge in the shell is the same figure (same query, same tenant, same request):
        # reuse it for this request only instead of opening another connection for it.
        g.chat_unread_override = (str(g.tenant_id), counts["unread"])
    # Fill the shell's per-process display cache now, on this connection, instead of on a new one
    # while the template renders (same cache, same 30 s rule; a failure hides the area as before).
    if not fragment:
        _bookings_state(g.tenant_id)
    chips = []
    for key, label, params in chat_view.CHIPS:
        chips.append({"key": key, "label": label, "params": params})
    active = chat_view.active_chip(view, status)
    connection = _connection_state(settings) if no_messages else None
    return dict(
        threads=threads,
        total=total,
        page=page,
        page_size=20,
        selected=selected,
        messages=messages,
        older=older,
        before=before,
        customer=customer,
        indicator=indicator,
        attention_items=open_items.get(str(selected_id), []) if selected_id else [],
        needs_total=int(counts.get("needs") or 0) if counts else 0,
        indicator_labels=conversation_control.INDICATOR_LABELS,
        search=search,
        status=status,
        view=view,
        signature=signature,
        fmt_time=_time_formatter(zone),
        upcoming_booking=upcoming_booking,
        when=_when_formatter(zone),
        sending_enabled=settings.whatsapp_send_enabled,
        chat=chat,
        chips=chips,
        active_chip=active,
        counts=counts,
        no_messages=no_messages,
        filtered=filtered,
        connection=connection,
        is_owner=_is_owner(),
        unread_total=unread_total,
        read_marks=customers_service.read_marks_known(),
        read_up_to=read_up_to,
        selected_unread=selected_unread,
        empty_filter=chat_view.EMPTY_FILTER_TEXT.get(active),
        lead_state=lead_state,
        temp=temp,
        sort=sort,
        lead_stages=[(key, lead_qualification.STAGE_LABELS[key]) for key in lead_qualification.STAGES],
        lead_required_plan=plans.definition_for(plans.cheapest_plan_for(plans.LEAD_QUALIFICATION)).name,
    )


def _hot_alert_sent_at(settings, customer_id: str):
    with tenant_transaction(g.tenant_id, settings.app_database_url) as cursor:
        return lead_qualification.alert_sent_at(cursor, customer_id)


def _lead_alert_setting(settings) -> dict:
    """The Hot lead alert checkbox state: the stored setting (missing = off) and whether a handover
    contact exists (the same numbers the handover alert goes to)."""
    with tenant_transaction(g.tenant_id, settings.app_database_url) as cursor:
        cursor.execute("select configuration, business_rules from public.tenant_settings "
                       "where tenant_id = app.current_tenant_id()")
        row = cursor.fetchone()
    configuration, rules = (row or (None, None))
    document = {"configuration": configuration or {}, "business_rules": rules or {}}
    return {"enabled": lead_qualification.hot_alerts_enabled(configuration),
            "has_contact": bool(handover_service.staff_numbers(document))}


def _lead_profile(settings, customer_id: str):
    with tenant_transaction(g.tenant_id, settings.app_database_url) as cursor:
        return lead_qualification.get_profile(cursor, customer_id)


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/inbox")
@member_required
def inbox(tenant_id):
    return _render_inbox(None)


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/inbox/<uuid:conversation_id>")
@member_required
def inbox_conversation(tenant_id, conversation_id):
    return _render_inbox(str(conversation_id))


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/inbox/updates")
@member_required
def inbox_updates(tenant_id):
    """Polling endpoint: a change marker only (no message content, no PII)."""
    conversation_id = (request.args.get("c") or "").strip() or None
    if conversation_id is not None:
        try:
            conversation_id = str(uuid.UUID(conversation_id))
        except ValueError:
            abort(400)
    signature = customers_service.inbox_signature(
        context().settings, g.tenant_id, conversation_id
    )
    response = jsonify(signature=signature)
    response.headers["Cache-Control"] = "no-store"
    return response


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/inbox/fragment")
@member_required_shared
def inbox_fragment(tenant_id):
    """Live refresh (T1030): only the regions of the chat workspace that changed.

    ONE database connection for the whole request (membership included). The client sends the
    ETag it last saw (``If-None-Match``) and the hashes of the regions it shows (``X-Inbox-Have``).
    Nothing changed: 304, no template is rendered. Otherwise a fragment with just the regions whose
    content differs: no shell, layout, side panel or script. The message log is only ever part of
    the answer for the open chat (``?c=``), which must belong to this tenant (else 404). Never
    cached; any form in it carries a masked CSRF token like a full page.
    """
    settings = context().settings
    selected_id = (request.args.get("c") or "").strip() or None
    if selected_id is not None:
        try:
            selected_id = str(uuid.UUID(selected_id))
        except ValueError:
            abort(400)
        if not customers_service.conversation_exists(settings, g.tenant_id, selected_id):
            abort(404)  # another tenant's id looks exactly like a missing one
    signature = customers_service.inbox_signature(settings, g.tenant_id, selected_id,
                                                  lead=_lead_state(settings) == "on")
    etag = _inbox_etag(signature, selected_id, settings)
    if request.if_none_match.contains_weak(etag):
        response = make_response("", 304)
        response.set_etag(etag)
        response.headers["Cache-Control"] = "no-store"
        return response
    skip = ("log",) if request.args.get("before") else ()  # a paged-back view keeps its own log
    page_context = _inbox_context(settings, selected_id, fragment=True, signature=signature)
    _mark_opened_chat_read(settings, page_context)  # the open chat shows a newer message: read too
    html, hashes, parts = _render_regions(page_context, skip=skip, redact=True)
    have = _parse_have(request.headers.get("X-Inbox-Have"))
    held = _parse_held(request.headers.get("X-Inbox-Keys"))
    send = {}
    for name, text in html.items():
        if have.get(name) == hashes[name]:
            continue  # the browser shows exactly this already
        send[name] = Markup(_delta(parts[name], held) if name in parts and held else text)
    body = _render_part(
        "tenant/_inbox_fragment.html", send=send, etag=etag, signature=signature,
        unread_total=page_context["unread_total"], selected=page_context["selected"],
        region_hashes=",".join(f"{name}={value}" for name, value in hashes.items()),
    )
    response = make_response(body)
    response.set_etag(etag)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Type"] = "text/html; charset=utf-8"
    return response


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/inbox/<uuid:conversation_id>/mode")
@member_required
def inbox_set_mode(tenant_id, conversation_id):
    new_mode = (request.form.get("mode") or "").strip()
    # Resuming AI must be explicitly confirmed: the AI will answer this customer's
    # next message on its own.
    if new_mode == "ai_active" and request.form.get("confirm") != "yes":
        raise ServiceError("Confirm that the AI should resume for this customer.", 400)
    result = conversation_control.set_mode(
        context().settings,
        actor_user_id=g.tenant_user_id,
        tenant_id=g.tenant_id,
        conversation_id=str(conversation_id),
        new_mode=new_mode,
    )
    if new_mode == "ai_active":
        # Handing the conversation back to the AI closes the handover: staff dealt with it.
        handover_service.auto_resolve(
            context().settings, g.tenant_id, str(conversation_id), by="AI resumed from the inbox"
        )
    flash("Conversation mode updated." if result == "changed" else "Conversation mode unchanged.")
    return redirect(
        url_for("tenant_dashboard.inbox_conversation", tenant_id=g.tenant_id, conversation_id=conversation_id)
    )


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/inbox/lead/<uuid:customer_id>/stage")
@member_required
def inbox_lead_stage(tenant_id, customer_id):
    """Staff override of a lead's stage (T1036). Kept and marked manual; ``auto`` hands it back to
    the rules. Gated by the plan feature (plan_gate) and by the global switch; changes nothing a
    customer sees and never touches consent or sending."""
    settings = context().settings
    if _lead_state(settings) != "on":
        abort(404)
    stage = (request.form.get("stage") or "").strip()
    if stage != "auto" and stage not in lead_qualification.STAGES:
        raise ServiceError("Choose one of the listed stages.", 400)
    with tenant_transaction(g.tenant_id, settings.app_database_url) as cursor:
        result = lead_qualification.set_manual_stage(cursor, str(customer_id), stage)
    if result is None:
        abort(404)  # another tenant's customer looks exactly like a missing one
    flash("Stage updated." if stage != "auto" else "The stage is automatic again.")
    target = (request.form.get("conversation_id") or "").strip()
    try:
        target = str(uuid.UUID(target))
    except ValueError:
        return redirect(url_for("tenant_dashboard.inbox", tenant_id=g.tenant_id))
    return redirect(url_for("tenant_dashboard.inbox_conversation", tenant_id=g.tenant_id,
                            conversation_id=target))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/inbox/lead-alerts")
@member_required
def inbox_lead_alerts(tenant_id):
    """Turn "Alert my team when a lead turns Hot" on or off (T1057). Gated like lead qualification
    (plan_gate: Starter is refused), CSRF-protected, writes only ``configuration.lead_alerts.hot_enabled``
    and leaves every other setting alone. Off by default; it never sends anything by itself."""
    settings = context().settings
    if _lead_state(settings) != "on":
        abort(404)
    enabled = "1" in request.form.getlist("hot_enabled")  # an unchecked box posts only the hidden "0"
    with tenant_transaction(g.tenant_id, settings.app_database_url) as cursor:
        cursor.execute(
            "update public.tenant_settings set configuration = jsonb_set(coalesce(configuration, '{}'::jsonb), "
            "'{lead_alerts}', coalesce(configuration -> 'lead_alerts', '{}'::jsonb) || "
            "jsonb_build_object('hot_enabled', %s::boolean), true), updated_at = now() "
            "where tenant_id = app.current_tenant_id()", (enabled,))
        updated = cursor.rowcount
    if updated != 1:
        abort(404)
    flash("Hot lead alerts are on." if enabled else "Hot lead alerts are off.")
    target = (request.form.get("conversation_id") or "").strip()
    try:
        target = str(uuid.UUID(target))
    except ValueError:
        return redirect(url_for("tenant_dashboard.inbox", tenant_id=g.tenant_id))
    return redirect(url_for("tenant_dashboard.inbox_conversation", tenant_id=g.tenant_id,
                            conversation_id=target))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/inbox/<uuid:conversation_id>/attention")
@member_required
def inbox_set_attention(tenant_id, conversation_id):
    value = (request.form.get("value") or "").strip()
    if value not in ("0", "1"):
        raise ServiceError("Invalid attention flag.", 400)
    result = conversation_control.set_needs_attention(
        context().settings,
        actor_user_id=g.tenant_user_id,
        tenant_id=g.tenant_id,
        conversation_id=str(conversation_id),
        active=value == "1",
    )
    flash("Attention flag updated." if result == "changed" else "Attention flag unchanged.")
    return redirect(
        url_for("tenant_dashboard.inbox_conversation", tenant_id=g.tenant_id, conversation_id=conversation_id)
    )


def _back_to_chat(conversation_id):
    return redirect(url_for("tenant_dashboard.inbox_conversation", tenant_id=g.tenant_id,
                            conversation_id=conversation_id))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/inbox/<uuid:conversation_id>/handled")
@member_required
def inbox_mark_handled(tenant_id, conversation_id):
    """"Mark handled" on one attention card (T1104): resolves THAT handover request only. The
    needs-attention flag is cleared only when no other open item needs it; ``ai_mode`` never changes.
    CSRF-protected POST, tenant scoped (another tenant's ids are a 404)."""
    request_id = (request.form.get("request_id") or "").strip()
    result = attention_service.mark_handled(
        context().settings, tenant_id=g.tenant_id, conversation_id=str(conversation_id),
        request_id=request_id, actor_user_id=g.tenant_user_id)
    flash("Marked as handled." if result == "handled" else "That was already handled.")
    return _back_to_chat(conversation_id)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/inbox/<uuid:conversation_id>/hot-dismiss")
@member_required
def inbox_hot_dismiss(tenant_id, conversation_id):
    """"Dismiss" on the hot lead card (T1104): hidden until the lead is not Hot and turns Hot again."""
    settings = context().settings
    if _lead_state(settings) != "on":
        abort(404)
    attention_service.dismiss_hot_lead(
        settings, tenant_id=g.tenant_id, conversation_id=str(conversation_id))
    flash("Hot lead notice dismissed.")
    return _back_to_chat(conversation_id)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/inbox/<uuid:conversation_id>/alert-again")
@member_required
def inbox_alert_again(tenant_id, conversation_id):
    """"Send again" on the failed staff alert card (T1104): the platform's own retry of the alert."""
    request_id = (request.form.get("request_id") or "").strip()
    attention_service.send_again(
        context().settings, tenant_id=g.tenant_id, conversation_id=str(conversation_id),
        request_id=request_id)
    flash("Your team was alerted again.")
    return _back_to_chat(conversation_id)


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/attention/live")
@member_required_shared
def attention_live(tenant_id):
    """The light check behind the pop-up, sound and tab count (T1104), on every business page.

    ONE database connection (membership included), no page rendering. The answer is a small JSON
    document with the number of chats that need the business and the open items (key, short reason,
    customer's display name, chat id): never message text, never a full phone number. It carries an
    ETag of its own content, so nothing changed is a ``304`` without a body. A signed-out browser is
    redirected (the script treats that as the end of the session and stops); ``?c=`` (the open chat)
    must belong to this tenant, else 404."""
    settings = context().settings
    chat = (request.args.get("c") or "").strip() or None
    if chat is not None:
        try:
            chat = str(uuid.UUID(chat))
        except ValueError:
            abort(400)
    try:
        # The open chat and the lead-qualification state are resolved inside the same single
        # transaction as the notices (lead_on callable), never on a connection of their own.
        data = attention_service.live_notices(
            settings, g.tenant_id, open_chat_id=chat,
            lead_on=lambda cursor: lead_qualification.ui_state(
                g.tenant_id, settings.app_database_url, cursor) == "on")
    except ServiceError as error:
        if error.status == 404:
            abort(404)  # another tenant's id looks exactly like a missing one
        raise
    for item in data["items"]:
        item["url"] = url_for("tenant_dashboard.inbox_conversation", tenant_id=g.tenant_id,
                              conversation_id=item["conversation_id"])
    body = json.dumps(data, separators=(",", ":"), sort_keys=True)
    etag = hashlib.sha256(body.encode()).hexdigest()[:20]
    if request.if_none_match.contains_weak(etag):
        response = make_response("", 304)
    else:
        response = make_response(body)
        response.headers["Content-Type"] = "application/json"
    response.set_etag(etag)
    response.headers["Cache-Control"] = "no-store"
    return response


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/inbox/<uuid:conversation_id>/unread")
@member_required
def inbox_mark_unread(tenant_id, conversation_id):
    """"Mark as unread" (T1053): flag a chat to come back to. CSRF-protected POST (the app-wide
    guard), tenant-scoped, audited. Goes back to the list, NOT to the chat: opening the chat
    again would read it straight away."""
    result = customers_service.mark_conversation_unread(
        context().settings, g.tenant_id, str(conversation_id), g.get("tenant_user_id"))
    _UNREAD_CACHE.pop(str(g.tenant_id), None)
    flash("Marked as unread." if result == "changed" else "There is no customer message to mark as unread.")
    return redirect(url_for("tenant_dashboard.inbox", tenant_id=g.tenant_id))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/inbox/<uuid:conversation_id>/reply")
@member_required
def inbox_reply(tenant_id, conversation_id):
    settings = context().settings
    # Sending is rejected BEFORE any write: no mode change, no audit event and no
    # message row are recorded while WhatsApp sending is disabled.
    if not settings.whatsapp_send_enabled:
        raise ServiceError(owner_text.SENDING_PAUSED, 503)
    text = request.form.get("text") or ""
    conversation = customers_service.get_conversation(
        settings, g.tenant_id, str(conversation_id)
    )
    if conversation is None:
        abort(404)
    customer = customers_service.get_customer(
        settings, g.tenant_id, str(conversation["customer_id"])
    )
    channel = whatsapp_service.get_channel(
        settings, g.tenant_id, str(conversation["channel_id"])
    )
    if customer is None or channel is None:
        abort(404)
    recipient = str(customer.get("wa_id") or "")
    phone_number_id = str(channel.get("phone_number_id") or "")
    if not recipient or not phone_number_id:
        raise ServiceError(
            "This conversation is not connected to a WhatsApp channel.", 409
        )
    row = customers_service.add_staff_reply(
        settings,
        tenant_id=g.tenant_id,
        channel_id=str(conversation["channel_id"]),
        conversation_id=str(conversation_id),
        actor_user_id=g.tenant_user_id,
        body_text=text,
    )
    outcome = outbound_dispatch.dispatch_reply(
        settings,
        tenant_id=g.tenant_id,
        conversation_id=str(conversation_id),
        message_row_id=str(row["id"]),
        sender_type="staff",
        send=lambda: whatsapp_service.send_text(
            settings,
            phone_number_id=phone_number_id,
            tenant_id=g.tenant_id,
            credentials_ref=channel.get("credentials_ref"),
            recipient=recipient,
            text=text,
        ),
    )
    if outcome.kind == "sent":
        flash("Reply sent.")
        # Staff answered the customer: their open requests for a person are done.
        handover_service.auto_resolve(
            settings, g.tenant_id, str(conversation_id), by="staff replied in the inbox"
        )
    elif outcome.kind == "failed":
        flash("Reply failed to send.", "error")
    else:
        flash("WhatsApp has not confirmed this reply yet. Check the chat before sending it again.", "error")
    return redirect(
        url_for("tenant_dashboard.inbox_conversation", tenant_id=g.tenant_id, conversation_id=conversation_id)
    )


def _whatsapp_disconnects() -> list[dict]:
    """Coexistence numbers whose Business-app link Meta reported as removed (owner-visible notice).
    Empty with the flag off, before migration 0070, and on any lookup problem."""
    if not coexistence_service.enabled():
        return []
    try:
        return [row for row in coexistence_service.import_status(context().settings, g.tenant_id)
                if row["disconnected_at"]]
    except Exception:  # noqa: BLE001 - a notice must never break the Overview
        return []


# -- WhatsApp Embedded Signup (tenant OWNERS only) ----------------------------------------
def _coexistence_context(channels) -> dict:
    """Template values for the coexistence choice and the import status (flag off: nothing)."""
    if not coexistence_service.enabled():
        return {"coexistence_on": False, "imports": {}, "open_app_days": 0}
    imports = {str(row["channel_id"]): row
               for row in coexistence_service.import_status(context().settings, g.tenant_id)}
    return {"coexistence_on": True, "imports": imports,
            "import_labels": coexistence_service.IMPORT_LABELS,
            "sync_labels": coexistence_service.SYNC_LABELS,
            "open_app_days": coexistence_service.OPEN_APP_EVERY_DAYS}


# Available to every template (the admin console renders some business templates too).
tenant_dashboard_bp.add_app_template_global(owner_text.contact_label)
tenant_dashboard_bp.add_app_template_global(owner_text.money_label)
tenant_dashboard_bp.add_app_template_global(owner_text.availability_label)
tenant_dashboard_bp.add_app_template_global(wa_catalogue_service.included, name="wa_included")
tenant_dashboard_bp.add_app_template_global(lambda: owner_text.SENDING_PAUSED, "sending_paused")


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/whatsapp")
@owner_required
def whatsapp_connect(tenant_id):
    settings = context().settings
    enabled, reason = embedded_signup.availability(settings)
    state = embedded_signup.overview(settings, g.tenant_id)
    g.csp_allow_meta_sdk = enabled and state["schema"]
    latest = state["latest"]
    starter_notice = (starter_service.signup_notice(settings, g.tenant_id, latest["id"])
                      if latest and latest["status"] == "ready" else None)
    coexistence = _coexistence_context(state["channels"])
    channels, imports = state["channels"], coexistence["imports"]
    return render_template(
        "tenant/whatsapp_connect.html", starter_notice=starter_notice,
        connection=owner_text.connection_state(channels, imports),
        attempt=owner_text.attempt_to_show(latest, channels, imports),
        channel_text={str(c["id"]): owner_text.CHANNEL_TEXT[owner_text.channel_state(c, imports)]
                      for c in channels},
        fmt_time=_time_formatter(_tenant_zone(settings)),
        enabled=enabled and state["schema"],
        reason=reason if state["schema"] else "WhatsApp signup is not enabled on this server yet.",
        channels=channels,
        labels=embedded_signup.STATUS_LABELS,
        resumable=embedded_signup.RESUMABLE,
        **coexistence,
    )


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/whatsapp/connect/start")
@owner_required
def whatsapp_connect_start(tenant_id):
    try:
        body = request.get_json(silent=True)
        mode = body.get("mode") if isinstance(body, dict) else None
        purpose = body.get("purpose", embedded_signup.PURPOSE_CONNECT) if isinstance(body, dict) \
            else embedded_signup.PURPOSE_CONNECT
        if purpose not in embedded_signup.PURPOSES:  # also rejects non-strings
            return jsonify(ok=False, error="Unknown signup purpose."), 400
        channel_id = None
        if purpose == embedded_signup.PURPOSE_CATALOGUE_ACCESS and isinstance(body, dict) \
                and body.get("channel") not in (None, ""):
            try:  # the channel the catalogue page was showing; start() checks it is the tenant's
                channel_id = str(uuid.UUID(str(body["channel"])))
            except ValueError:
                return jsonify(ok=False, error="Unknown WhatsApp number."), 400
        started = embedded_signup.start(context().settings, g.tenant_id, str(g.tenant_user_id),
                                        mode if isinstance(mode, str) else None,
                                        purpose=purpose, channel_id=channel_id)
    except ServiceError as error:
        return jsonify(ok=False, error=error.message), error.status
    # The state is returned once, to the owner's own page, over the same session.
    return jsonify(ok=True, **started)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/whatsapp/connect/complete")
@owner_required
def whatsapp_connect_complete(tenant_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(ok=False, error="Invalid request."), 400
    form = {key: payload.get(key) for key in (
        "state", "event", "code", "waba_id", "phone_number_id", "business_id",
        "current_step", "error_code", "error_message")}
    # Only decides whether the owner gets a flash message on the catalogue page; the server
    # tells a catalogue sign-up from a connect by the session itself, never by this hint.
    catalogue_page = payload.get("purpose") == embedded_signup.PURPOSE_CATALOGUE_ACCESS
    try:
        result = embedded_signup.complete(
            context().settings, g.tenant_id, str(g.tenant_user_id), form
        )
    except ServiceError as error:
        if catalogue_page:
            flash(error.message, "error")
        return jsonify(ok=False, error=error.message), error.status
    if catalogue_page:
        if result.get("status") == "ready":
            flash("Catalogue access given. Choose your catalogue below.", "success")
        elif result.get("status") != "cancelled":
            flash(result.get("message") or embedded_signup.CATALOGUE_NO_ACCESS, "error")
    return jsonify(ok=True, status=result.get("status"), message=result.get("message"))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/whatsapp/connect/<uuid:session_id>/resume")
@owner_required
def whatsapp_connect_resume(tenant_id, session_id):
    try:
        result = embedded_signup.resume(context().settings, g.tenant_id, str(session_id))
    except ServiceError as error:
        flash(error.message, "error")
        return redirect(url_for("tenant_dashboard.whatsapp_connect", tenant_id=g.tenant_id))
    if result.get("status") == "ready":
        flash("WhatsApp is connected and ready.", "success")
    else:
        flash(result.get("message") or "WhatsApp signup still needs attention.", "error")
    return redirect(url_for("tenant_dashboard.whatsapp_connect", tenant_id=g.tenant_id))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/whatsapp/channels/<uuid:channel_id>/sync-retry")
@owner_required
def whatsapp_sync_retry(tenant_id, channel_id):
    """Owner presses "Request again" after a contacts / chat-history sync request failed."""
    try:
        outcomes = embedded_signup.retry_sync(context().settings, g.tenant_id, str(channel_id))
    except ServiceError as error:
        flash(error.message, "error")
        return redirect(url_for("tenant_dashboard.whatsapp_connect", tenant_id=g.tenant_id))
    if "failed" in outcomes.values() or "error" in outcomes.values():
        flash("Meta did not accept the request again. See the message below for what to do.", "error")
    else:
        flash("Requested again. Your chats will arrive in a few minutes.", "success")
    return redirect(url_for("tenant_dashboard.whatsapp_connect", tenant_id=g.tenant_id))


# -- WhatsApp message templates ----------------------------------------------------------
def _template_form() -> dict:
    form = {key: request.form.get(key) for key in (
        "channel_id", "name", "language", "category", "header_text", "body_text", "footer_text",
        "header_format", "header_image_url", "template_type", "card_kind")}
    for key in ("var_name", "var_example", "var_description", "card_image", "card_body",
                "card_product", "card_button_kind", "card_button_text", "card_button_url",
                "card_button2_kind", "card_button2_text", "card_button2_url",
                "product_ids"):
        form[key] = request.form.getlist(key)
    return form


def _template_redirect(template_id):
    return redirect(url_for("tenant_dashboard.templates_detail", tenant_id=g.tenant_id,
                            template_id=template_id))


def _business_name(settings) -> str:
    try:
        profile = tenants_service.get_profile(settings, g.tenant_id)
    except Exception:  # noqa: BLE001 - the name only flavours the AI prompt
        return "the business"
    return ((profile or {}).get("tenant") or {}).get("name") or "the business"


def _starters() -> dict:
    """Template starters; the booking ones only while the tenant's Bookings area is on."""
    if _bookings_state(g.tenant_id, fresh=True)["visible"]:
        return {**templates_service.STARTERS, **templates_service.BOOKING_STARTERS}
    return dict(templates_service.STARTERS)


def _automation_use_labels() -> dict:
    """"Use for ..." choices on the templates page; booking kinds only with Bookings on."""
    show_bookings = _bookings_state(g.tenant_id, fresh=True)["visible"]
    return {kind: label for kind, label in automations_service.USE_LABELS.items()
            if show_bookings or kind not in automations_service.BOOKING_KINDS}


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/templates")
@member_required
def templates(tenant_id):
    settings = context().settings
    listing = templates_service.list_templates(settings, g.tenant_id)
    return render_template("tenant/templates.html", schema=listing["schema"],
                           templates=listing["templates"], labels=templates_service.STATUS_LABELS,
                           assigned=automations_service.assignments(settings, g.tenant_id),
                           automation_labels=_automation_use_labels(),
                           all_automation_labels=automations_service.USE_LABELS,
                           is_owner=g.get("tenant_role") == "owner")


@tenant_dashboard_bp.route("/t/<uuid:tenant_id>/templates/new", methods=["GET", "POST"])
@member_required
def templates_new(tenant_id):
    settings = context().settings
    own_channels = templates_service.channels(settings, g.tenant_id)
    draft: dict = {"language": "en", "category": "UTILITY", "variables": []}
    category_reason = None
    if request.method == "POST":
        action = request.form.get("action")
        if action == "save":
            new_id = templates_service.save_draft(settings, g.tenant_id, str(g.tenant_user_id),
                                                  _template_form())
            flash("Draft saved. Validate it next.")
            return _template_redirect(new_id)
        if action == "starter":
            starter = _starters().get(request.form.get("starter") or "")
            if starter:
                draft = {**draft, **{k: v for k, v in starter.items() if k != "label"}}
        elif action == "ai":
            try:
                proposal = templates_service.draft_with_ai(
                    context().bot_provider, request.form.get("purpose") or "",
                    _business_name(settings), request.form.get("category_hint") or "UTILITY")
                category_reason = proposal.pop("category_reason", None)
                draft = {**draft, **proposal}
            except ServiceError as error:
                flash(error.message, "error")
    if draft.get("body_text") and category_reason is None:
        _, category_reason = templates_service.recommend_category(
            draft.get("header_text"), draft.get("body_text"), draft.get("footer_text"))
    return render_template(
        "tenant/template_edit.html", template=draft, channels=own_channels,
        languages=templates_service.LANGUAGES, starters=_starters(),
        category_reason=category_reason, editing=False,
        validation=templates_service.validate(draft) if draft.get("body_text") else None,
        preview=templates_service.render_preview(draft),
        media=templates_service.media_options(settings, g.tenant_id),
        ai_enabled=context().bot_provider is not None)


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/templates/<uuid:template_id>")
@member_required
def templates_detail(tenant_id, template_id):
    settings = context().settings
    template = templates_service.get_template(settings, g.tenant_id, str(template_id))
    recommended, why = templates_service.recommend_category(
        template["header_text"], template["body_text"], template["footer_text"])
    return render_template(
        "tenant/template_detail.html", template=template, labels=templates_service.STATUS_LABELS,
        validation=templates_service.validate(template),
        preview=templates_service.render_preview(template),
        recommended=recommended, category_reason=why,
        editable=template["status"] in templates_service.EDITABLE,
        revisable=template["status"] in templates_service.REVISABLE,
        channel=next((c for c in templates_service.channels(settings, g.tenant_id)
                      if str(c["id"]) == str(template["channel_id"])), None),
    )


@tenant_dashboard_bp.route("/t/<uuid:tenant_id>/templates/<uuid:template_id>/edit",
                           methods=["GET", "POST"])
@member_required
def templates_edit(tenant_id, template_id):
    settings = context().settings
    if request.method == "POST":
        templates_service.save_draft(settings, g.tenant_id, str(g.tenant_user_id),
                                     _template_form(), str(template_id))
        flash("Draft saved. Validate it again before approval.")
        return _template_redirect(template_id)
    template = templates_service.get_template(settings, g.tenant_id, str(template_id))
    if template["status"] not in templates_service.EDITABLE:
        raise ServiceError("This template was already submitted to Meta. Use Revise to change it.", 409)
    _, why = templates_service.recommend_category(
        template["header_text"], template["body_text"], template["footer_text"])
    return render_template(
        "tenant/template_edit.html", template=template,
        channels=templates_service.channels(settings, g.tenant_id),
        languages=templates_service.LANGUAGES, starters={}, category_reason=why, editing=True,
        validation=templates_service.validate(template),
        preview=templates_service.render_preview(template),
        media=templates_service.media_options(settings, g.tenant_id), ai_enabled=False)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/templates/<uuid:template_id>/validate")
@member_required
def templates_validate(tenant_id, template_id):
    result = templates_service.validate_template(context().settings, g.tenant_id,
                                                 str(g.tenant_user_id), str(template_id))
    if result.ok:
        flash("The template passes validation." + (" Check the warnings." if result.risks else ""))
    else:
        flash("Fix the problems listed before approval.", "error")
    return _template_redirect(template_id)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/templates/<uuid:template_id>/approve")
@owner_required
def templates_approve(tenant_id, template_id):
    templates_service.owner_approve(context().settings, g.tenant_id, str(g.tenant_user_id),
                                    str(template_id))
    flash("Approved. It has not been sent to Meta yet: press Submit to Meta when you are ready.")
    return _template_redirect(template_id)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/templates/<uuid:template_id>/submit")
@owner_required
def templates_submit(tenant_id, template_id):
    result = templates_service.submit(context().settings, g.tenant_id, str(g.tenant_user_id),
                                      str(template_id))
    if result.get("message"):
        flash(result["message"], "error")
    else:
        flash("Submitted to Meta. Meta reviews it, usually within minutes to a day.")
    return _template_redirect(template_id)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/templates/<uuid:template_id>/refresh")
@member_required
def templates_refresh(tenant_id, template_id):
    result = templates_service.refresh_status(context().settings, g.tenant_id,
                                              str(g.tenant_user_id), str(template_id))
    flash(result.get("message") or "Status updated from Meta.")
    return _template_redirect(template_id)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/templates/<uuid:template_id>/revise")
@member_required
def templates_revise(tenant_id, template_id):
    templates_service.revise(context().settings, g.tenant_id, str(g.tenant_user_id),
                             str(template_id))
    flash("A new draft version was created. Edit, validate and approve it again.")
    return _template_redirect(template_id)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/templates/<uuid:template_id>/archive")
@owner_required
def templates_archive(tenant_id, template_id):
    templates_service.archive(context().settings, g.tenant_id, str(g.tenant_user_id),
                              str(template_id))
    flash("Template archived here. It is not deleted from Meta.")
    return redirect(url_for("tenant_dashboard.templates", tenant_id=g.tenant_id))


# -- Sending an approved template from a conversation ------------------------------------
def _conversation_parts(settings, conversation_id):
    conversation = customers_service.get_conversation(settings, g.tenant_id, str(conversation_id))
    if conversation is None:
        abort(404)
    customer = customers_service.get_customer(
        settings, g.tenant_id, str(conversation["customer_id"]))
    channel = whatsapp_service.get_channel(settings, g.tenant_id, str(conversation["channel_id"]))
    if customer is None or channel is None:
        abort(404)
    return conversation, customer, channel


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/inbox/<uuid:conversation_id>/template")
@member_required
def inbox_template(tenant_id, conversation_id):
    settings = context().settings
    conversation, customer, _ = _conversation_parts(settings, conversation_id)
    consent = templates_service.consent_state(settings, g.tenant_id, str(customer["id"]))
    options = []
    for template in templates_service.list_templates(settings, g.tenant_id)["templates"]:
        if template["status"] != "approved":
            continue
        options.append({
            "template": template,
            "blocker": templates_service.send_blocker(
                template, conversation_channel_id=str(conversation["channel_id"]), consent=consent),
            "variables": list(dict.fromkeys(
                templates_service.placeholders(template["header_text"])
                + templates_service.placeholders(template["body_text"]))),
        })
    return render_template(
        "tenant/template_send.html", conversation=conversation, customer=customer,
        options=options, consent=consent, send_enabled=settings.whatsapp_send_enabled,
        window=templates_service.window_state(settings, g.tenant_id, str(conversation_id)))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/inbox/<uuid:conversation_id>/consent")
@member_required
def inbox_consent(tenant_id, conversation_id):
    settings = context().settings
    _, customer, _ = _conversation_parts(settings, conversation_id)
    templates_service.record_consent(
        settings, g.tenant_id, str(g.tenant_user_id), str(customer["id"]),
        request.form.get("category") or "", request.form.get("status") or "",
        request.form.get("source") or "")
    flash("Consent recorded.")
    return redirect(url_for("tenant_dashboard.inbox_template", tenant_id=g.tenant_id,
                            conversation_id=conversation_id))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/inbox/<uuid:conversation_id>/template")
@member_required
def inbox_template_send(tenant_id, conversation_id):
    settings = context().settings
    # As for a staff reply: refuse BEFORE any write while sending is disabled.
    if not settings.whatsapp_send_enabled:
        raise ServiceError(owner_text.SENDING_PAUSED, 503)
    try:
        template_id = str(uuid.UUID(request.form.get("template_id") or ""))
    except ValueError:
        raise ServiceError("Choose a template.", 400) from None
    conversation, customer, channel = _conversation_parts(settings, conversation_id)
    template = templates_service.get_template(settings, g.tenant_id, template_id)
    consent = templates_service.consent_state(settings, g.tenant_id, str(customer["id"]))
    blocker = templates_service.send_blocker(
        template, conversation_channel_id=str(conversation["channel_id"]), consent=consent)
    if blocker:
        raise ServiceError(blocker, 409)
    values = templates_service.send_values(template, request.form)
    recipient = str(customer.get("wa_id") or "")
    phone_number_id = str(channel.get("phone_number_id") or "")
    if not recipient or not phone_number_id:
        raise ServiceError("This conversation is not connected to a WhatsApp channel.", 409)
    row = templates_service.record_template_send(
        settings, tenant_id=g.tenant_id, channel_id=str(conversation["channel_id"]),
        conversation_id=str(conversation_id), actor_user_id=g.tenant_user_id,
        template=template, values=values)
    outcome = outbound_dispatch.dispatch_reply(
        settings, tenant_id=g.tenant_id, conversation_id=str(conversation_id),
        message_row_id=str(row["id"]), sender_type="staff",
        send=lambda: whatsapp_service.send_template(
            settings, phone_number_id=phone_number_id, tenant_id=g.tenant_id,
            credentials_ref=channel.get("credentials_ref"), recipient=recipient,
            template=template, values=values),
    )
    if outcome.kind == "sent":
        flash("Template message sent.")
        handover_service.auto_resolve(
            settings, g.tenant_id, str(conversation_id), by="staff replied in the inbox"
        )
    elif outcome.kind == "failed":
        flash("Template message failed to send.", "error")
    else:
        flash("WhatsApp has not confirmed this message yet. Check the chat before sending it again.", "error")
    return redirect(url_for("tenant_dashboard.inbox_conversation", tenant_id=g.tenant_id,
                            conversation_id=conversation_id))


# --------------------------------------------------------------------------- run a promotion
# T1061: the one simple screen that replaces Message templates and Broadcasts for a business.
# See services/promotions.py. Owner only, as the Broadcasts builder it replaces was.
@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/promotions")
@owner_required
def promotions(tenant_id):
    settings = context().settings
    log = logging.getLogger("platform_admin.tenant_dashboard")
    try:
        lock = promotions_service.plan_lock(settings, g.tenant_id)
    except Exception:  # noqa: BLE001 - fail closed: treat an unreadable plan as locked
        log.warning("promotion plan lookup failed")
        lock = "a higher plan"
    products, audience, history, error = [], {"count": 0}, [], None
    try:
        products = [p for p in catalogue_service.list_catalogue(settings, g.tenant_id)
                    if p.get("is_active", True)]
        history = promotions_service.list_promotions(
            settings, g.tenant_id, advance_first=not lock, user_id=str(g.tenant_user_id))
        if not lock:
            audience = promotions_service.audience(settings, g.tenant_id)
    except Exception:  # noqa: BLE001 - the page still opens
        log.warning("promotion page data failed")
        error = "Some details could not be loaded. Please refresh in a moment."
    draft = {}
    source = request.args.get("edit")
    if source:
        draft = next((h for h in history if h["id"] == source and h["editable"]), {})
    return render_template(
        "tenant/promotions.html", lock=lock, products=products, audience=audience, history=history,
        suggestions=promotions_service.SUGGESTIONS, max_products=promotions_service.MAX_PRODUCTS,
        max_message=promotions_service.MAX_MESSAGE, footer=promotions_service.FOOTER,
        draft=draft, load_error=error, send_enabled=settings.whatsapp_send_enabled)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/promotions")
@owner_required
def promotions_create(tenant_id):
    settings = context().settings
    try:
        result = promotions_service.create(
            settings, g.tenant_id, str(g.tenant_user_id), message=request.form.get("message"),
            product_ids=request.form.getlist("product"), when=request.form.get("when") or "now",
            scheduled_at=request.form.get("scheduled_at"))
    except ServiceError as error:
        flash(error.message, "error")
    else:
        flash(promotions_service.status_text(result["state"], count=result.get("count"),
                                             detail=result.get("detail")))
    return redirect(url_for("tenant_dashboard.promotions", tenant_id=g.tenant_id))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/promotions/<uuid:broadcast_id>/cancel")
@owner_required
def promotions_cancel(tenant_id, broadcast_id):
    try:
        promotions_service.cancel(context().settings, g.tenant_id, str(g.tenant_user_id),
                                  str(broadcast_id))
    except ServiceError as error:
        flash(error.message, "error")
    else:
        flash("Promotion cancelled. Nothing was sent.")
    return redirect(url_for("tenant_dashboard.promotions", tenant_id=g.tenant_id))


# --------------------------------------------------------------------------- broadcasts
# Owner-only (0056). See services/broadcasts.py for the lifecycle and the safeguards.
def _broadcast_redirect(broadcast_id):
    return redirect(url_for("tenant_dashboard.broadcasts_detail", tenant_id=g.tenant_id,
                            broadcast_id=broadcast_id))


def _broadcast_form_page(settings, broadcast=None):
    choices = broadcasts_service.sendable_templates(settings, g.tenant_id)
    chosen_id = request.values.get("template_id") or (broadcast or {}).get("template_id")
    chosen = next((t for t in choices if str(t["id"]) == str(chosen_id or "")), None)
    return render_template(
        "tenant/broadcast_edit.html", broadcast=broadcast or {}, templates=choices,
        chosen=chosen,
        variables=broadcasts_service.template_variables(chosen) if chosen else [],
        preview=templates_service.render_preview(chosen) if chosen else None,
        form=request.form)


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/broadcasts")
@owner_required
def broadcasts(tenant_id):
    listing = broadcasts_service.list_broadcasts(context().settings, g.tenant_id)
    return render_template("tenant/broadcasts.html", schema=listing["schema"],
                           broadcasts=listing["broadcasts"],
                           labels=broadcasts_service.STATUS_LABELS)


@tenant_dashboard_bp.route("/t/<uuid:tenant_id>/broadcasts/new", methods=["GET", "POST"])
@owner_required
def broadcasts_new(tenant_id):
    settings = context().settings
    if request.method == "POST" and request.form.get("action") == "save":
        try:
            new_id = broadcasts_service.save_draft(settings, g.tenant_id,
                                                   str(g.tenant_user_id), request.form)
        except ServiceError as error:
            flash(error.message, "error")
        else:
            flash("Draft saved. Check who will receive it, then send a test to yourself.")
            return _broadcast_redirect(new_id)
    return _broadcast_form_page(settings)


@tenant_dashboard_bp.route("/t/<uuid:tenant_id>/broadcasts/<uuid:broadcast_id>/edit",
                           methods=["GET", "POST"])
@owner_required
def broadcasts_edit(tenant_id, broadcast_id):
    settings = context().settings
    broadcast = broadcasts_service.get_broadcast(settings, g.tenant_id, str(broadcast_id))
    if broadcast["status"] != "draft":
        raise ServiceError("Only a draft can be edited.", 409)
    if request.method == "POST" and request.form.get("action") == "save":
        try:
            broadcasts_service.save_draft(settings, g.tenant_id, str(g.tenant_user_id),
                                          request.form, str(broadcast_id))
        except ServiceError as error:
            flash(error.message, "error")
        else:
            flash("Draft saved.")
            return _broadcast_redirect(broadcast_id)
    return _broadcast_form_page(settings, broadcast)


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/broadcasts/<uuid:broadcast_id>")
@owner_required
def broadcasts_detail(tenant_id, broadcast_id):
    settings = context().settings
    broadcast = broadcasts_service.get_broadcast(settings, g.tenant_id, str(broadcast_id))
    zone = broadcasts_service.tenant_zone(settings, g.tenant_id)
    audience = report = None
    if broadcast["status"] == "draft":
        audience = broadcasts_service.preview(settings, g.tenant_id, str(broadcast_id))
    else:
        report = broadcasts_service.report(settings, g.tenant_id, str(broadcast_id))
    return render_template(
        "tenant/broadcast_detail.html", broadcast=broadcast, audience=audience, report=report,
        labels=broadcasts_service.STATUS_LABELS,
        values=broadcasts_service.describe_values(broadcast),
        template=templates_service.get_template(settings, g.tenant_id,
                                                str(broadcast["template_id"])),
        zone=zone, fmt_time=_time_formatter(zone), send_enabled=settings.whatsapp_send_enabled,
        sender_enabled=broadcast_pump.enabled(settings),
        pace=broadcasts_service.pacing(settings),
        max_tests=broadcasts_service.MAX_TEST_SENDS,
        max_recipients=broadcasts_service.MAX_RECIPIENTS)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/broadcasts/<uuid:broadcast_id>/test")
@owner_required
def broadcasts_test(tenant_id, broadcast_id):
    settings = context().settings
    try:
        broadcasts_service.test_send(
            settings, g.tenant_id, str(g.tenant_user_id), str(broadcast_id),
            request.form.get("phone") or "",
            send=lambda **kw: whatsapp_service.send_template(settings, tenant_id=g.tenant_id,
                                                             **kw))
    except ServiceError as error:
        flash(error.message, "error")
    else:
        flash("Test message sent. Check your WhatsApp.")
    return _broadcast_redirect(broadcast_id)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/broadcasts/<uuid:broadcast_id>/confirm")
@owner_required
def broadcasts_confirm(tenant_id, broadcast_id):
    settings = context().settings
    try:
        scheduled_at = broadcasts_service.parse_schedule(
            request.form.get("scheduled_at"),
            broadcasts_service.tenant_zone(settings, g.tenant_id))
        result = broadcasts_service.confirm(
            settings, g.tenant_id, str(g.tenant_user_id), str(broadcast_id),
            typed=request.form.get("typed") or "", expected_count=request.form.get("count"),
            expected_digest=request.form.get("digest") or "", scheduled_at=scheduled_at)
    except ServiceError as error:
        flash(error.message, "error")
    else:
        flash(f"Scheduled for {result['count']} customers." if result["status"] == "scheduled"
              else f"Sending to {result['count']} customers has started.")
    return _broadcast_redirect(broadcast_id)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/broadcasts/<uuid:broadcast_id>/<action>")
@owner_required
def broadcasts_control(tenant_id, broadcast_id, action):
    settings = context().settings
    user_id = str(g.tenant_user_id)
    if action not in ("pause", "resume", "cancel"):
        abort(404)
    try:
        if action == "pause":
            broadcasts_service.pause(settings, g.tenant_id, user_id, str(broadcast_id))
            flash("Paused. Nothing more is sent until you resume.")
        elif action == "resume":
            broadcasts_service.resume(settings, g.tenant_id, user_id, str(broadcast_id))
            flash("Resumed.")
        else:
            skipped = broadcasts_service.cancel(settings, g.tenant_id, user_id,
                                                str(broadcast_id))
            flash(f"Cancelled. {skipped} customers will not receive it.")
    except ServiceError as error:
        flash(error.message, "error")
    return _broadcast_redirect(broadcast_id)


# --------------------------------------------------------------------------- automations
# Quotation follow-ups and restock notifications (0057). Members see the page; only the owner
# changes settings or assigns templates. See services/automations.py.
def _automations_redirect():
    return redirect(url_for("tenant_dashboard.automations", tenant_id=g.tenant_id))


def _kind(kind: str) -> str:
    if kind not in automations_service.KINDS:
        abort(404)
    return kind


def _locked_automation_kinds() -> dict[str, str]:
    """``{kind: plan that unlocks it}`` for automations this tenant's plan does not include
    (empty while PLAN_ENFORCEMENT is off). Read-only display: the routes enforce it."""
    if not plans.enforcement_enabled():
        return {}
    try:
        info = plans.tenant_plan(g.tenant_id, context().settings.app_database_url)
    except Exception:  # noqa: BLE001 - cosmetic; the POST routes still gate
        return {}
    out = {}
    for kind, feature in plan_gate.AUTOMATION_KIND_FEATURES.items():
        if not info.allows(feature):
            out[kind] = plans.definition_for(plans.cheapest_plan_for(feature)).name
    return out


def _starter_view(settings, data):
    """(starter-template overview, {kind: missing|waiting|ready}) for the Automations page.
    Cosmetic: a failure here shows no panel and never breaks the page."""
    if not data.get("schema"):
        return None, {}
    try:
        starter = starter_service.overview(settings, g.tenant_id)
    except Exception:  # noqa: BLE001
        logging.getLogger("platform_admin.tenant_dashboard").warning("starter templates overview failed")
        starter = None
    by_kind = {i["kind"]: i for i in (starter or {}).get("items", [])}
    readiness = {kind: starter_service.readiness(data[kind], by_kind.get(kind))
                 for kind in starter_service.STARTER_KINDS}
    return starter, readiness


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/automations/starter-templates")
@owner_required
def automations_starter_templates(tenant_id):
    """Create and submit this business's standard templates (idempotent). Owner only."""
    try:
        outcome = starter_service.setup(context().settings, g.tenant_id, str(g.tenant_user_id))
    except ServiceError as error:
        flash(error.message, "error")
    else:
        message, category = starter_service.summary_message(outcome)
        flash(message, category)
    return _automations_redirect()


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/automations")
@member_required
def automations(tenant_id):
    settings = context().settings
    data = automations_service.overview(settings, g.tenant_id)
    zone = _tenant_zone(settings)
    bookings_visible = _bookings_state(g.tenant_id, fresh=True)["visible"]
    followup_hours = (bookings_service.get_booking_settings(settings, g.tenant_id)
                      ["followup_after_hours"] if bookings_visible else None)
    starter, readiness = _starter_view(settings, data)
    return render_template(
        "tenant/automations.html", data=data, fmt_time=_time_formatter(zone),
        starter=starter, readiness=readiness, starter_states=starter_service.STATE_LABELS,
        readiness_labels=starter_service.READINESS_LABELS,
        reasons=automations_service.REASON_LABELS,
        followup_labels=followups_service.STATUS_LABELS,
        restock_labels=restock_service.STATUS_LABELS,
        variables=automations_service.VARIABLES,
        sender_enabled=automation_pump.enabled(settings),
        templates_labels=templates_service.STATUS_LABELS,
        use_labels=automations_service.USE_LABELS,
        kind_labels=automations_service.KIND_LABELS,
        booking_kinds=automations_service.BOOKING_KINDS,
        booking_message_labels=booking_reminders_service.KIND_LABELS,
        booking_status_labels=booking_reminders_service.STATUS_LABELS,
        bookings_visible=bookings_visible, locked=_locked_automation_kinds(),
        followup_after_hours=followup_hours,
        is_owner=g.get("tenant_role") == "owner")


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/automations/<kind>/settings")
@owner_required
def automations_settings(tenant_id, kind):
    try:
        automations_service.save_settings(context().settings, g.tenant_id, str(g.tenant_user_id),
                                          _kind(kind), request.form)
    except ServiceError as error:
        flash(error.message, "error")
    else:
        flash("Saved.")
    return _automations_redirect()


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/automations/<kind>/assign")
@owner_required
def automations_assign_confirm(tenant_id, kind):
    try:
        template_id = str(uuid.UUID(request.args.get("template_id") or ""))
    except ValueError:
        raise ServiceError("Choose a template.", 400) from None
    preview = automations_service.assignment_preview(context().settings, g.tenant_id,
                                                     _kind(kind), template_id)
    return render_template("tenant/automation_assign.html", p=preview,
                           labels=templates_service.STATUS_LABELS)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/automations/<kind>/assign")
@owner_required
def automations_assign(tenant_id, kind):
    try:
        template_id = str(uuid.UUID(request.form.get("template_id") or ""))
    except ValueError:
        raise ServiceError("Choose a template.", 400) from None
    try:
        automations_service.assign_template(context().settings, g.tenant_id,
                                            str(g.tenant_user_id), _kind(kind), template_id)
    except ServiceError as error:
        flash(error.message, "error")
    else:
        flash(f"Template will be used for {automations_service.USE_LABELS[kind]}. "
              "This does not switch the automation on.")
    return _automations_redirect()


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/automations/<kind>/clear")
@owner_required
def automations_clear(tenant_id, kind):
    automations_service.clear_template(context().settings, g.tenant_id, str(g.tenant_user_id),
                                       _kind(kind))
    flash("Template removed from this automation.")
    return _automations_redirect()


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/automations/subscriptions/<uuid:subscription_id>/cancel")
@member_required
def automations_cancel_subscription(tenant_id, subscription_id):
    try:
        restock_service.cancel_by_staff(context().settings, g.tenant_id, str(g.tenant_user_id),
                                        str(subscription_id))
    except ServiceError as error:
        flash(error.message, "error")
    else:
        flash("Alert cancelled. The customer will not be notified.")
    return _automations_redirect()


# --------------------------------------------------------------------------- bookings (Phase 2a)
# Setup screens: Services, Team (weekly hours, time off, closures) and Settings. Everything is
# behind configuration.bookings.enabled AND a business model other than "products": with either
# off every /bookings route is a plain 404 and the navigation shows nothing. Hiding the nav item
# is cosmetic; each route still checks membership/role and the flag on the server. The tenant id
# is ``g.tenant_id`` (set by member_required/owner_required after the membership check), the
# services take it as an argument and never read it from a form.
_BOOKINGS_NAV_TTL_SECONDS = 30
_BOOKINGS_NAV_CACHE: dict[str, tuple[dict, float]] = {}
_NO_BOOKINGS = {"visible": False, "enabled": False, "setup": False, "model": "products"}


def _bookings_state(tenant_id: str, *, fresh: bool = False) -> dict:
    """Whether the Bookings area is on for the tenant. The nav uses a 30 s cache; routes pass
    ``fresh=True`` so the server-side check never trusts it. A lookup failure hides the area."""
    now = time.monotonic()
    cached = _BOOKINGS_NAV_CACHE.get(tenant_id)
    if not fresh and cached and now - cached[1] < _BOOKINGS_NAV_TTL_SECONDS:
        return cached[0]
    try:
        state = bookings_service.module_state(context().settings, tenant_id)
    except Exception:  # noqa: BLE001 - the shell must render without it
        logging.getLogger("platform_admin.tenant_dashboard").warning("bookings state lookup failed")
        return dict(_NO_BOOKINGS)
    if len(_BOOKINGS_NAV_CACHE) > 500:
        _BOOKINGS_NAV_CACHE.clear()
    _BOOKINGS_NAV_CACHE[tenant_id] = (state, now)
    return state


@tenant_dashboard_bp.app_context_processor
def _bookings_nav() -> dict:
    tenant_id = g.get("tenant_id")
    return {"bookings_nav": _bookings_state(tenant_id) if tenant_id else dict(_NO_BOOKINGS),
            "bookings_checklist": _bookings_checklist}


def _bookings_checklist() -> list:
    """The readiness lines shown with the "bookings are off" banner (never raises)."""
    try:
        return bookings_service.setup_checklist(context().settings, g.tenant_id)
    except Exception:  # noqa: BLE001 - the page renders without it
        logging.getLogger("platform_admin.tenant_dashboard").warning("bookings checklist failed")
        return []


def bookings_required(view):
    """Plain 404 unless bookings are on for this tenant (apply below member/owner_required)."""

    @wraps(view)
    def wrapped(*args, **kwargs):
        state = _bookings_state(g.tenant_id, fresh=True)
        if not state["visible"]:
            if state.get("setup") and request.method == "GET":
                # A services/hybrid business with bookings off: an empty state that points at the
                # setup, not a 404. Changes (POST) still need bookings on.
                return render_template("tenant/bookings_off.html", active_tab=None), 200
            abort(404)
        return view(*args, **kwargs)

    return wrapped


def bookings_setup_required(view):
    """Setup screens (services, team, closures, settings): open for a services or hybrid business
    even while bookings are switched off, so the owner can finish the setup the readiness gate
    asks for. A products business still gets a plain 404."""

    @wraps(view)
    def wrapped(*args, **kwargs):
        if not _bookings_state(g.tenant_id, fresh=True)["setup"]:
            abort(404)
        return view(*args, **kwargs)

    return wrapped


def _is_owner() -> bool:
    return g.get("tenant_role") == "owner"


def bookings_owner_required(view):
    """Order: membership (403 for strangers), then the bookings gate (404 when off, for staff and
    owners alike), then the owner role (403 for staff). A staff member never learns more than a
    404 about a disabled feature."""

    @member_required
    @bookings_required
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not _is_owner():
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def bookings_setup_owner_required(view):
    """``bookings_owner_required`` for the setup screens (see ``bookings_setup_required``)."""

    @member_required
    @bookings_setup_required
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not _is_owner():
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def _viewer():
    """Who is looking, for the own-calendar rule (decision D-4). Enforced in the service layer."""
    return bookings_service.Viewer(str(g.get("tenant_role") or ""), str(g.tenant_user_id))


def _bk(endpoint: str, **values):
    return url_for(f"tenant_dashboard.{endpoint}", tenant_id=g.tenant_id, **values)


def _form_failure(error: ServiceError, render):
    """A rejected form comes back as the same page with the message and the typed values."""
    if error.status in (403, 404):
        raise error
    return render(error=error.message, status=error.status)


def _hide_numbers(rows, mine) -> None:
    """Staff see a colleague's WhatsApp number as "Hidden": only the owner and the specialist
    themselves may see it (it is personal data and Services/Team are read-only for staff)."""
    if _is_owner():
        return
    for row in rows:
        if row.get("wa_number") and (mine is None or str(row["id"]) != str(mine["id"])):
            row["wa_number"], row["number_hidden"] = None, True


def _range_label(entry: dict, tz) -> str:
    fields = bookings_service.time_off_fields(entry, tz)
    first = datetime.fromisoformat(fields["start_date"])
    last = datetime.fromisoformat(fields["end_date"])
    if fields["all_day"]:
        if first == last:
            return f"{first:%a %d %b %Y}, all day"
        return f"{first:%a %d %b} to {last:%a %d %b %Y}, all day"
    if first == last:
        return f"{first:%a %d %b %Y} {fields['start_time']} to {fields['end_time']}"
    return f"{first:%a %d %b} {fields['start_time']} to {last:%a %d %b %Y} {fields['end_time']}"


def _utcnow() -> datetime:
    """The clock the bookings screens use (one seam, so tests can pin the time)."""
    return datetime.now(timezone.utc)


def _when_formatter(zone: ZoneInfo):
    def fmt(value) -> str:
        if not isinstance(value, datetime):
            return str(value or "")
        return value.astimezone(zone).strftime("%a %d %b %H:%M")

    return fmt


def _try_bookings(fn, *args, **kwargs):
    """Data for a card on another page (customer, overview, inbox): None - so the card is hidden -
    unless bookings are on for this tenant, and also when the lookup fails. The service itself
    re-checks the flag; this keeps a booking problem from breaking the page it decorates."""
    if not _bookings_state(g.tenant_id)["visible"]:
        return None
    try:
        return fn(context().settings, g.tenant_id, *args, now=_utcnow(), viewer=_viewer(),
                  **kwargs)
    except Exception:  # noqa: BLE001
        logging.getLogger("platform_admin.tenant_dashboard").warning("bookings card lookup failed")
        return None


def _uuid_or_none(value):
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError):
        return None


def _date_or_none(value):
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


# ----- Calendar (Phase 2b)
@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bookings")
@member_required
@bookings_required
def bookings_home(tenant_id):
    settings = context().settings
    mine = bookings_service.own_staff(settings, g.tenant_id, str(g.tenant_user_id))
    data = bookings_service.calendar_data(
        settings, g.tenant_id, day=_date_or_none(request.args.get("date")),
        view="week" if request.args.get("view") == "week" else "day",
        staff_id=_uuid_or_none(request.args.get("staff")),
        show_cancelled=request.args.get("cancelled") == "1", now=_utcnow(),
        preferred_staff_id=str(mine["id"]) if mine else None, viewer=_viewer())
    return render_template("tenant/bookings_calendar.html", data=data, active_tab="calendar")


# ----- List
@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bookings/list")
@member_required
@bookings_required
def bookings_list(tenant_id):
    data = bookings_service.list_page(context().settings, g.tenant_id, request.args,
                                      now=_utcnow(), viewer=_viewer())
    query = {k: v for k, v in data["filters"].items() if v}
    return render_template("tenant/bookings_list.html", data=data, query=query,
                           when=_when_formatter(data["tz"]), active_tab="list")


# ----- Insights (Phase 5a): owner only, read-only numbers
@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bookings/analytics")
@bookings_owner_required
def bookings_insights(tenant_id):
    settings = context().settings
    zone = _tenant_zone(settings)
    chosen = booking_insights_service.resolve_range(request.args, _utcnow().astimezone(zone).date())
    data = None
    if chosen["error"] is None:
        data = booking_insights_service.insights(settings, g.tenant_id, chosen["first"],
                                                 chosen["last"])
    return render_template("tenant/bookings_insights.html", chosen=chosen, data=data,
                           presets=booking_insights_service.PRESETS, active_tab="insights"), (
        400 if chosen["error"] else 200)


# ----- New booking / walk-in
_NEW_GET_FIELDS = ("service_id", "staff_id", "date")


def _render_new(form, error=None, status=200):
    settings = context().settings
    choices = bookings_service.new_booking_choices(settings, g.tenant_id, viewer=_viewer())
    tz = choices["tz"]
    today = _utcnow().astimezone(tz).date()
    day = _date_or_none(form.get("date")) or today
    service_id = _uuid_or_none(form.get("service_id"))
    service = next((s for s in choices["services"] if str(s["id"]) == service_id), None)
    staff_id = _uuid_or_none(form.get("staff_id"))
    if service is None or staff_id not in {str(m["id"]) for m in service["staff"]}:
        staff_id = None
    own_only_problem = None
    if choices["own_only"]:
        # Own-calendar rule: the staff member books only themselves, never "any specialist".
        staff_id = choices["own_staff_id"] if service and service["staff"] else None
        if choices["no_profile"]:
            own_only_problem = choices["no_profile_note"]
        elif service is not None and staff_id is None:
            own_only_problem = "You are not assigned to this service, so you cannot book it."
    customer_id = _uuid_or_none(form.get("customer_id"))
    selected = (bookings_service.customer_summary(settings, g.tenant_id, customer_id)
                if customer_id else None)
    query = (form.get("q") or "").strip()
    matches = bookings_service.search_customers(settings, g.tenant_id, query) if query else []
    slots, slots_error = None, own_only_problem
    if service is not None and own_only_problem is None:
        try:
            slots = bookings_service.slot_options(settings, g.tenant_id, str(service["id"]), day,
                                                  staff_id, now=_utcnow())["slots"]
        except ServiceError as problem:
            slots_error = problem.message
    values = {
        "customer_id": selected["id"] if selected else "", "q": query,
        "new_name": (form.get("new_name") or "").strip(),
        "new_phone": (form.get("new_phone") or "").strip(),
        "service_id": service_id or "", "staff_id": staff_id or "", "date": day.isoformat(),
        "notes": form.get("notes") or "",
        "source": form.get("source") if form.get("source") in ("dashboard", "phone") else "dashboard",
        "form_token": form.get("form_token") or uuid.uuid4().hex}
    return render_template(
        "tenant/bookings_new.html", values=values, services=choices["services"], service=service,
        selected=selected, matches=matches, slots=slots, slots_error=slots_error, error=error,
        own_only=choices["own_only"],
        today=today.isoformat(), tz_name=str(tz), active_tab="new"), status


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bookings/new")
@member_required
@bookings_required
def bookings_new(tenant_id):
    # Only non-personal prefill travels in the URL (service, specialist, date for the slot list);
    # customer search, new contact details and notes are accepted from the POSTed form only, so a
    # phone number or name can never end up in a URL, a browser history or an access log.
    return _render_new({k: request.args[k] for k in _NEW_GET_FIELDS if request.args.get(k)})


def _new_form() -> dict:
    """The posted form, with the customer picked from the search results (or kept from before)."""
    data = request.form.to_dict()
    data["customer_id"] = request.form.get("customer_id") or request.form.get("keep_customer_id") or ""
    return data


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/new")
@member_required
@bookings_required
def bookings_create(tenant_id):
    # A slot button posts ``slot`` (book that time); "Walk-in" posts ``action=walkin``; anything
    # else ("Show times", pressing Enter) just reloads the form with the slots.
    action = "walkin" if request.form.get("action") == "walkin" else (
        "book" if request.form.get("slot") else None)
    form = _new_form()
    if action is None:
        return _render_new(form)
    try:
        booking = bookings_service.create_booking(
            context().settings, str(g.tenant_user_id), g.tenant_id, g.tenant_role,
            form, now=_utcnow(), walk_in=action == "walkin")
    except ServiceError as problem:
        if problem.status == 403:
            raise
        return _render_new(form, error=problem.message, status=problem.status)
    if not booking.get("replayed"):
        flash(f"Booking {booking['reference']} saved.")
    return redirect(_bk("bookings_detail", booking_id=booking["id"]))


# ----- Booking detail and actions
def _render_detail(booking_id, error=None, status=200):
    data = bookings_service.booking_detail(context().settings, g.tenant_id, str(booking_id),
                                           g.tenant_role, now=_utcnow(),
                                           user_id=str(g.tenant_user_id))
    return render_template("tenant/bookings_detail.html", error=error,
                           when=_when_formatter(data["tz"]), active_tab="calendar",
                           message_labels=booking_reminders_service.KIND_LABELS,
                           message_status_labels=booking_reminders_service.STATUS_LABELS,
                           reason_labels=automations_service.REASON_LABELS, **data), status


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bookings/<uuid:booking_id>")
@member_required
@bookings_required
def bookings_detail(tenant_id, booking_id):
    return _render_detail(booking_id)


def _booking_change(booking_id, work, message, render=None):
    try:
        work()
    except ServiceError as problem:
        if problem.status in (403, 404):
            raise
        return (render or _render_detail)(booking_id, error=problem.message, status=problem.status)
    flash(message)
    return redirect(_bk("bookings_detail", booking_id=booking_id))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/<uuid:booking_id>/status")
@member_required
@bookings_required
def bookings_status(tenant_id, booking_id):
    labels = {"confirmed": "Booking confirmed.", "completed": "Marked as completed.",
              "no_show": "Marked as no-show."}
    status = request.form.get("status")
    if status not in labels:
        abort(400)
    return _booking_change(booking_id, lambda: bookings_service.set_booking_status(
        context().settings, str(g.tenant_user_id), g.tenant_id, g.tenant_role, str(booking_id),
        request.form, now=_utcnow()), labels[status])


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/<uuid:booking_id>/note")
@member_required
@bookings_required
def bookings_note(tenant_id, booking_id):
    return _booking_change(booking_id, lambda: bookings_service.save_booking_note(
        context().settings, str(g.tenant_user_id), g.tenant_id, g.tenant_role, str(booking_id),
        request.form), "Note saved.")


def _render_cancel(booking_id, error=None, status=200):
    data = bookings_service.booking_detail(context().settings, g.tenant_id, str(booking_id),
                                           g.tenant_role, now=_utcnow(),
                                           user_id=str(g.tenant_user_id))
    return render_template("tenant/bookings_cancel.html", error=error,
                           when=_when_formatter(data["tz"]), active_tab="calendar", **data), status


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bookings/<uuid:booking_id>/cancel")
@member_required
@bookings_required
def bookings_cancel_confirm(tenant_id, booking_id):
    return _render_cancel(booking_id)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/<uuid:booking_id>/cancel")
@member_required
@bookings_required
def bookings_cancel(tenant_id, booking_id):
    return _booking_change(booking_id, lambda: bookings_service.cancel_booking(
        context().settings, str(g.tenant_user_id), g.tenant_id, g.tenant_role, str(booking_id),
        request.form, now=_utcnow()), "Booking cancelled.", render=_render_cancel)


def _render_reschedule(booking_id, form, error=None, status=200):
    settings = context().settings
    data = bookings_service.booking_detail(settings, g.tenant_id, str(booking_id), g.tenant_role,
                                           now=_utcnow(), user_id=str(g.tenant_user_id))
    booking, tz = data["booking"], data["tz"]
    choices = bookings_service.new_booking_choices(settings, g.tenant_id, viewer=_viewer())
    service = next((s for s in choices["services"] if str(s["id"]) == str(booking["service_id"])),
                   None)
    members = service["staff"] if service else []
    staff_id = _uuid_or_none(form.get("staff_id")) or str(booking["staff_id"])
    if staff_id not in {str(m["id"]) for m in members}:
        staff_id = str(booking["staff_id"])
    today = _utcnow().astimezone(tz).date()
    day = _date_or_none(form.get("date")) or max(today, booking["start_at"].astimezone(tz).date())
    slots, slots_error = None, None
    if service is not None:
        try:
            slots = bookings_service.slot_options(
                settings, g.tenant_id, str(service["id"]), day, staff_id, now=_utcnow(),
                exclude_booking_id=str(booking["id"]))["slots"]
        except ServiceError as problem:
            slots_error = problem.message
    else:
        slots_error = "This service is no longer offered, so the booking cannot be moved."
    return render_template(
        "tenant/bookings_reschedule.html", error=error, when=_when_formatter(tz), slots=slots,
        slots_error=slots_error, members=members, staff_id=staff_id, date=day.isoformat(),
        active_tab="calendar", **data), status


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bookings/<uuid:booking_id>/reschedule")
@member_required
@bookings_required
def bookings_reschedule_form(tenant_id, booking_id):
    return _render_reschedule(booking_id, request.args)


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/<uuid:booking_id>/reschedule")
@member_required
@bookings_required
def bookings_reschedule(tenant_id, booking_id):
    if not request.form.get("slot"):
        return _render_reschedule(booking_id, request.form)      # "Show times"
    return _booking_change(
        booking_id, lambda: bookings_service.reschedule_booking(
            context().settings, str(g.tenant_user_id), g.tenant_id, g.tenant_role, str(booking_id),
            request.form, now=_utcnow()), "Booking moved.",
        render=lambda bid, error, status: _render_reschedule(bid, request.form, error, status))


# ----- services
def _render_service(service_id=None, form=None, error=None, status=200):
    settings = context().settings
    if service_id:
        data = bookings_service.service_detail(settings, g.tenant_id, service_id)
    else:
        data = {"service": None, "staff": [],
                "products": bookings_service.product_choices(settings, g.tenant_id)}
    model = _bookings_state(g.tenant_id)["model"]
    return render_template(
        "tenant/bookings_service.html", data=data, form=form, error=error, can_edit=_is_owner(),
        model=model, active_tab="services"), status


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bookings/services")
@member_required
@bookings_setup_required
def bookings_services(tenant_id):
    services = bookings_service.services_overview(context().settings, g.tenant_id)
    return render_template("tenant/bookings_services.html", services=services,
                           currency=_tenant_currency(context().settings),
                           can_edit=_is_owner(), active_tab="services")


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bookings/services/new")
@bookings_setup_owner_required
def bookings_service_new(tenant_id):
    return _render_service()


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/services/new")
@bookings_setup_owner_required
def bookings_service_create(tenant_id):
    try:
        service_id = bookings_service.create_service(context().settings, str(g.tenant_user_id),
                                                     g.tenant_id,
                                                     plan_gate.strip_booking_advanced(request.form))
    except ServiceError as error:
        return _form_failure(error, lambda **kw: _render_service(form=request.form, **kw))
    flash("Service created. Now choose who performs it.")
    return redirect(_bk("bookings_service_detail", service_id=service_id))


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bookings/services/<uuid:service_id>")
@member_required
@bookings_setup_required
def bookings_service_detail(tenant_id, service_id):
    return _render_service(str(service_id))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/services/<uuid:service_id>")
@bookings_setup_owner_required
def bookings_service_update(tenant_id, service_id):
    try:
        bookings_service.update_service(context().settings, str(g.tenant_user_id), g.tenant_id,
                                        str(service_id),
                                        plan_gate.strip_booking_advanced(request.form))
    except ServiceError as error:
        return _form_failure(error, lambda **kw: _render_service(str(service_id),
                                                                 form=request.form, **kw))
    flash("Service saved.")
    return redirect(_bk("bookings_service_detail", service_id=service_id))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/services/<uuid:service_id>/<action>")
@bookings_setup_owner_required
def bookings_service_state(tenant_id, service_id, action):
    if action not in ("archive", "restore"):
        abort(404)
    bookings_service.set_service_active(context().settings, str(g.tenant_user_id), g.tenant_id,
                                        str(service_id), action == "restore")
    flash("Service archived. It is hidden from new bookings; existing bookings are kept."
          if action == "archive" else "Service restored.")
    return redirect(_bk("bookings_services"))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/services/<uuid:service_id>/staff")
@bookings_setup_owner_required
def bookings_service_staff(tenant_id, service_id):
    try:
        bookings_service.save_service_staff(context().settings, str(g.tenant_user_id),
                                            g.tenant_id, str(service_id), request.form,
                                            role=g.tenant_role)
    except ServiceError as error:
        return _form_failure(error, lambda **kw: _render_service(str(service_id),
                                                                 form=request.form, **kw))
    flash("Specialists saved.")
    return redirect(_bk("bookings_service_detail", service_id=service_id))


# ----- team
def _render_team(error=None, status=200, form=None, **_):
    settings = context().settings
    data = bookings_service.team_overview(settings, g.tenant_id, datetime.now(timezone.utc))
    _hide_numbers(data["staff"], None if _is_owner() else
                  bookings_service.own_staff(settings, g.tenant_id, str(g.tenant_user_id)))
    closures = [{**c, "label": _range_label(c, data["tz"])} for c in data["closures"]]
    return render_template("tenant/bookings_team.html", staff=data["staff"], closures=closures,
                           can_edit=_is_owner(), error=error, form=form, active_tab="team",
                           defaults=bookings_service.time_off_fields(None, data["tz"])), status


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bookings/team")
@member_required
@bookings_setup_required
def bookings_team(tenant_id):
    return _render_team()


def _render_staff_form(staff_id=None, form=None, error=None, status=200):
    settings = context().settings
    staff = None
    if staff_id:
        staff = bookings_service.staff_detail(
            settings, g.tenant_id, staff_id, datetime.now(timezone.utc).date(),
            datetime.now(timezone.utc))["staff"]
    members = bookings_service.member_choices(settings, g.tenant_id, str(g.tenant_user_id))
    return render_template("tenant/bookings_staff.html", staff=staff, members=members, form=form,
                           error=error, can_edit=_is_owner(), active_tab="team",
                           tz=_tenant_zone(settings), **_staff_message_labels()), status


def _staff_message_labels():
    return {"staff_message_labels": booking_staff_alerts_service.KIND_LABELS,
            "staff_status_labels": booking_staff_alerts_service.STATUS_LABELS,
            "reason_labels": automations_service.REASON_LABELS}


def _intervals(rows, form=None):
    """Weekday -> [(start, end)] shown in the hours editor, plus two blank rows per day (the
    "add interval" for a break or a split shift needs no JavaScript)."""
    days: dict[int, list[tuple[str, str]]] = {d: [] for d in range(1, 8)}
    if form is not None:
        for day in range(1, 8):
            starts, ends = form.getlist(f"start_{day}"), form.getlist(f"end_{day}")
            days[day] = [(a, b) for a, b in zip(starts, ends) if a.strip() or b.strip()]
    else:
        for row in rows:
            days[row["weekday"]].append((row["start_time"].strftime("%H:%M"),
                                         row["end_time"].strftime("%H:%M")))
    return {day: pairs + [("", "")] * 2 for day, pairs in days.items()}


def _render_staff(staff_id, error=None, status=200, form=None, hours_error=None,
                  time_off_error=None, **_):
    settings = context().settings
    now = datetime.now(timezone.utc)
    zone_today = datetime.now(_tenant_zone(settings)).date()
    data = bookings_service.staff_detail(settings, g.tenant_id, staff_id, zone_today, now)
    mine = bookings_service.own_staff(settings, g.tenant_id, str(g.tenant_user_id))
    _hide_numbers([data["staff"]], mine)
    can_time_off = _is_owner() or (mine is not None and str(mine["id"]) == str(staff_id))
    entries = [{**e, "label": _range_label(e, data["tz"])} for e in data["time_off"]]
    members = bookings_service.member_choices(settings, g.tenant_id, str(g.tenant_user_id))
    hours_form = form if hours_error else None
    return render_template(
        "tenant/bookings_staff.html", staff=data["staff"], members=members,
        form=form if error else None, error=error, can_edit=_is_owner(), active_tab="team",
        intervals=_intervals(data["current"], hours_form), upcoming=data["upcoming"],
        has_schedule=bool(data["current"] or data["upcoming"]), hours_error=hours_error,
        hours_form=hours_form, today=zone_today, time_off=entries, can_time_off=can_time_off,
        time_off_error=time_off_error, time_off_form=form if time_off_error else None,
        time_off_defaults=bookings_service.time_off_fields(None, data["tz"]),
        weekdays=("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
        tz=data["tz"], **_staff_message_labels(),
    ), status


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bookings/team/new")
@bookings_setup_owner_required
def bookings_staff_new(tenant_id):
    return _render_staff_form()


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/team/new")
@bookings_setup_owner_required
def bookings_staff_create(tenant_id):
    try:
        staff_id = bookings_service.create_staff(context().settings, str(g.tenant_user_id),
                                                 g.tenant_id, request.form)
    except ServiceError as error:
        return _form_failure(error, lambda **kw: _render_staff_form(form=request.form, **kw))
    flash("Specialist added. Set their weekly hours next.")
    return redirect(_bk("bookings_staff_detail", staff_id=staff_id))


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bookings/team/<uuid:staff_id>")
@member_required
@bookings_setup_required
def bookings_staff_detail(tenant_id, staff_id):
    return _render_staff(str(staff_id))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/team/<uuid:staff_id>")
@bookings_setup_owner_required
def bookings_staff_update(tenant_id, staff_id):
    try:
        bookings_service.update_staff(context().settings, str(g.tenant_user_id), g.tenant_id,
                                      str(staff_id), request.form)
    except ServiceError as error:
        return _form_failure(error, lambda **kw: _render_staff(str(staff_id), form=request.form,
                                                               **kw))
    flash("Specialist saved. A changed WhatsApp number must be verified again.")
    return redirect(_bk("bookings_staff_detail", staff_id=staff_id))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/team/<uuid:staff_id>/verify")
@bookings_setup_owner_required
def bookings_staff_verify(tenant_id, staff_id):
    """Phase 3b: a one-time code the specialist sends as ``VERIFY <code>`` from their number."""
    try:
        code = bookings_service.request_verification(context().settings, str(g.tenant_user_id),
                                                     g.tenant_id, str(staff_id))
    except ServiceError as error:
        return _form_failure(error, lambda **kw: _render_staff(str(staff_id), **kw))
    flash(f"Verification code: {code}. Ask the specialist to send \"VERIFY {code}\" from their "
          f"WhatsApp number to your business number within "
          f"{bookings_service.core.VERIFY_MINUTES} minutes. The code is shown only once.")
    return redirect(_bk("bookings_staff_detail", staff_id=staff_id))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/team/<uuid:staff_id>/alerts")
@bookings_setup_owner_required
def bookings_staff_alerts(tenant_id, staff_id):
    try:
        bookings_service.save_staff_alerts(context().settings, str(g.tenant_user_id),
                                           g.tenant_id, str(staff_id), request.form)
    except ServiceError as error:
        return _form_failure(error, lambda **kw: _render_staff(str(staff_id), **kw))
    flash("Alert settings saved.")
    return redirect(_bk("bookings_staff_detail", staff_id=staff_id))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/team/<uuid:staff_id>/<action>")
@bookings_setup_owner_required
def bookings_staff_state(tenant_id, staff_id, action):
    if action not in ("deactivate", "activate"):
        abort(404)
    bookings_service.set_staff_active(context().settings, str(g.tenant_user_id), g.tenant_id,
                                      str(staff_id), action == "activate")
    flash("Specialist deactivated: no new bookings are offered for them."
          if action == "deactivate" else "Specialist activated.")
    return redirect(_bk("bookings_team"))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/team/<uuid:staff_id>/hours")
@bookings_setup_owner_required
def bookings_staff_hours(tenant_id, staff_id):
    try:
        bookings_service.save_weekly_hours(context().settings, str(g.tenant_user_id), g.tenant_id,
                                           str(staff_id), request.form)
    except ServiceError as error:
        return _form_failure(error, lambda **kw: _render_staff(
            str(staff_id), form=request.form, hours_error=kw["error"], status=kw["status"]))
    flash("Weekly hours saved.")
    return redirect(_bk("bookings_staff_detail", staff_id=staff_id))


# ----- time off and closures
@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/team/<uuid:staff_id>/time-off")
@member_required
@bookings_setup_required
def bookings_time_off_add(tenant_id, staff_id):
    try:
        bookings_service.save_time_off(context().settings, str(g.tenant_user_id), g.tenant_id,
                                       g.tenant_role, request.form, staff_id=str(staff_id))
    except ServiceError as error:
        return _form_failure(error, lambda **kw: _render_staff(
            str(staff_id), form=request.form, time_off_error=kw["error"], status=kw["status"]))
    flash("Time off added.")
    return redirect(_bk("bookings_staff_detail", staff_id=staff_id))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/closures")
@bookings_setup_owner_required
def bookings_closure_add(tenant_id):
    try:
        bookings_service.save_time_off(context().settings, str(g.tenant_user_id), g.tenant_id,
                                       g.tenant_role, request.form, staff_id=None)
    except ServiceError as error:
        return _form_failure(error, lambda **kw: _render_team(form=request.form, **kw))
    flash("Closure added. Nobody can be booked during it.")
    return redirect(_bk("bookings_team"))


def _render_time_off_edit(entry_id, form=None, error=None, status=200):
    data = bookings_service.time_off_entry(context().settings, g.tenant_id, entry_id)
    mine = None
    if not _is_owner():
        mine = bookings_service.own_staff(context().settings, g.tenant_id, str(g.tenant_user_id))
        if data["staff"] is None or mine is None or str(mine["id"]) != str(data["staff"]["id"]):
            raise ServiceError("You can only change your own time off.", 403)
    return render_template(
        "tenant/bookings_time_off.html", entry=data["entry"], staff=data["staff"], error=error,
        values=form if form is not None else bookings_service.time_off_fields(
            data["entry"], data["tz"]), active_tab="team"), status


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bookings/time-off/<uuid:entry_id>")
@member_required
@bookings_setup_required
def bookings_time_off_edit(tenant_id, entry_id):
    return _render_time_off_edit(str(entry_id))


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/time-off/<uuid:entry_id>")
@member_required
@bookings_setup_required
def bookings_time_off_save(tenant_id, entry_id):
    try:
        bookings_service.save_time_off(context().settings, str(g.tenant_user_id), g.tenant_id,
                                       g.tenant_role, request.form, entry_id=str(entry_id))
    except ServiceError as error:
        return _form_failure(error, lambda **kw: _render_time_off_edit(
            str(entry_id), form=_flat(request.form), **kw))
    flash("Time off saved.")
    entry = bookings_service.time_off_entry(context().settings, g.tenant_id, str(entry_id))
    if entry["staff"]:
        return redirect(_bk("bookings_staff_detail", staff_id=entry["staff"]["id"]))
    return redirect(_bk("bookings_team"))


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bookings/time-off/<uuid:entry_id>/remove")
@member_required
@bookings_setup_required
def bookings_time_off_remove_confirm(tenant_id, entry_id):
    # A normal page (no JavaScript dialog): it shows what will be removed and posts to the route
    # below. Who may remove is the same rule as editing (a staff login: only its own entries).
    data = bookings_service.time_off_entry(context().settings, g.tenant_id, str(entry_id))
    if not _is_owner():
        mine = bookings_service.own_staff(context().settings, g.tenant_id, str(g.tenant_user_id))
        if data["staff"] is None or mine is None or str(mine["id"]) != str(data["staff"]["id"]):
            raise ServiceError("You can only change your own time off.", 403)
    return render_template("tenant/bookings_time_off_remove.html", entry=data["entry"],
                           staff=data["staff"], label=_range_label(data["entry"], data["tz"]),
                           active_tab="team")


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/time-off/<uuid:entry_id>/remove")
@member_required
@bookings_setup_required
def bookings_time_off_remove(tenant_id, entry_id):
    staff_id = bookings_service.delete_time_off(context().settings, str(g.tenant_user_id),
                                                g.tenant_id, g.tenant_role, str(entry_id))
    flash("Time off removed. That time can be booked again."
          if staff_id else "Closure removed. That time can be booked again.")
    if staff_id:
        return redirect(_bk("bookings_staff_detail", staff_id=staff_id))
    return redirect(_bk("bookings_team"))


def _flat(form) -> dict:
    return {key: form.get(key) for key in form}


# ----- settings
def _render_settings(form=None, error=None, status=200):
    data = bookings_service.get_booking_settings(context().settings, g.tenant_id)
    return render_template("tenant/bookings_settings.html", data=data, form=form, error=error,
                           active_tab="settings"), status


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/bookings/settings")
@bookings_setup_owner_required
def bookings_settings(tenant_id):
    return _render_settings()


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/bookings/settings")
@bookings_setup_owner_required
def bookings_settings_save(tenant_id):
    try:
        bookings_service.save_booking_settings(context().settings, str(g.tenant_user_id),
                                               g.tenant_id,
                                               plan_gate.strip_booking_advanced(request.form))
    except ServiceError as error:
        return _form_failure(error, lambda **kw: _render_settings(form=request.form, **kw))
    flash("Booking settings saved.")
    return redirect(_bk("bookings_settings"))
