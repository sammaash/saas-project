"""Bot Studio routes (platform administrators only).

Registered on ``admin_bp`` by ``platform_admin.routes`` (imported at the end of that
module). Every mutating route is a CSRF-protected POST behind ``admin_required``; the
service layer runs in the tenant's RLS transaction and audits every action.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from flask import abort, flash, redirect, render_template, request, url_for

from ..authz import admin_required, context
from ..services import bot_quality_leaderboard as leaderboard_service
from ..services import bot_studio as studio_service
from ..services import tenants as tenant_service
from ..services.validation import ServiceError
from . import _tenant, admin_bp, health
from flask import g

def _uuid(value: str) -> str:
    """The canonical form of a UUID path value; anything else is a 404 (review D3)."""
    try:
        return str(uuid.UUID(str(value or "")))
    except (ValueError, AttributeError):
        abort(404)


#: UX redesign 2026-12: Bot Studio is one workspace with these areas (``?s=``). Every area is
#: rendered in the same page; the selected one is shown first.
AREAS = ("home", "instructions", "knowledge", "behaviour", "channel", "test", "quality", "advanced")
_ANCHOR_AREA = {"quality": "quality", "critical-rules": "quality", "knowledge": "knowledge",
                "guidelines": "instructions"}


def _back(tenant_id: str, anchor: str = "quality"):
    area = _ANCHOR_AREA.get(anchor, "home")
    return redirect(url_for("admin.tenant_studio", tenant_id=tenant_id, s=area) + f"#{anchor}")


def render_studio(tenant: dict, *, area: str | None = None, rules: dict | None = None):
    """Bot Studio: the single place where a business's assistant is configured, tested,
    evaluated and made live. ``rules`` is the configuration-section context (formerly the
    "Rules / AI" tab); it is built here when the caller has not built it (with errors)."""
    if rules is None:
        from . import rules_context  # noqa: PLC0415

        rules = rules_context(tenant)
    area = area if area in AREAS else (request.args.get("s") if request.args.get("s") in AREAS else "home")
    data = studio_service.overview(context().settings, tenant["id"])
    # Studio -> Test embeds the playground chat. It reuses the playground's session history and
    # JSON API (playground.js), so a conversation continues between here and the full page.
    from . import _playground_histories  # noqa: PLC0415

    from ..services import bot_config as _bot_config  # noqa: PLC0415

    lead_alerts_lock = _bot_config.lead_alerts_plan_error(
        str(tenant["id"]), context().settings.app_database_url)
    return render_template("tenant_studio.html", tenant=tenant, tab="studio", data=data, area=area,
                           lead_alerts_lock=lead_alerts_lock,
                           areas=AREAS, history=_playground_histories().get(str(tenant["id"]), []),
                           demo_time=datetime.now().astimezone().strftime("%H:%M"), **rules)


def _run(tenant_id: str, success: str, action, anchor: str = "quality"):
    try:
        action()
        flash(success, "ok")
    except ServiceError as error:
        flash(error.message, "error")
    return _back(tenant_id, anchor)


@admin_bp.get("/tenants/<tenant_id>/studio")
@admin_required
def tenant_studio(tenant_id):
    tenant = _tenant(tenant_id)
    return render_studio(tenant)


@admin_bp.get("/studio")
@admin_required
def studio_hub():
    """Bot Studio home: every business's assistant, with its latest evaluation (summary data only)."""
    settings = context().settings
    tenants = tenant_service.list_tenants(settings, g.admin_id)
    latest = {}
    try:
        board = leaderboard_service.leaderboard(settings, g.admin_id, leaderboard_service.filters_from({}))
        for group in (board or {}).get("groups") or []:
            for entry in group.get("entries") or []:
                latest[str(entry.get("tenant_id"))] = entry
    except ServiceError:
        board = None
    return render_template("studio_hub.html", tenants=tenants, latest=latest)


@admin_bp.post("/tenants/<tenant_id>/studio/critical-rules")
@admin_required
def studio_critical_rule(tenant_id):
    """Decision D: optional critical rules are changed by platform admins only (audited)."""
    tenant = _tenant(tenant_id)
    try:
        enabled = studio_service.set_critical_rule(context().settings, g.admin_id, tenant["id"], request.form)
        flash("Rule switched on: from the next evaluation, failing it is a critical failure." if enabled else
              "Rule switched off. Earlier evaluations keep the rules they were run with.", "ok")
    except ServiceError as error:
        flash(error.message, "error")
    return _back(tenant["id"], "critical-rules")


@admin_bp.post("/tenants/<tenant_id>/studio/knowledge")
@admin_required
def studio_knowledge_add(tenant_id):
    tenant = _tenant(tenant_id)
    return _run(tenant["id"], "Knowledge added. It reaches customers only after a new version is activated.",
                lambda: studio_service.add_knowledge(context().settings, g.admin_id, tenant["id"], request.form),
                "knowledge")


@admin_bp.post("/tenants/<tenant_id>/studio/knowledge/<item_id>/archive")
@admin_required
def studio_knowledge_archive(tenant_id, item_id):
    tenant = _tenant(tenant_id)
    return _run(tenant["id"], "Knowledge item archived.",
                lambda: studio_service.archive_knowledge(context().settings, g.admin_id, tenant["id"], _uuid(item_id)),
                "knowledge")


