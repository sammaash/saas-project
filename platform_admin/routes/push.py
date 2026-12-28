"""Phone push notifications (T1105): the member's own devices and choices, and the service worker's check.

Every route except ``push/notice`` (the device proves itself there) re-checks active membership of the
URL's tenant (``member_required``), every POST carries the
app-wide CSRF token (``X-CSRF-Token``, checked before the view runs), and a member can only see and change
their OWN device rows (every statement filters on the verified user id, on top of the tenant row level
security). The push endpoint and keys come from the browser: they are validated by ``web_push`` and are
never echoed back, logged or put in a page.

With migration 0078 absent or the keys missing these answer 503 with a plain sentence; no other page is
affected.
"""

from __future__ import annotations

import logging

from flask import Blueprint, g, jsonify, request, session

from ..authz import context, member_required, tenant_session_required
from ..services import web_push
from ..services.validation import ServiceError

push_bp = Blueprint("push", __name__)
logger = logging.getLogger("platform_admin.push")

MAX_BODY_BYTES = 4096


def card_context(tenant_id: str) -> dict:
    """What the Settings card template needs. Never raises: a failure reads as "not set up"."""
    try:
        state = web_push.page_state(context().settings, tenant_id)
    except Exception:  # noqa: BLE001
        state = {"ready": False, "reason": "tables", "public_key": ""}
    return {"state": state, "choices": web_push.CHOICES, "labels": web_push.CHOICE_LABELS,
            "help": web_push.CHOICE_HELP, "defaults": web_push.DEFAULT_CHOICES}


def _json_body() -> dict:
    if request.content_length is not None and request.content_length > MAX_BODY_BYTES:
        raise ServiceError("That request is too large.", 413)
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise ServiceError("That request could not be read.", 400)
    return body


def _answer(work):
    """Run ``work`` and answer JSON; a ServiceError becomes ``{"error": message}`` with its status.
    Responses are never cached and never carry the endpoint or keys."""
    try:
        data = work()
        response = jsonify(data)
    except ServiceError as error:
        response = jsonify({"error": error.message})
        response.status_code = error.status
    except Exception as error:  # noqa: BLE001 - class name only: the request holds sensitive values
        not_set_up = web_push.unavailable(error)   # migration 0078 absent (a stale page or worker)
        if not_set_up:
            response = jsonify({"error": not_set_up.message})
            response.status_code = not_set_up.status
        else:
            logger.warning("push: request failed error=%s", type(error).__name__)
            response = jsonify({"error": "Something went wrong. Please try again."})
            response.status_code = 500
    response.headers["Cache-Control"] = "no-store"
    return response


@push_bp.post("/t/<uuid:tenant_id>/push/status")
@member_required
def status(tenant_id):
    """Is this device on for me, and with which choices? (The browser sends its endpoint.)"""
    def work():
        body = _json_body()
        endpoint = web_push.endpoint_only(body)
        if not web_push.page_state(context().settings, g.tenant_id)["ready"]:
            return {"on": False, "ready": False, "choices": dict(web_push.DEFAULT_CHOICES)}
        found = web_push.status(context().settings, tenant_id=g.tenant_id, user_id=g.tenant_user_id,
                                endpoint=endpoint)
        return {"on": found["on"], "ready": True, "choices": found["choices"]}
    return _answer(work)


@push_bp.post("/t/<uuid:tenant_id>/push/subscribe")
@member_required
def subscribe(tenant_id):
    """Turn on for this device (called only after the member pressed "Turn on" and the browser
    permission was granted). Everything open now is marked as seen."""
    def work():
        body = _json_body()
        device = web_push.subscribe(context().settings, tenant_id=g.tenant_id, user_id=g.tenant_user_id,
                                    subscription=body.get("subscription"), replaces=body.get("replaces"))
        return {"on": True, "choices": device["choices"]}
    return _answer(work)


@push_bp.post("/t/<uuid:tenant_id>/push/release")
@member_required
def release(tenant_id):
    """The first page a different member opens on this browser: the earlier member's notices stop here,
    in every business. Nothing is turned on for the signed-in member."""
    def work():
        web_push.release_other_members(context().settings, tenant_id=g.tenant_id, user_id=g.tenant_user_id,
                                       subscription=_json_body().get("subscription"))
        return {"released": True}
    return _answer(work)


@push_bp.post("/t/<uuid:tenant_id>/push/choices")
@member_required
def choices(tenant_id):
    def work():
        body = _json_body()
        endpoint = web_push.endpoint_only(body)
        saved = web_push.set_choices(context().settings, tenant_id=g.tenant_id, user_id=g.tenant_user_id,
                                     endpoint=endpoint, choices=body.get("choices"))
        return {"on": True, "choices": saved}
    return _answer(work)


@push_bp.post("/t/<uuid:tenant_id>/push/off")
@member_required
def off(tenant_id):
    def work():
        endpoint = web_push.endpoint_only(_json_body())
        web_push.remove(context().settings, tenant_id=g.tenant_id, user_id=g.tenant_user_id,
                        endpoint=endpoint)
        return {"on": False}
    return _answer(work)


@push_bp.post("/t/<uuid:tenant_id>/push/test")
@member_required
def test(tenant_id):
    """"Send a test notification": the one send inside a page request."""
    def work():
        endpoint = web_push.endpoint_only(_json_body())
        web_push.send_test(context().settings, tenant_id=g.tenant_id, user_id=g.tenant_user_id,
                           endpoint=endpoint)
        return {"sent": True}
    return _answer(work)


@push_bp.post("/t/push/forget")
@tenant_session_required
def forget():
    """Sign-out on this device: remove my rows for this endpoint in every business I belong to. The
    sign-out itself never waits for or depends on this."""
    def work():
        endpoint = web_push.endpoint_only(_json_body())
        removed = web_push.forget_everywhere(context().settings, user_id=g.tenant_user_id,
                                             endpoint=endpoint)
        return {"removed": removed}
    return _answer(work)


@push_bp.get("/t/<uuid:tenant_id>/push/notice")
def notice(tenant_id):
    """Asked by the service worker when a push arrives: what should this device show? The push itself holds
    only opaque ids. The device proves itself with its subscription's ``auth`` secret in a header (never in
    the address), so this works after the hour-long sign-in ended; a browser whose session belongs to
    another member always gets 403. Read-only. Every refusal looks the same."""
    text = None
    try:
        text = web_push.notice(
            context().settings, tenant_id=str(tenant_id), device_id=request.args.get("d", ""),
            auth=request.headers.get("X-Push-Auth", "")[:128], ref=request.args.get("n", "")[:64],
            count=request.args.get("c", "0")[:4], session_user_id=session.get("t_user_id"))
    except Exception as error:  # noqa: BLE001 - class name only
        if not web_push.unavailable(error):
            logger.warning("push: notice failed error=%s", type(error).__name__)
            response = jsonify({"error": "Something went wrong."})
            response.status_code = 503                     # the worker tries again
            response.headers["Cache-Control"] = "no-store"
            return response
    response = jsonify(text or {})
    response.status_code = 200 if text else 403
    response.headers["Cache-Control"] = "no-store"
    return response


@push_bp.get("/t/<uuid:tenant_id>/notifications")
@member_required
def notifications(tenant_id):
    """The same card for every member (the Settings page itself is for owners)."""
    from flask import render_template  # noqa: PLC0415

    return render_template("tenant/notifications.html", push=card_context(g.tenant_id))
