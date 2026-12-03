"""Tenant portal dashboard: read-only views of one tenant's operational data.

Every route runs behind ``member_required``/``owner_required``, which re-check
active membership of the URL's tenant against the database on *every* request;
the services themselves stay inside the per-tenant RLS model
(``tenant_id = app.current_tenant_id()``). Views are read-only: this milestone
adds no writes, no invitations, no member management and no messaging.
"""

from __future__ import annotations

import io
import logging
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import (
    Blueprint,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)

from saas import quotations as saas_quotations
from saas import tenant_membership

from ..authz import (
    clear_tenant_session,
    context,
    member_required,
    owner_required,
    tenant_session_required,
)
from ..services import (
    assistant_summary,
    bot_quality_owner as quality_service,
    automation_pump,
    automations as automations_service,
    broadcast_pump,
    broadcasts as broadcasts_service,
    quotation_followups as followups_service,
    restock as restock_service,
    catalogue as catalogue_service,
    conversation_control,
    customers as customers_service,
    embedded_signup,
    handover as handover_service,
    message_templates as templates_service,
    outbound_dispatch,
    quotations as quotations_service,
    tenant_overview,
    tenants as tenants_service,
    whatsapp as whatsapp_service,
)
from ..services.validation import ServiceError

tenant_dashboard_bp = Blueprint("tenant_dashboard", __name__)

#: Business names for the app bar and sidebar: {tenant_id: (name, fetched_at)}. Read only after the
#: membership check has put the tenant in ``g``; a short TTL keeps a renamed business current.
_NAME_CACHE: dict[str, tuple[str, float]] = {}
_NAME_TTL_SECONDS = 300


@tenant_dashboard_bp.app_context_processor
def _workspace_name() -> dict:
    tenant_id = g.get("tenant_id")
    if not tenant_id:
        return {}
    now = time.monotonic()
    cached = _NAME_CACHE.get(tenant_id)
    if cached and now - cached[1] < _NAME_TTL_SECONDS:
        return {"workspace_name": cached[0]}
    try:
        tenant = tenants_service.get_profile(context().settings, tenant_id).get("tenant") or {}
        name = str(tenant.get("name") or "").strip() or "Your business"
    except Exception:  # noqa: BLE001 - the page must render without the name
        logging.getLogger("platform_admin.tenant_dashboard").warning(
            "business name lookup for the app shell failed")
        return {"workspace_name": "Your business"}
    if len(_NAME_CACHE) > 500:
        _NAME_CACHE.clear()
    _NAME_CACHE[tenant_id] = (name, now)
    return {"workspace_name": name}


MESSAGE_PAGE = 50


def _tenant_zone(settings) -> ZoneInfo:
    try:
        name = (tenants_service.get_profile(settings, g.tenant_id).get("settings") or {}).get(
            "timezone"
        )
        return ZoneInfo(str(name or "Africa/Nairobi"))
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