@admin_bp.post("/tenants/<tenant_id>/studio/draft")
@admin_required
def studio_draft(tenant_id):
    tenant = _tenant(tenant_id)
    holder = {}

    def act():
        holder["row"] = studio_service.create_draft(context().settings, g.admin_id, tenant["id"], request.form)

    response = _run(tenant["id"], "Draft saved. Nothing is live yet: evaluate it next.", act)
    if "row" in holder:
        flash(f"Draft v{holder['row']['version_no']} created.", "ok")
    return response


@admin_bp.post("/tenants/<tenant_id>/studio/versions/<version_id>/evaluate")
@admin_required
def studio_evaluate(tenant_id, version_id):
    tenant = _tenant(tenant_id)
    only = [k[:120] for k in request.form.getlist("only") if k][:100] or None
    try:
        evaluation_id = studio_service.request_evaluation(
            context().settings, g.admin_id, tenant["id"], _uuid(version_id), only=only)
    except ServiceError as error:
        flash(error.message, "error")
        return _back(tenant["id"])
    flash("Evaluation queued. It runs in the background and takes a few minutes: refresh this page "
          "to see the result.", "success")
    return redirect(url_for("admin.studio_evaluation", tenant_id=tenant["id"], evaluation_id=evaluation_id))


@admin_bp.post("/tenants/<tenant_id>/studio/versions/<version_id>/approve")
@admin_required
def studio_approve(tenant_id, version_id):
    tenant = _tenant(tenant_id)
    return _run(tenant["id"], "Version approved. It is not live until you activate it.",
                lambda: studio_service.approve(context().settings, g.admin_id, tenant["id"], _uuid(version_id),
                                               acknowledge=request.form.get("acknowledge") == "1"))


@admin_bp.post("/tenants/<tenant_id>/studio/versions/<version_id>/activate")
@admin_required
def studio_activate(tenant_id, version_id):
    tenant = _tenant(tenant_id)
    return _run(tenant["id"], "Version activated: customers now get this configuration.",
                lambda: studio_service.activate(
                    context().settings, g.admin_id, tenant["id"], _uuid(version_id),
                    confirm=request.form.get("confirm", ""),
                    acknowledge_catalogue=request.form.get("acknowledge_catalogue") == "1"))


@admin_bp.get("/tenants/<tenant_id>/studio/evaluations/<evaluation_id>")
@admin_required
def studio_evaluation(tenant_id, evaluation_id):
    tenant = _tenant(tenant_id)
    try:
        ev = studio_service.evaluation_detail(context().settings, tenant["id"], _uuid(evaluation_id))
    except ServiceError:
        abort(404)
    # T1056: the "worker is not running" line only when there is no sign of a worker (see worker_warning).
    try:
        heartbeat_fresh = health.worker_is_healthy()
    except Exception:  # noqa: BLE001 - unknown means no warning
        heartbeat_fresh = True
    warn = studio_service.worker_warning(context().settings, tenant["id"], ev, heartbeat_fresh=heartbeat_fresh)
    return render_template("studio_evaluation.html", tenant=tenant, tab="studio", ev=ev, worker_warning=warn)


@admin_bp.get("/tenants/<tenant_id>/studio/compare")
@admin_required
def studio_compare(tenant_id):
    tenant = _tenant(tenant_id)
    before, after = request.args.get("before"), request.args.get("after")
    if not before or not after:
        flash("Choose a 'before' and an 'after' evaluation to compare.", "error")
        return _back(tenant["id"])
    try:
        diff = studio_service.compare(context().settings, tenant["id"], _uuid(before), _uuid(after))
    except ServiceError:
        abort(404)
    return render_template("studio_compare.html", tenant=tenant, tab="studio", diff=diff)


@admin_bp.get("/bot-quality/leaderboard")
@admin_required
def bot_quality_leaderboard():
    """Decision E: cross-business ranking for platform administrators (summary data only)."""
    settings = context().settings
    try:
        filters = leaderboard_service.filters_from(request.args)
        data = leaderboard_service.leaderboard(settings, g.admin_id, filters)
    except ServiceError as error:
        flash(error.message, "error")
        filters, data = {"from": None, "to": None, "tenant": None}, None
    tenants = tenant_service.list_tenants(settings, g.admin_id)
    return render_template("bot_quality_leaderboard.html", data=data, filters=filters, tenants=tenants)


@admin_bp.post("/bot-quality/owner-cap")
@admin_required
def bot_quality_owner_cap():
    """Plan section 7: the tenant-owner daily evaluation limit (admins only, audited)."""
    try:
        previous, new = leaderboard_service.set_owner_cap(context().settings, g.admin_id, request.form)
        flash(f"Owner daily limit changed from {previous} to {new}; it applies from the next request."
              if previous != new else "The owner daily limit is unchanged.", "ok")
    except ServiceError as error:
        flash(error.message, "error")
    return redirect(url_for("admin.bot_quality_leaderboard") + "#owner-cap")
