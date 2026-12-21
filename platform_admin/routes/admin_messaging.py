"""Platform-admin equivalents of the pages hidden from business users (T1061).

Message templates, Automations and the Broadcasts builder used to exist only on the business
dashboard (``/t/<tenant>/...``). They are now admin-only (``business_scope``), so each one is
mirrored here under ``/tenants/<tenant>/msg/...`` and runs the SAME view code and services, with
the platform admin acting for the business (owner rights). Nothing is copied: the mirror is
generated from the business routes, so the two can never drift apart. Bot Studio already has its
admin home (``admin.tenant_studio``).

Every route is ``admin_required``; the tenant is looked up through the admin tenant service (the
same call as every other admin tenant page).
"""

from __future__ import annotations

from flask import Blueprint, Flask, Response, g, request, session, url_for

from .. import business_scope
from ..authz import admin_required
from ..services import tenants as tenant_service
from ..authz import context

_TENANT_PREFIX = "/t/<uuid:tenant_id>/"
_ADMIN_PREFIX = "/tenants/<uuid:tenant_id>/msg/"
_LOCATION_PREFIX = "/t/{tenant}/"
_ADMIN_LOCATION = "/tenants/{tenant}/msg/"


def _admin_view(underlying):
    @admin_required
    def view(**kwargs):
        tenant_id = str(kwargs["tenant_id"])
        tenant = tenant_service.get_tenant(context().settings, g.admin_id, tenant_id)
        g.tenant = tenant
        g.tenant_id = str(tenant["id"])
        g.tenant_role = "owner"                       # the admin acts for the business
        g.tenant_user_id = g.admin_id
        g.tenant_email = session.get("email", "")
        response = underlying(**kwargs)
        return _admin_redirect(response, tenant_id)

    return view


def _admin_redirect(response, tenant_id: str):
    """A redirect back to a mirrored business page stays inside the admin console."""
    if isinstance(response, Response) and 300 <= response.status_code < 400:
        location = response.headers.get("Location", "")
        marker = _LOCATION_PREFIX.format(tenant=tenant_id)
        if location.startswith(marker):
            response.headers["Location"] = _ADMIN_LOCATION.format(tenant=tenant_id) + location[len(marker):]
    return response


def mirror_hidden_pages(app: Flask) -> None:
    """Register ``admin_msg.<name>`` for every admin-only business page that has no admin home.
    (A fresh blueprint per app: ``create_app`` runs many times in tests.)"""
    admin_msg_bp = Blueprint("admin_msg", __name__)
    for rule in list(app.url_map.iter_rules()):
        endpoint = rule.endpoint
        if not business_scope.is_mirrored(endpoint):
            continue
        view = app.view_functions[endpoint]
        underlying = getattr(view, "__wrapped__", view)
        name = endpoint[len(business_scope.PREFIX):]
        path = rule.rule.replace(_TENANT_PREFIX, _ADMIN_PREFIX, 1)
        methods = sorted((rule.methods or set()) - {"HEAD", "OPTIONS"})
        admin_msg_bp.add_url_rule(path, endpoint=name, view_func=_admin_view(underlying), methods=methods)
    app.register_blueprint(admin_msg_bp)

    @app.context_processor
    def _admin_url_for():
        """Inside a mirrored page the business endpoints it links to resolve to the admin copy."""
        if request.blueprint != "admin_msg":
            return {}

        def admin_url_for(endpoint, **values):
            if business_scope.is_mirrored(endpoint):
                return url_for("admin_msg." + endpoint[len(business_scope.PREFIX):], **values)
            return url_for(endpoint, **values)

        return {"url_for": admin_url_for, "admin_view": True}