def _page_arg() -> int:
    try:
        return max(1, int(request.args.get("page", "1")))
    except ValueError:
        return 1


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
        return redirect(
            url_for("tenant_dashboard.tenant_home", tenant_id=memberships[0]["tenant_id"])
        )
    return render_template("tenant/select.html", memberships=memberships)


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/")
@member_required
def tenant_home(tenant_id):
    settings = context().settings
    profile = tenants_service.get_profile(settings, g.tenant_id)
    summary = handover_service.status_summary(settings, g.tenant_id, hide_simulator=True)
    # The figures are a convenience: if one lookup fails the page still opens,
    # with that section saying it is unavailable rather than showing wrong zeros.
    try:
        stats = tenant_overview.snapshot(settings, g.tenant_id)
    except Exception:  # noqa: BLE001
        logging.getLogger("platform_admin.tenant_dashboard").warning("overview figures failed")
        stats = None
    try:
        automations = tenant_overview.automation_states(settings, g.tenant_id)
    except Exception:  # noqa: BLE001
        logging.getLogger("platform_admin.tenant_dashboard").warning("overview automations failed")
        automations = None
    return render_template(
        "tenant/overview.html", profile=profile, stats=stats, automations=automations,
        handovers=tenant_overview.handover_groups(summary),
        handover_labels=tenant_overview.HANDOVER_LABELS,
    )


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/catalogue")
@member_required
def catalogue(tenant_id):
    products = catalogue_service.list_catalogue(context().settings, g.tenant_id)
    return render_template("tenant/catalogue.html", products=products)


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/enquiries")
@member_required
def enquiries(tenant_id):
    page = _page_arg()
    settings = context().settings
    rows, total = customers_service.list_customers(
        settings, g.tenant_id, page=page, hide_simulator=True)
    return render_template(
        "tenant/enquiries.html", rows=rows, total=total, page=page, page_size=20,
        fmt_time=_time_formatter(_tenant_zone(settings)),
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
    return render_template(
        "tenant/enquiry_detail.html", customer=customer, conversations=conversations,
        fmt_time=_time_formatter(_tenant_zone(context().settings)),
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
    rows = quotations_service.list_quotations(context().settings, g.tenant_id)
    return render_template(
        "tenant/quotations.html", rows=rows, labels=saas_quotations.LIFECYCLE_LABELS
    )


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
        raise ServiceError("Sending is disabled in this environment.", 503)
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
    settings = context().settings
    rows = handover_service.tenant_requests(settings, g.tenant_id, hide_simulator=True)
    summary = handover_service.status_summary(settings, g.tenant_id, hide_simulator=True)
    return render_template(
        "tenant/handovers.html", rows=rows, summary=summary,
        fmt_time=_time_formatter(_tenant_zone(settings)),
    )


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/settings")
@owner_required
def settings(tenant_id):
    profile = tenants_service.get_profile(context().settings, g.tenant_id)
    return render_template("tenant/settings.html", profile=profile)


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


def _render_inbox(selected_id: str | None):
    settings = context().settings
    search = (request.args.get("q") or "").strip() or None
    status = (request.args.get("status") or "").strip() or None
    view = (request.args.get("view") or "").strip() or None
    page = _page_arg()
    threads, total = customers_service.inbox_threads(
        settings,
        g.tenant_id,
        search=search,
        status=status,
        view=view,
        page=page,
        hide_simulator=True,
    )
    for thread in threads:
        thread["indicator"] = conversation_control.indicator(
            thread.get("ai_mode"), thread.get("needs_attention")
        )
    selected = None
    messages: list = []
    older = None
    customer = None
    indicator = None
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
    signature = customers_service.inbox_signature(settings, g.tenant_id, selected_id)
    return render_template(
        "tenant/inbox.html",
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
        indicator_labels=conversation_control.INDICATOR_LABELS,
        search=search,
        status=status,
        view=view,
        signature=signature,
        fmt_time=_time_formatter(_tenant_zone(settings)),
        sending_enabled=settings.whatsapp_send_enabled,
    )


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
    flash("Conversation mode updated." if result == "changed" else "Conversation mode unchanged.")
    return redirect(
        url_for("tenant_dashboard.inbox_conversation", tenant_id=g.tenant_id, conversation_id=conversation_id)
    )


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


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/inbox/<uuid:conversation_id>/reply")
@member_required
def inbox_reply(tenant_id, conversation_id):
    settings = context().settings
    # Sending is rejected BEFORE any write: no mode change, no audit event and no
    # message row are recorded while WhatsApp sending is disabled.
    if not settings.whatsapp_send_enabled:
        raise ServiceError("Sending is disabled in this environment.", 503)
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
    elif outcome.kind == "failed":
        flash("Reply failed to send.", "error")
    else:
        flash("Reply outcome unknown - pending reconciliation.", "error")
    return redirect(
        url_for("tenant_dashboard.inbox_conversation", tenant_id=g.tenant_id, conversation_id=conversation_id)
    )


# -- WhatsApp Embedded Signup (tenant OWNERS only) ----------------------------------------
@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/whatsapp")
@owner_required
def whatsapp_connect(tenant_id):
    settings = context().settings
    enabled, reason = embedded_signup.availability(settings)
    state = embedded_signup.overview(settings, g.tenant_id)
    g.csp_allow_meta_sdk = enabled and state["schema"]
    return render_template(
        "tenant/whatsapp_connect.html",
        enabled=enabled and state["schema"],
        reason=reason if state["schema"] else "WhatsApp signup is not enabled on this server yet.",
        latest=state["latest"],
        channels=state["channels"],
        labels=embedded_signup.STATUS_LABELS,
        resumable=embedded_signup.RESUMABLE,
    )


@tenant_dashboard_bp.post("/t/<uuid:tenant_id>/whatsapp/connect/start")
@owner_required
def whatsapp_connect_start(tenant_id):
    try:
        started = embedded_signup.start(context().settings, g.tenant_id, str(g.tenant_user_id))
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
    try:
        result = embedded_signup.complete(
            context().settings, g.tenant_id, str(g.tenant_user_id), form
        )
    except ServiceError as error:
        return jsonify(ok=False, error=error.message), error.status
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


# -- WhatsApp message templates ----------------------------------------------------------
def _template_form() -> dict:
    form = {key: request.form.get(key) for key in (
        "channel_id", "name", "language", "category", "header_text", "body_text", "footer_text")}
    for key in ("var_name", "var_example", "var_description"):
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


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/templates")
@member_required
def templates(tenant_id):
    settings = context().settings
    listing = templates_service.list_templates(settings, g.tenant_id)
    return render_template("tenant/templates.html", schema=listing["schema"],
                           templates=listing["templates"], labels=templates_service.STATUS_LABELS,
                           assigned=automations_service.assignments(settings, g.tenant_id),
                           automation_labels=automations_service.USE_LABELS,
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
            starter = templates_service.STARTERS.get(request.form.get("starter") or "")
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
        languages=templates_service.LANGUAGES, starters=templates_service.STARTERS,
        category_reason=category_reason, editing=False,
        validation=templates_service.validate(draft) if draft.get("body_text") else None,
        preview=templates_service.render_preview(draft),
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
        preview=templates_service.render_preview(template), ai_enabled=False)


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
        raise ServiceError("Sending is disabled in this environment.", 503)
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
    elif outcome.kind == "failed":
        flash("Template message failed to send.", "error")
    else:
        flash("Template message outcome unknown - pending reconciliation.", "error")
    return redirect(url_for("tenant_dashboard.inbox_conversation", tenant_id=g.tenant_id,
                            conversation_id=conversation_id))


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


@tenant_dashboard_bp.get("/t/<uuid:tenant_id>/automations")
@member_required
def automations(tenant_id):
    settings = context().settings
    data = automations_service.overview(settings, g.tenant_id)
    zone = _tenant_zone(settings)
    return render_template(
        "tenant/automations.html", data=data, fmt_time=_time_formatter(zone),
        reasons=automations_service.REASON_LABELS,
        followup_labels=followups_service.STATUS_LABELS,
        restock_labels=restock_service.STATUS_LABELS,
        variables=automations_service.VARIABLES,
        sender_enabled=automation_pump.enabled(settings),
        templates_labels=templates_service.STATUS_LABELS,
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
