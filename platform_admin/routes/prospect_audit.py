"""Prospect chat audit page (T1039, part 1): ``/prospect-audit``.

Platform administrators only (the same ``admin_required`` guard as ``/tenants``). The upload and
the sample buttons are CSRF-protected POSTs (the app-wide ``csrf.protect`` runs first); the
upload also needs the consent box. The analysis happens in memory and the report is rendered
straight back: nothing is saved, no database write, no external call.
"""

from __future__ import annotations

from flask import flash, redirect, render_template, request, url_for

from saas import chat_audit, chat_export

from ..authz import admin_required, context
from ..services import prospect_audit as audit_service
from ..services.validation import ServiceError
from . import admin_bp

MAX_FILE_READ = chat_export.MAX_UPLOAD_BYTES + 1


def _echo(form) -> dict:
    """The form as the admin left it (not validated), for redisplay after an error."""
    echo = audit_service.default_form()
    for key in ("timezone", "chats_per_month", "aov", "conversion", "business_name", "date_order"):
        if key in form:
            echo[key] = form.get(key, "")
    if "from_0" in form or "open_0" in form or "to_0" in form:
        echo["days"] = [{"index": d, "label": chat_audit.WEEKDAYS[d],
                         "open": form.get(f"open_{d}") == "1",
                         "from": form.get(f"from_{d}") or "08:00",
                         "to": form.get(f"to_{d}") or "18:00"} for d in range(7)]
    return echo


def _form_page(*, form: dict, error: str | None = None, skipped=(), warnings=(), status=200):
    return render_template("prospect_audit.html", form=form, error=error, skipped=list(skipped),
                           warnings=list(warnings), timezones=audit_service.TIMEZONES,
                           limits=chat_export), status


@admin_bp.post("/tenants/<tenant_id>/chat-audit")
@admin_required
def tenant_chat_audit(tenant_id):
    """Audit one tenant's stored messages (last 180 days, imported plus live). Platform admins only;
    the app-wide CSRF check runs before this. Stores nothing."""
    from . import _tenant  # noqa: PLC0415  (defined in this package's __init__)

    tenant = _tenant(tenant_id)
    try:
        result = audit_service.audit_tenant_history(context().settings, tenant["id"])
    except audit_service.NoChats:
        flash("This business has no messages in the last 180 days to audit.", "error")
        return redirect(url_for("admin.tenant_overview", tenant_id=tenant["id"]))
    return render_template("prospect_audit_report.html", dur=chat_audit.fmt_duration,
                           weekdays=chat_audit.WEEKDAYS, **result)


@admin_bp.get("/prospect-audit")
@admin_required
def prospect_audit():
    return _form_page(form=audit_service.default_form())


@admin_bp.post("/prospect-audit")
@admin_required
def prospect_audit_run():
    settings = context().settings
    form = request.form
    sample = form.get("sample")
    try:
        if sample:
            result = audit_service.audit_sample(settings, sample, form)
        else:
            files = [(f.filename or "", f.read(MAX_FILE_READ))
                     for f in request.files.getlist("chats")]
            result = audit_service.audit_upload(settings, form, files)
    except ServiceError as error:
        return _form_page(form=_echo(form), error=error.message, status=error.status)
    except audit_service.NoChats as error:
        return _form_page(form=_echo(form), error="None of the files could be read as a "
                          "WhatsApp chat export.", skipped=error.skipped,
                          warnings=error.warnings, status=400)
    return render_template("prospect_audit_report.html", dur=chat_audit.fmt_duration,
                           weekdays=chat_audit.WEEKDAYS, **result)
