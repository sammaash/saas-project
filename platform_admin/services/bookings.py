"""Validation and audit wrappers around ``saas.bookings`` (Phase 1; no route uses them yet).

The dashboard (Phase 2) calls these, never ``saas.bookings`` directly:

* form values are validated here (the core re-checks everything that matters);
* every typed ``saas.bookings.BookingError`` becomes a user-safe ``ServiceError``;
* each change runs inside ONE tenant transaction together with its ``audit_log`` row (inserted
  with the tenant's own ``app_backend`` role, ``actor_type = 'system'`` and the human attributed
  through ``actor_user_id``, as the other tenant-side services do), so a change and its audit
  event commit or roll back together. ``audit.record`` (platform function) is for platform
  administrators only and is not used here: a business owner is not a platform admin;
* the tenant id comes from the server (``g.tenant_id``), never from a form.

Everything is gated by ``configuration.bookings.enabled`` inside ``saas.bookings``; with the flag off
each call fails with a 409 before touching a booking table.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from saas import booking_reminders as reminder_core
from saas import booking_readiness as readiness
from saas import bookings as core
from saas import plans
from saas.tenant_admin import tenant_admin
from saas.tenant_context import tenant_transaction

from ..config import Settings
from .tenants import SERVICE_BUSINESS_TYPES
from . import audit, bot_config, customers as customers_service, validation as v
from .validation import ServiceError

#: Typed core error -> (HTTP status, safe message shown to the user).
_ERRORS: dict[type[core.BookingError], tuple[int, str]] = {
    core.BookingsDisabled: (409, "Bookings are not enabled for this business."),
    core.BookingNotFound: (404, "Not found."),
    core.NotAllowed: (403, "You are not allowed to do that."),
    core.ScheduleOverlap: (400, "Working hours overlap. Remove or change the overlapping times and "
                                "save again."),
    core.ScheduleConflict: (400, "A schedule already starts on or after that date. Choose a later "
                                 "start date."),
    core.DuplicateName: (409, "A service with that name already exists."),
    core.DuplicateLink: (409, "That login is already linked to another specialist."),
    core.InvalidInput: (400, "Some of the details are not valid."),
    core.SlotUnavailable: (409, "That time is no longer available. Please choose another time."),
    core.OutsideBookingWindow: (409, "That time is outside the allowed booking window."),
    core.ServiceInactive: (409, "That service is not available."),
    core.StaffUnavailable: (409, "No staff member is available for that service."),
    core.InvalidTransition: (409, "That change is not allowed for this booking."),
    core.StaleVersion: (409, "This booking was changed by someone else. Reload and try again."),
    core.Busy: (503, "The schedule is busy. Please try again."),
    core.CancellationCutoff: (409, "It is too close to the start time for staff to change this booking. Ask an owner to do it."),
    core.IdempotencyConflict: (409, "This request was already used for a different booking."),
    core.InvalidSlotToken: (409, "That slot offer expired. Please choose a time again."),
}


def _service_error(error: core.BookingError) -> ServiceError:
    if isinstance(error, core.PlanLimitReached):
        return ServiceError(str(error), 409)   # "Your Starter plan includes 3 booking specialists ..."
    for kind, (status, message) in _ERRORS.items():
        if isinstance(error, kind):
            return ServiceError(message, status)
    return ServiceError("The booking could not be saved.", 400)  # pragma: no cover


def _audit(cursor: Any, actor_user_id: str, tenant_id: str, action: str, entity_type: str,
           entity_id: str | None, detail: dict[str, Any]) -> None:
    """Append an audit row inside the caller's tenant transaction (ids and field names only)."""
    cursor.execute(
        "insert into public.audit_log (tenant_id, actor_user_id, actor_type, action, entity_type, "
        "entity_id, metadata) values (app.current_tenant_id(), %s, 'system', %s, %s, %s, %s::jsonb)",
        (actor_user_id, action, entity_type, entity_id,
         json.dumps(audit.redact(detail), default=str)))


def _run(settings: Settings, tenant_id: str, work: Any) -> Any:
    """Run ``work(cursor)`` in one tenant transaction, translating errors."""
    tenant_id = v.uuid_value(tenant_id, "Tenant")
    try:
        with v.translated(), tenant_transaction(tenant_id, settings.app_database_url) as cursor:
            return work(cursor)
    except core.BookingError as error:
        raise _service_error(error) from None


def _actor(admin_id: str, role: str) -> core.Actor:
    return core.Actor("owner" if role == "owner" else "staff", v.uuid_value(admin_id, "User"))


def _time(value: Any, field: str) -> time:
    try:
        return time.fromisoformat(str(value).strip())
    except ValueError:
        raise ServiceError(f"{field} must be a time such as 09:00.") from None


def _date(value: Any, field: str) -> date:
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError:
        raise ServiceError(f"{field} must be a date such as 2027-03-01.") from None


def _datetime(value: Any, field: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value).strip())
    except ValueError:
        raise ServiceError(f"{field} must be a date and time.") from None
    if parsed.tzinfo is None:
        raise ServiceError(f"{field} must include a timezone offset.")
    return parsed


# -- services and staff ----------------------------------------------------------------------
def _opt_int(form: Any, key: str, label: str, low: int, high: int) -> int | None:
    raw = str(form.get(key) or "").strip()
    if not raw:
        return None
    number = v.integer(raw, label, minimum=low)
    if not low <= number <= high:
        raise ServiceError(f"{label} must be between {low} and {high}.")
    return number


def _service_values(form: Any) -> dict[str, Any]:
    values = {
        "name": v.text(form.get("name"), "Service name", max_length=120),
        "duration_minutes": v.integer(form.get("duration_minutes"), "Duration", minimum=5, default=0),
        "buffer_after_minutes": v.integer(form.get("buffer_after_minutes"), "Buffer", minimum=0),
        "description": v.text(form.get("description"), "Description", max_length=1000, required=False),
        "category": v.text(form.get("category"), "Category", max_length=80, required=False),
        "price": v.price(form["price"]) if str(form.get("price") or "").strip() else None,
        "sort_order": v.integer(form.get("sort_order"), "Sort order"),
        "min_notice_minutes": _opt_int(form, "min_notice_minutes", "Minimum notice (minutes)",
                                       0, 43200),
        "max_advance_days": _opt_int(form, "max_advance_days", "Maximum days ahead", 1, 730),
        "product_id": v.optional_uuid(form.get("product_id"), "Linked product"),
    }
    if "rebook_after_days" in form:
        # Phase 5b: optional (blank = no rebook reminder); a form without the field leaves it as is.
        values["rebook_after_days"] = _opt_int(form, "rebook_after_days", "Rebook reminder (days)",
                                               *reminder_core.REBOOK_DAYS_BOUNDS)
    if not 5 <= values["duration_minutes"] <= 720:
        raise ServiceError("Duration must be between 5 and 720 minutes.")
    if values["buffer_after_minutes"] > 240:
        raise ServiceError("Buffer must be between 0 and 240 minutes.")
    return values


def _hybrid_only(cursor: Any, values: dict[str, Any]) -> None:
    """A linked product is a hybrid-model option: refuse it server-side for any other model."""
    if values.get("product_id") is None:
        return
    cursor.execute("select configuration from public.tenant_settings "
                   "where tenant_id = app.current_tenant_id()")
    row = cursor.fetchone()
    if core.business_model(row[0] if row else None) != "hybrid":
        raise ServiceError("A product can only be linked when the business model is hybrid.")


def create_service(settings: Settings, admin_id: str, tenant_id: str, form: dict[str, Any]) -> str:
    values = _service_values(form)

    def work(cursor: Any) -> str:
        _hybrid_only(cursor, values)
        service_id = str(core.create_service(tenant_id, cursor=cursor, **values)["id"])
        _audit(cursor, admin_id, tenant_id, "bookings.service_created", "booking_service",
               service_id, {"name": values["name"]})
        return service_id

    return _run(settings, tenant_id, work)


def update_service(settings: Settings, admin_id: str, tenant_id: str, service_id: str,
                   form: dict[str, Any]) -> None:
    service_id = v.uuid_value(service_id, "Service")
    values = _service_values(form)

    def work(cursor: Any) -> None:
        before = core.get_service(tenant_id, service_id, cursor=cursor, setup=True)
        if values.get("product_id") != (str(before["product_id"]) if before.get("product_id") else None):
            _hybrid_only(cursor, values)
        core.update_service(tenant_id, service_id, cursor=cursor, **values)
        def was(key: str) -> Any:
            if key == "product_id":
                return str(before["product_id"]) if before.get("product_id") else None
            if key == "rebook_after_days":
                return reminder_core.rebook_after_days(before.get("attributes"))
            return before.get(key)

        changed = sorted(k for k, new in values.items() if was(k) != new)
        _audit(cursor, admin_id, tenant_id, "bookings.service_updated", "booking_service",
               service_id, {"fields": changed})

    _run(settings, tenant_id, work)


def set_service_active(settings: Settings, admin_id: str, tenant_id: str, service_id: str,
                       active: bool) -> None:
    service_id = v.uuid_value(service_id, "Service")

    def work(cursor: Any) -> None:
        core.set_service_active(tenant_id, service_id, active, cursor=cursor)
        _audit(cursor, admin_id, tenant_id,
                     "bookings.service_activated" if active else "bookings.service_archived",
                     "booking_service", service_id, {})

    _run(settings, tenant_id, work)


_E164 = re.compile(r"^\+[1-9][0-9]{6,14}$")


def _wa_number(value: Any) -> str | None:
    """E.164 (``+`` and 7-15 digits); spaces, dashes and brackets typed by a person are removed."""
    raw = str(value or "").strip()
    if not raw:
        return None
    cleaned = re.sub(r"[\s\-().]", "", raw)
    if not _E164.match(cleaned):
        raise ServiceError("WhatsApp number must be in international format, for example "
                           "+254700000001.")
    return cleaned


def _staff_values(form: Any) -> dict[str, Any]:
    return {
        "display_name": v.text(form.get("display_name"), "Name", max_length=120),
        "sort_order": v.integer(form.get("sort_order"), "Sort order"),
        "user_id": v.optional_uuid(form.get("user_id"), "Login"),
        "wa_number": _wa_number(form.get("wa_number")),
    }


def create_staff(settings: Settings, admin_id: str, tenant_id: str, form: dict[str, Any]) -> str:
    values = _staff_values(form)

    def work(cursor: Any) -> str:
        staff_id = str(core.create_staff(tenant_id, cursor=cursor, **values)["id"])
        _audit(cursor, admin_id, tenant_id, "bookings.staff_created", "booking_staff", staff_id,
               {"display_name": values["display_name"], "has_number": bool(values["wa_number"])})
        return staff_id

    return _run(settings, tenant_id, work)


def update_staff(settings: Settings, admin_id: str, tenant_id: str, staff_id: str,
                 form: dict[str, Any]) -> None:
    staff_id = v.uuid_value(staff_id, "Staff")
    values = _staff_values(form)

    def work(cursor: Any) -> None:
        before = core.get_staff(tenant_id, staff_id, cursor=cursor, setup=True)
        core.update_staff(tenant_id, staff_id, cursor=cursor, **values)
        # The number itself is personal data: the audit records only that it changed. The database
        # trigger (not this code) clears verification when it does.
        _audit(cursor, admin_id, tenant_id, "bookings.staff_updated", "booking_staff", staff_id,
               {"number_changed": before["wa_number"] != values["wa_number"],
                "login_changed": (str(before["user_id"]) if before["user_id"] else None)
                != values["user_id"]})

    _run(settings, tenant_id, work)


def set_staff_active(settings: Settings, admin_id: str, tenant_id: str, staff_id: str,
                     active: bool) -> None:
    staff_id = v.uuid_value(staff_id, "Staff")

    def work(cursor: Any) -> None:
        core.set_staff_active(tenant_id, staff_id, active, cursor=cursor)
        _audit(cursor, admin_id, tenant_id,
               "bookings.staff_activated" if active else "bookings.staff_deactivated",
               "booking_staff", staff_id, {})

    _run(settings, tenant_id, work)


def assign_staff(settings: Settings, admin_id: str, tenant_id: str, service_id: str,
                 staff_id: str, form: dict[str, Any]) -> None:
    service_id, staff_id = v.uuid_value(service_id, "Service"), v.uuid_value(staff_id, "Staff")
    minutes = (v.integer(form.get("duration_minutes"), "Duration", minimum=5)
               if str(form.get("duration_minutes") or "").strip() else None)
    price = v.price(form["price"]) if str(form.get("price") or "").strip() else None
    if minutes is not None and minutes > 720:
        raise ServiceError("Duration must be between 5 and 720 minutes.")

    def work(cursor: Any) -> None:
        core.assign_staff_to_service(tenant_id, service_id, staff_id, duration_minutes=minutes,
                                     price=price, cursor=cursor)
        _audit(cursor, admin_id, tenant_id, "bookings.staff_assigned", "booking_service",
                     service_id, {"staff_id": staff_id})

    _run(settings, tenant_id, work)


def save_schedule(settings: Settings, admin_id: str, tenant_id: str, staff_id: str,
                  effective_from: Any, rows: list[dict[str, Any]]) -> None:
    staff_id = v.uuid_value(staff_id, "Staff")
    start = _date(effective_from, "Start date") if str(effective_from or "").strip() else None
    cleaned = []
    for row in rows:
        weekday = v.integer(row.get("weekday"), "Weekday", minimum=1)
        opens, closes = _time(row.get("start_time"), "Start time"), _time(row.get("end_time"), "End time")
        if not 1 <= weekday <= 7:
            raise ServiceError("Weekday must be 1 (Monday) to 7 (Sunday).")
        if closes <= opens:
            raise ServiceError("End time must be after start time.")
        cleaned.append({"weekday": weekday, "start_time": opens, "end_time": closes})

    def work(cursor: Any) -> None:
        core.replace_schedule(tenant_id, staff_id, start, cleaned, cursor=cursor)
        _audit(cursor, admin_id, tenant_id, "bookings.schedule_saved", "booking_staff",
                     staff_id, {"rows": len(cleaned), "effective_from": str(start) if start else None})

    _run(settings, tenant_id, work)


def add_time_off(settings: Settings, admin_id: str, tenant_id: str, form: dict[str, Any]) -> str:
    staff_id = v.optional_uuid(form.get("staff_id"), "Staff")
    start, end = _datetime(form.get("start_at"), "Start"), _datetime(form.get("end_at"), "End")
    kind = str(form.get("kind") or "unavailable").strip()
    if kind not in ("leave", "break", "closure", "unavailable", "other"):
        raise ServiceError("Unknown time-off type.")
    reason = v.text(form.get("reason"), "Reason", max_length=300, required=False)
    if end <= start:
        raise ServiceError("End must be after start.")

    def work(cursor: Any) -> str:
        row = core.add_time_off(tenant_id, staff_id=staff_id, start_at=start, end_at=end, kind=kind,
                                reason=reason, created_by=admin_id, cursor=cursor)
        _audit(cursor, admin_id, tenant_id, "bookings.time_off_added", "booking_time_off",
                     str(row["id"]), {"staff_id": staff_id, "kind": kind})
        return str(row["id"])

    return _run(settings, tenant_id, work)


# -- platform administrator: the enable switch -------------------------------------------------
#: The rules the owner edits on the tenant dashboard (Bookings > Settings), with the default each
#: one falls back to. Shown read-only in Studio: Studio holds behaviour, not operational data.
def _rules_summary(configuration: Any, timezone_name: Any, reminders_on: bool) -> list[dict[str, Any]]:
    parsed = core.parse_settings(configuration, timezone_name)
    default_window = reminder_core.DEFAULT_WINDOW
    rows = [
        ("Cancellation cut-off", f"{parsed.cancellation_cutoff_hours} hours before start",
         f"{core.DEFAULT_CANCELLATION_CUTOFF_HOURS} hours",
         parsed.cancellation_cutoff_hours == core.DEFAULT_CANCELLATION_CUTOFF_HOURS),
        ("Minimum notice", f"{parsed.min_notice_minutes} minutes",
         f"{core.DEFAULT_MIN_NOTICE_MINUTES} minutes",
         parsed.min_notice_minutes == core.DEFAULT_MIN_NOTICE_MINUTES),
        ("Maximum advance booking", f"{parsed.max_advance_days} days",
         f"{core.DEFAULT_MAX_ADVANCE_DAYS} days",
         parsed.max_advance_days == core.DEFAULT_MAX_ADVANCE_DAYS),
        ("Slot length", f"{parsed.slot_granularity_minutes} minutes",
         f"{core.DEFAULT_GRANULARITY_MINUTES} minutes",
         parsed.slot_granularity_minutes == core.DEFAULT_GRANULARITY_MINUTES),
        ("Auto-confirm new bookings", "On" if parsed.auto_confirm else "Off (owner approves each)",
         "On", parsed.auto_confirm is True),
        ("Reminders", "On" if reminders_on else "Off", "Off", not reminders_on),
        ("Reminder sending window",
         f"{reminder_core.format_minutes(parsed.send_window[0])} to "
         f"{reminder_core.format_minutes(parsed.send_window[1])}",
         f"{reminder_core.format_minutes(default_window[0])} to "
         f"{reminder_core.format_minutes(default_window[1])}",
         parsed.send_window == default_window),
        ("Staff alerts", "On" if parsed.staff_alerts else "Off", "Off", not parsed.staff_alerts),
    ]
    return [{"label": a, "value": b, "default": c, "is_default": d} for a, b, c, d in rows]


def _reminders_on(cursor: Any) -> bool:
    cursor.execute("select count(*) from public.messaging_automations "
                   "where tenant_id = app.current_tenant_id() and enabled and kind = any(%s)",
                   (["booking_reminder_24h", "booking_reminder_2h"],))
    return int(cursor.fetchone()[0]) > 0


def get_switch(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """The switch as the configuration editor shows it (a Bot Studio tenant's working copy), with
    the read-only readiness panel and rules summary (Phase 4b-3). Reads only this tenant's rows."""
    from saas.quality import store as quality_store  # noqa: PLC0415

    from . import booking_flow, studio_drafts  # noqa: PLC0415 - avoid import cycles

    tenant_id = v.uuid_value(tenant_id, "Tenant")
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        stored = studio_drafts.working(ta)
        cursor = ta._cursor
        configuration = stored.get("configuration") or {}
        lines = readiness.tenant_lines(cursor, configuration=configuration,
                                       timezone_name=stored.get("timezone"),
                                       business_rules=stored.get("business_rules"))
        studio = stored.get("studio")
        draft = quality_store.working_copy(cursor) if studio is not None else None
        lines.append(readiness.evaluation_line(
            cursor, str(draft["id"]) if draft else None, studio=studio is not None))
        reminders = _reminders_on(cursor)
    identity = configuration.get("identity") if isinstance(configuration.get("identity"), dict) else {}
    business_type = identity.get("business_type")
    # A service business type only *suggests* the services model while none was ever chosen; it never
    # changes what is saved and never touches bookings.enabled.
    suggested = ("services" if business_type in SERVICE_BUSINESS_TYPES
                 and "business_model" not in configuration else None)
    return {"model": core.business_model(configuration),
            "enabled": core.bookings_enabled(configuration),
            "studio": studio is not None,
            "version": bot_config.version_of(stored),
            "suggested_model": suggested,
            "business_type": business_type,
            "readiness": [{"key": x.key, "label": x.label, "ok": x.ok, "message": x.message}
                          for x in lines],
            "ready_to_save": all(x.ok for x in lines if x.key in readiness.TENANT_KEYS),
            "rules": _rules_summary(configuration, stored.get("timezone"), reminders),
            "escalation_topics": list(booking_flow.escalate_topics_from(stored.get("bot_persona")))}


def save_switch(settings: Settings, admin_id: str, tenant_id: str, form: Any) -> bool:
    """Platform admin: set ``business_model`` and ``bookings.enabled`` (merged, audited).

    Switching never deletes anything: no booking, service or staff row is touched. For a tenant
    that uses Bot Studio versions the change becomes a draft (D-05) like every configuration edit;
    returns True when it was applied live, False when it was saved as a draft.
    """
    admin_id, tenant_id = v.uuid_value(admin_id, "Admin"), v.uuid_value(tenant_id, "Tenant")
    submitted = {"business_model": form.get("business_model"),
                 "bookings_enabled": "1" if str(form.get("bookings_enabled") or "") == "1" else "0"}
    before = get_switch(settings, tenant_id)
    result = bot_config.apply_section(settings, admin_id, tenant_id, "bookings", submitted,
                                      expected_version=str(form.get("version") or "") or None)
    live = (result or {}).get("studio") is None
    audit.record(settings, admin_id, tenant_id,
                 "bookings.switch_changed" if live else "bookings.switch_drafted",
                 "tenant_settings", tenant_id,
                 {"business_model": submitted["business_model"],
                  "enabled": submitted["bookings_enabled"] == "1",
                  "previous_model": before["model"], "previous_enabled": before["enabled"]})
    return live


# -- dashboard (Phase 2a): permissions, readers, forms --------------------------------------
def _getlist(form: Any, key: str) -> list[str]:
    if hasattr(form, "getlist"):
        return [str(x) for x in form.getlist(key)]
    value = form.get(key)
    if value is None:
        return []
    return [str(x) for x in value] if isinstance(value, (list, tuple)) else [str(value)]


def module_state(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """What the dashboard may show: ``visible`` = flag on AND business model is not ``products``.

    Never raises for a disabled tenant (the routes turn ``visible = False`` into a 404).
    """
    tenant_id = v.uuid_value(tenant_id, "Tenant")
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        stored = ta.get_settings() or {}
    configuration = stored.get("configuration")
    return {"visible": core.bookings_visible(configuration),
            "setup": core.business_model(configuration) != "products",
            "enabled": core.bookings_enabled(configuration),
            "model": core.business_model(configuration),
            "timezone": stored.get("timezone") or "Africa/Nairobi"}


def setup_checklist(settings: Settings, tenant_id: str) -> list[dict[str, Any]]:
    """The tenant readiness lines (model, services, specialists, timezone, handover route) for the
    "Bookings are off" banner. Read-only; the Bot Studio evaluation line is not part of it."""
    def work(cursor: Any) -> list[dict[str, Any]]:
        cursor.execute("select timezone, configuration from public.tenant_settings "
                       "where tenant_id = app.current_tenant_id()")
        row = cursor.fetchone()
        lines = readiness.tenant_lines(cursor, configuration=row[1] if row else {},
                                       timezone_name=row[0] if row else None)
        return [{"key": x.key, "label": x.label, "ok": x.ok, "message": x.message} for x in lines]
    return _run(settings, tenant_id, work)


def number_status(staff: dict[str, Any]) -> str:
    """"Verified" only when the verified number equals the current one (D-12); Phase 3 sets it."""
    if not staff.get("wa_number"):
        return "No number"
    if staff.get("wa_verified_number") and staff["wa_verified_number"] == staff["wa_number"]:
        return "Verified"
    return "Not verified"


def request_verification(settings: Settings, admin_id: str, tenant_id: str,
                         staff_id: str) -> str:
    """A new code for the specialist's number; shown once to the owner (only its hash is kept)."""
    staff_id = v.uuid_value(staff_id, "Staff")

    def work(cursor: Any) -> str:
        code = core.start_verification(tenant_id, staff_id, cursor=cursor)
        _audit(cursor, admin_id, tenant_id, "bookings.staff_verify_requested", "booking_staff",
               staff_id, {"expires_minutes": core.VERIFY_MINUTES})
        return code

    return _run(settings, tenant_id, work)


def save_staff_alerts(settings: Settings, admin_id: str, tenant_id: str, staff_id: str,
                      form: Any) -> None:
    staff_id = v.uuid_value(staff_id, "Staff")
    receives = form.get("receives_alerts") in ("1", "on", "true")
    scope = str(form.get("alert_scope") or "assigned_only")
    if scope not in core.ALERT_SCOPES:
        raise ServiceError("Choose which bookings this specialist hears about.")

    def work(cursor: Any) -> None:
        core.set_staff_alerts(tenant_id, staff_id, receives_alerts=receives, alert_scope=scope,
                              cursor=cursor)
        _audit(cursor, admin_id, tenant_id, "bookings.staff_alerts_saved", "booking_staff",
               staff_id, {"receives_alerts": receives, "alert_scope": scope})

    _run(settings, tenant_id, work)


def handle_verify_message(settings: Settings, tenant_id: str, number: str,
                          code: str) -> tuple[str, dict[str, Any] | None]:
    """A ``VERIFY <code>`` WhatsApp message from ``number`` (+E.164); see ``core.verify_number``.
    Audited (outcome only: never the number or the code)."""
    def work(cursor: Any) -> tuple[str, dict[str, Any] | None]:
        outcome, staff = core.verify_number(tenant_id, number, code, cursor=cursor)
        if staff is not None:
            cursor.execute(
                "insert into public.audit_log (tenant_id, actor_user_id, actor_type, action, "
                "entity_type, entity_id, metadata) values (app.current_tenant_id(), null, "
                "'system', %s, 'booking_staff', %s, %s::jsonb)",
                (f"bookings.staff_verify_{outcome}", staff["id"],
                 json.dumps({"outcome": outcome})))
        return outcome, staff

    return _run(settings, tenant_id, work)


#: The webhook's only door to the verification parser (it never imports ``saas.bookings``).
parse_verify = core.parse_verify

VERIFY_REPLIES = {
    "verified": "Thank you, {name}. This number is now verified for booking alerts from "
                "{business}. The owner can switch your alerts on.",
    "wrong_code": "That code is not right. Please check it and send VERIFY followed by the "
                  "6-digit code again.",
    "locked": "That code has been tried too many times. Ask for a new code in the dashboard.",
    "expired": "That code has expired. Ask for a new code in the dashboard.",
}


def own_staff(settings: Settings, tenant_id: str, user_id: str) -> dict[str, Any] | None:
    return _run(settings, tenant_id, lambda cur: core.staff_for_user(tenant_id, user_id, cursor=cur, setup=True))


def services_overview(settings: Settings, tenant_id: str) -> list[dict[str, Any]]:
    """Active services first, then archived; each with its assigned specialists' names."""
    def work(cursor: Any) -> list[dict[str, Any]]:
        services = core.list_services(tenant_id, only_active=False, cursor=cursor, setup=True)
        cursor.execute(
            "select ss.service_id, st.display_name, st.is_active from public.booking_service_staff ss "
            "join public.booking_staff st on st.id = ss.staff_id and st.tenant_id = ss.tenant_id "
            "where ss.tenant_id = app.current_tenant_id() order by st.sort_order, st.display_name")
        names: dict[str, list[str]] = {}
        for service_id, name, active in cursor.fetchall():
            names.setdefault(str(service_id), []).append(name if active else f"{name} (inactive)")
        for row in services:
            row["staff_names"] = names.get(str(row["id"]), [])
        return sorted(services, key=lambda r: (not r["is_active"], r["sort_order"],
                                               r["name_normalized"]))
    return _run(settings, tenant_id, work)


def service_detail(settings: Settings, tenant_id: str, service_id: str) -> dict[str, Any]:
    service_id = v.uuid_value(service_id, "Service")

    def work(cursor: Any) -> dict[str, Any]:
        service = core.get_service(tenant_id, service_id, cursor=cursor, setup=True)
        return {"service": service,
                "staff": core.list_service_staff(tenant_id, service_id, cursor=cursor, setup=True),
                "products": _products(cursor)}
    return _run(settings, tenant_id, work)


def _products(cursor: Any) -> list[dict[str, Any]]:
    cursor.execute("select id, name, is_active from public.products "
                   "where tenant_id = app.current_tenant_id() order by is_active desc, name limit 500")
    return [{"id": str(r[0]), "name": r[1], "is_active": r[2]} for r in cursor.fetchall()]


def product_choices(settings: Settings, tenant_id: str) -> list[dict[str, Any]]:
    return _run(settings, tenant_id, _products)


def unassign_staff(settings: Settings, admin_id: str, tenant_id: str, role: str, service_id: str,
                   staff_id: str) -> None:
    """Remove one specialist from a service (owner only, audited in the same transaction)."""
    service_id, staff_id = v.uuid_value(service_id, "Service"), v.uuid_value(staff_id, "Staff")
    actor = _actor(admin_id, role)

    def work(cursor: Any) -> None:
        core.unassign_staff_from_service(tenant_id, service_id, staff_id, actor, cursor=cursor)
        _audit(cursor, admin_id, tenant_id, "bookings.staff_unassigned", "booking_service",
               service_id, {"staff_id": staff_id})

    _run(settings, tenant_id, work)


def save_service_staff(settings: Settings, admin_id: str, tenant_id: str, service_id: str,
                       form: Any, role: str = "owner") -> int:
    """Save the specialists of a service: checkbox ``assign`` (checked = assigned) and the
    per-specialist duration / price overrides.

    A specialist who is assigned, listed on the form (hidden field ``listed``) and no longer
    checked is removed from the service; existing bookings are unaffected. A form without any
    ``listed`` field never removes anything. Overrides of the specialists who stay are kept. An id
    that is not one of this tenant's specialists is refused with a 404, never ignored.
    Returns the number of assignments written (added or changed).
    """
    service_id = v.uuid_value(service_id, "Service")
    wanted = {v.uuid_value(x, "Staff") for x in _getlist(form, "assign")}
    listed = {v.uuid_value(x, "Staff") for x in _getlist(form, "listed")}
    actor = _actor(admin_id, role)

    def work(cursor: Any) -> int:
        rows = core.list_service_staff(tenant_id, service_id, cursor=cursor, setup=True)
        known = {str(r["id"]) for r in rows}
        if (wanted | listed) - known:
            raise ServiceError("Not found.", 404)
        written, removed = [], []
        for row in rows:
            staff_id = str(row["id"])
            if row["assigned"] and staff_id in listed and staff_id not in wanted:
                core.unassign_staff_from_service(tenant_id, service_id, staff_id, actor,
                                                 cursor=cursor)
                removed.append(staff_id)
                continue
            if not (row["assigned"] or staff_id in wanted):
                continue
            minutes_raw = str(form.get(f"duration_{staff_id}") or "").strip()
            price_raw = str(form.get(f"price_{staff_id}") or "").strip()
            minutes = v.integer(minutes_raw, "Duration", minimum=5) if minutes_raw else None
            if minutes is not None and minutes > 720:
                raise ServiceError("Duration must be between 5 and 720 minutes.")
            price = v.price(price_raw) if price_raw else None
            if row["assigned"] and f"duration_{staff_id}" not in form and f"price_{staff_id}" not in form:
                continue     # the form did not carry this row: leave it as it is
            core.assign_staff_to_service(tenant_id, service_id, staff_id, duration_minutes=minutes,
                                         price=price, cursor=cursor)
            written.append(staff_id)
        if written or not removed:
            _audit(cursor, admin_id, tenant_id, "bookings.staff_assigned", "booking_service",
                   service_id, {"staff_ids": written})
        if removed:
            _audit(cursor, admin_id, tenant_id, "bookings.staff_unassigned", "booking_service",
                   service_id, {"staff_ids": removed})
        return len(written)

    return _run(settings, tenant_id, work)


def team_overview(settings: Settings, tenant_id: str, now: datetime) -> dict[str, Any]:
    def work(cursor: Any) -> dict[str, Any]:
        staff = core.list_staff(tenant_id, cursor=cursor, setup=True)
        for row in staff:
            row["number_status"] = number_status(row)
        return {"staff": staff,
                "closures": core.list_time_off(tenant_id, tenant_wide=True, from_at=now,
                                               cursor=cursor, setup=True),
                "tz": core.load_settings(cursor).tzinfo}
    return _run(settings, tenant_id, work)


def member_choices(settings: Settings, tenant_id: str, current_user_id: str) -> list[dict[str, Any]]:
    """Active members a specialist can be linked to (no emails are stored on this side)."""
    tenant_id = v.uuid_value(tenant_id, "Tenant")
    with v.translated(), tenant_admin(tenant_id, settings.app_database_url) as ta:
        members = ta.list_members()
    out = []
    for m in members:
        if m.get("status") != "active":
            continue
        uid = str(m["user_id"])
        label = (f"You ({m['role']})" if uid == str(current_user_id)
                 else f"{str(m['role']).capitalize()} login {uid[:8]}")
        out.append({"user_id": uid, "label": label})
    return out


def staff_detail(settings: Settings, tenant_id: str, staff_id: str, today: date,
                 now: datetime) -> dict[str, Any]:
    staff_id = v.uuid_value(staff_id, "Staff")

    def work(cursor: Any) -> dict[str, Any]:
        from . import booking_staff_alerts  # noqa: PLC0415 - avoid an import cycle

        staff = core.get_staff(tenant_id, staff_id, cursor=cursor, setup=True)
        staff["number_status"] = number_status(staff)
        staff["messages"] = booking_staff_alerts.for_staff(cursor, staff_id)
        schedule = core.list_schedule(tenant_id, staff_id, today, cursor=cursor, setup=True)
        current = [r for r in schedule
                   if (r["effective_from"] is None or r["effective_from"] <= today)]
        upcoming = [r for r in schedule if r["effective_from"] and r["effective_from"] > today]
        return {"staff": staff, "current": current, "upcoming": upcoming,
                "time_off": core.list_time_off(tenant_id, staff_id=staff_id, from_at=now,
                                               cursor=cursor, setup=True),
                "tz": core.load_settings(cursor).tzinfo}
    return _run(settings, tenant_id, work)


def schedule_rows_from_form(form: Any) -> list[dict[str, Any]]:
    """``start_<weekday>`` / ``end_<weekday>`` lists (1 = Monday ... 7); blank pairs are ignored."""
    rows = []
    for weekday in range(1, 8):
        starts, ends = _getlist(form, f"start_{weekday}"), _getlist(form, f"end_{weekday}")
        for start, end in zip(starts, ends):
            start, end = start.strip(), end.strip()
            if not start and not end:
                continue
            if not start or not end:
                raise ServiceError("Enter both a start and an end time for each interval.")
            rows.append({"weekday": weekday, "start_time": start, "end_time": end})
    return rows


def save_weekly_hours(settings: Settings, admin_id: str, tenant_id: str, staff_id: str,
                      form: Any) -> None:
    """The weekly hours editor: validates the rows and replaces the schedule in one transaction.
    The database's overlap refusal comes back as a ServiceError (a form error), never a 500."""
    save_schedule(settings, admin_id, tenant_id, staff_id, form.get("effective_from"),
                  schedule_rows_from_form(form))


def time_off_fields(entry: dict[str, Any] | None, tz: ZoneInfo) -> dict[str, Any]:
    """An entry as the form shows it, in the tenant timezone (all-day = local midnight to midnight)."""
    if not entry:
        return {"start_date": "", "end_date": "", "all_day": False, "start_time": "09:00",
                "end_time": "17:00", "kind": "leave", "reason": ""}
    start, end = entry["start_at"].astimezone(tz), entry["end_at"].astimezone(tz)
    all_day = start.time() == time(0) and end.time() == time(0)
    last = end - timedelta(days=1) if all_day else end
    return {"start_date": start.date().isoformat(), "end_date": last.date().isoformat(),
            "all_day": all_day, "start_time": start.strftime("%H:%M"),
            "end_time": end.strftime("%H:%M"), "kind": entry["kind"], "reason": entry["reason"] or ""}


def _time_off_range(form: Any, tz: ZoneInfo) -> tuple[datetime, datetime]:
    first = _date(form.get("start_date"), "Start date")
    last = _date(form.get("end_date") or form.get("start_date"), "End date")
    if last < first:
        raise ServiceError("The end date must not be before the start date.")
    if str(form.get("all_day") or "") == "1":
        begin, finish = datetime.combine(first, time(0)), datetime.combine(last + timedelta(days=1), time(0))
    else:
        begin = datetime.combine(first, _time(form.get("start_time"), "Start time"))
        finish = datetime.combine(last, _time(form.get("end_time"), "End time"))
    start, end = core.local_to_utc(begin, tz), core.local_to_utc(finish, tz)
    if end <= start:
        raise ServiceError("The end must be after the start.")
    return start, end


def save_time_off(settings: Settings, user_id: str, tenant_id: str, role: str, form: Any, *,
                  staff_id: str | None = None, entry_id: str | None = None) -> str:
    """Add (``entry_id`` None) or edit time off. Authorisation is decided here, on the server:

    * owner: any specialist's time off and the tenant-wide closures;
    * staff: only their OWN specialist profile (their login must be linked to it); never closures.

    ``staff_id`` (add) comes from the URL path of a specialist page, ``None`` meaning a tenant-wide
    closure; for an edit the owner of the entry is read from the database, never from the form.
    Removal is ``delete_time_off`` below.
    """
    user_id = v.uuid_value(user_id, "User")
    staff_id = v.optional_uuid(staff_id, "Staff")
    entry_id = v.uuid_value(entry_id, "Time off") if entry_id else None

    def work(cursor: Any) -> str:
        target = staff_id
        if entry_id:
            target = core.get_time_off(tenant_id, entry_id, cursor=cursor, setup=True)["staff_id"]
            target = str(target) if target else None
        if role != "owner":
            mine = core.staff_for_user(tenant_id, user_id, cursor=cursor, setup=True)
            if target is None or mine is None or str(mine["id"]) != target:
                raise ServiceError("You can only change your own time off.", 403)
        if target is not None:
            core.get_staff(tenant_id, target, cursor=cursor, setup=True)       # 404 for an unknown / foreign id
        start, end = _time_off_range(form, core.load_settings(cursor).tzinfo)
        kind = "closure" if target is None else str(form.get("kind") or "leave").strip()
        if kind not in ("leave", "break", "unavailable", "other") and target is not None:
            raise ServiceError("Unknown time-off type.")
        reason = v.text(form.get("reason"), "Reason", max_length=300, required=False)
        if entry_id:
            row = core.update_time_off(tenant_id, entry_id, start_at=start, end_at=end, kind=kind,
                                       reason=reason, cursor=cursor)
            action = "bookings.time_off_updated"
        else:
            row = core.add_time_off(tenant_id, staff_id=target, start_at=start, end_at=end,
                                    kind=kind, reason=reason, created_by=user_id, cursor=cursor)
            action = "bookings.time_off_added"
        _audit(cursor, user_id, tenant_id, action, "booking_time_off", str(row["id"]),
               {"staff_id": target, "kind": kind})
        return str(row["id"])

    return _run(settings, tenant_id, work)


def delete_time_off(settings: Settings, user_id: str, tenant_id: str, role: str,
                    entry_id: str) -> str | None:
    """Remove a time-off entry or closure. The owner may remove any; a staff login only its own
    specialist's entries (decided in the core from the row, 403 otherwise). Audited in the same
    transaction. Returns the specialist id the entry belonged to (None for a closure)."""
    user_id = v.uuid_value(user_id, "User")
    entry_id = v.uuid_value(entry_id, "Time off")
    actor = _actor(user_id, role)

    def work(cursor: Any) -> str | None:
        entry = core.delete_time_off(tenant_id, entry_id, actor, cursor=cursor)
        target = str(entry["staff_id"]) if entry["staff_id"] else None
        _audit(cursor, user_id, tenant_id, "bookings.time_off_removed", "booking_time_off",
               entry_id, {"staff_id": target, "kind": entry["kind"]})
        return target

    return _run(settings, tenant_id, work)


def time_off_entry(settings: Settings, tenant_id: str, entry_id: str) -> dict[str, Any]:
    entry_id = v.uuid_value(entry_id, "Time off")

    def work(cursor: Any) -> dict[str, Any]:
        entry = core.get_time_off(tenant_id, entry_id, cursor=cursor, setup=True)
        staff = core.get_staff(tenant_id, str(entry["staff_id"]), cursor=cursor, setup=True) \
            if entry["staff_id"] else None
        return {"entry": entry, "staff": staff, "tz": core.load_settings(cursor).tzinfo}
    return _run(settings, tenant_id, work)


_SETTINGS_FIELDS = (
    ("slot_granularity_minutes", "Time slot length (minutes)"),
    ("min_notice_minutes", "Minimum notice (minutes)"),
    ("max_advance_days", "How far ahead customers can book (days)"),
    ("cancellation_cutoff_hours", "Cancellation cut-off (hours before the start)"),
)


def _utility_templates(cursor: Any) -> list[dict[str, Any]]:
    """The tenant's UTILITY templates (staff alerts may only use these). Empty before 0055."""
    cursor.execute("savepoint staff_templates_read")
    try:
        cursor.execute(
            "select id, name, status from public.whatsapp_templates "
            "where tenant_id = app.current_tenant_id() and status <> 'archived_local' "
            "and coalesce(meta_category, category) = 'UTILITY' order by name, id")
        rows = cursor.fetchall()
    except Exception as error:  # noqa: BLE001
        cursor.execute("rollback to savepoint staff_templates_read")
        if reminder_core._schema_missing(error):  # noqa: SLF001
            return []
        raise
    cursor.execute("release savepoint staff_templates_read")
    from . import message_templates  # noqa: PLC0415 - avoid an import cycle

    return [{"id": str(r[0]), "name": r[1],
             "status": message_templates.STATUS_LABELS.get(r[2], str(r[2]))} for r in rows]


def get_booking_settings(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """The rules exactly as ``parse_settings`` reads them back (defaults filled in)."""
    def work(cursor: Any) -> tuple[Any, Any, list[dict[str, Any]]]:
        parsed = core.load_settings(cursor)
        cursor.execute("select configuration from public.tenant_settings "
                       "where tenant_id = app.current_tenant_id()")
        found = cursor.fetchone()
        return parsed, (found[0] if found else {}), _utility_templates(cursor)

    parsed, configuration, staff_templates = _run(settings, tenant_id, work)
    section = configuration.get("bookings") if isinstance(configuration, dict) else None
    alerts = section.get("staff_alerts") if isinstance(section, dict) else None
    alerts = alerts if isinstance(alerts, dict) else {}
    return {**parsed.__dict__, "bounds": core.SETTINGS_BOUNDS, "fields": _SETTINGS_FIELDS,
            "followup_bounds": reminder_core.FOLLOWUP_HOURS_BOUNDS,
            "send_window_start": reminder_core.format_minutes(parsed.send_window[0]),
            "send_window_end": reminder_core.format_minutes(parsed.send_window[1]),
            "staff_new_booking_template": str(alerts.get("new_booking_template_id") or ""),
            "staff_daily_template": str(alerts.get("daily_template_id") or ""),
            "staff_templates": staff_templates}


def save_booking_settings(settings: Settings, admin_id: str, tenant_id: str, form: Any) -> None:
    values: dict[str, Any] = {}
    for key, label in _SETTINGS_FIELDS:
        low, high = core.SETTINGS_BOUNDS[key]
        raw = str(form.get(key) or "").strip()
        if not raw:
            raise ServiceError(f"{label} is required.")
        number = v.integer(raw, label, minimum=low)
        if not low <= number <= high:
            raise ServiceError(f"{label} must be between {low} and {high}.")
        values[key] = number
    mode = str(form.get("approval") or "").strip()
    if mode not in ("auto", "manual"):
        raise ServiceError("Choose whether bookings are confirmed automatically or approved manually.")
    values["auto_confirm"] = mode == "auto"
    window_start = str(form.get("send_window_start") or "").strip()
    window_end = str(form.get("send_window_end") or "").strip()
    if window_start or window_end:
        start = reminder_core._minutes(window_start)  # noqa: SLF001
        end = reminder_core._minutes(window_end)  # noqa: SLF001
        if start is None or end is None:
            raise ServiceError("Sending hours must be times like 07:00.")
        if end - start < 60:
            raise ServiceError("Sending hours must end at least one hour after they start.")
        values["send_window"] = {"start": window_start, "end": window_end}
    raw_hours = str(form.get("followup_after_hours") or "").strip()
    if raw_hours:
        # Phase 5b: hours after completion the follow-up is due (only used once the owner has
        # switched the follow-up automation on). Blank = leave as it is.
        values["followup_after_hours"] = _opt_int(form, "followup_after_hours",
                                                  "Follow-up delay (hours)",
                                                  *reminder_core.FOLLOWUP_HOURS_BOUNDS)
    if form.get("staff_scope_form"):
        # A checkbox: ticked posts "1", unticked posts nothing. The hidden marker says the form
        # carried the box, so a post without it (an older form) never switches the rule off.
        values["staff_see_own_only"] = form.get("staff_see_own_only") in ("1", "on", "true")
    if form.get("staff_alerts_form"):
        chosen = {}
        for key, field in (("new_booking_template_id", "staff_new_booking_template"),
                           ("daily_template_id", "staff_daily_template")):
            raw = str(form.get(field) or "").strip()
            chosen[key] = v.uuid_value(raw, "Template") if raw else None
        enabled = form.get("staff_alerts_enabled") in ("1", "on", "true")
        if enabled and not all(chosen.values()):
            raise ServiceError("Choose a template for both staff messages before switching "
                               "staff alerts on.")
        values["staff_alerts"] = {"enabled": enabled, **chosen}

    def work(cursor: Any) -> None:
        if "staff_alerts" in values:
            allowed = {t["id"] for t in _utility_templates(cursor)}
            for template_id in (values["staff_alerts"]["new_booking_template_id"],
                                values["staff_alerts"]["daily_template_id"]):
                if template_id and template_id not in allowed:
                    raise ServiceError("Choose one of your UTILITY templates for staff messages.")
        core.update_settings(tenant_id, values, cursor=cursor)
        _audit(cursor, admin_id, tenant_id, "bookings.settings_saved", "tenant_settings",
               tenant_id, values)

    _run(settings, tenant_id, work)




# ===========================================================================================
# Phase 2b: calendar, list, booking detail, new booking / walk-in, integration cards.
# Every function below runs in ONE tenant transaction (``_run``), takes the tenant id from the
# caller (``g.tenant_id``, never a form) and never sends a message.
# ===========================================================================================
PAGE_SIZE = 25
STATUS_LABELS = {"pending": "Pending", "confirmed": "Confirmed", "completed": "Completed",
                 "no_show": "No-show", "cancelled": "Cancelled"}
SOURCE_LABELS = {"whatsapp_ai": "WhatsApp assistant", "dashboard": "Dashboard", "walk_in": "Walk-in",
                 "phone": "Phone", "api": "API"}
#: Sources a person at the business can choose on the new-booking form.
MANUAL_SOURCES = ("dashboard", "phone", "walk_in")
_DEFAULT_RANGE = (8 * 60, 18 * 60)
_ACTOR_LABELS = {"owner": "Owner", "staff": "Staff", "customer": "Customer", "system": "System",
                 "ai_flow": "AI assistant"}


@dataclass(frozen=True)
class Viewer:
    """The signed-in dashboard user a booking read or action is for (Phase 5a, decision D-4)."""

    role: str
    user_id: str


@dataclass(frozen=True)
class _Scope:
    """``restricted`` = the viewer may only touch bookings of ``staff_id`` (None = no profile)."""

    restricted: bool = False
    staff_id: str | None = None

    def allows(self, booking: dict[str, Any]) -> bool:
        return not self.restricted or (
            self.staff_id is not None and str(booking["staff_id"]) == self.staff_id)

    @property
    def sees_nothing(self) -> bool:
        return self.restricted and self.staff_id is None


_OPEN_SCOPE = _Scope()
_NO_PROFILE_NOTE = ("Your login is not linked to a staff profile, so there are no bookings to show "
                    "you. Ask the owner to link it on the Team page.")


def _scope(cursor: Any, tenant_id: str, viewer: Viewer | None) -> _Scope:
    """Enforced here, in the service layer, for every read and action (not only in templates).

    Open for owners and for ``viewer=None`` (internal callers). For any other role it is open only
    while ``configuration.bookings.staff_see_own_only`` is off (the default); once on, it is limited
    to the staff profile linked to the user, or to nothing when there is none. Fails closed: any
    role other than "owner" is treated as staff.
    """
    if viewer is None or viewer.role == "owner":
        return _OPEN_SCOPE
    if not core.load_settings(cursor).staff_see_own_only:
        return _OPEN_SCOPE
    # Plan gate at the point of use: a plan without booking_advanced ignores a stored switch
    # (kept in the database, applies again on upgrade).
    # A plan lookup failure keeps the restriction (never widens what staff can see).
    if plans.enforcement_enabled():
        try:
            if not plans.read_plan(cursor).allows(plans.BOOKING_ADVANCED):
                return _OPEN_SCOPE
        except Exception:  # noqa: BLE001
            pass
    if not viewer.user_id:
        return _Scope(True, None)
    profile = core.staff_for_user(tenant_id, v.uuid_value(viewer.user_id, "User"), cursor=cursor)
    return _Scope(True, str(profile["id"]) if profile else None)


def _guard_booking(cursor: Any, tenant_id: str, viewer: Viewer | None, booking_id: str) -> None:
    """404 (never 403: nothing is revealed) for another staff member's booking id."""
    scope = _scope(cursor, tenant_id, viewer)
    if not scope.restricted:
        return
    try:
        booking = core.get_booking(tenant_id, booking_id, cursor=cursor)
    except core.BookingNotFound:
        raise ServiceError("Not found.", 404) from None
    if not scope.allows(booking):
        raise ServiceError("Not found.", 404)


def _viewer(role: str, user_id: str | None) -> Viewer | None:
    """Fails closed: any role other than "owner" is checked, even with no user id (a staff call
    that forgets the user id then sees nothing while the own-calendar rule is on)."""
    if role == "owner":
        return None
    return Viewer(role, user_id or "")


def _utc(now: datetime | None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _first_name(name: Any) -> str:
    parts = str(name or "").split()
    return parts[0] if parts else "Customer"


def contact_label(row: dict[str, Any]) -> str:
    """The phone number to show for a customer row: E.164 for phone-only, digits for WhatsApp."""
    if row.get("identity_kind") == "phone_only":
        return str(row.get("phone_normalized") or "")
    wa_id = str(row.get("wa_id") or "")
    return f"+{wa_id}" if wa_id.isdigit() else wa_id


def _customer_rows(cursor: Any, ids: list[str]) -> dict[str, dict[str, Any]]:
    if not ids:
        return {}
    cursor.execute(
        f"select c.id, {customers_service.display_name_sql('c.')} as name, c.wa_id, "
        "c.phone_normalized, c.identity_kind from public.customers c "
        "where c.tenant_id = app.current_tenant_id() and c.id = any(%s::uuid[])", (sorted(set(ids)),))
    out = {}
    for cid, name, wa_id, phone, kind in cursor.fetchall():
        row = {"id": str(cid), "name": name, "wa_id": wa_id, "phone_normalized": phone,
               "identity_kind": kind}
        row["contact"] = contact_label(row)
        out[str(cid)] = row
    return out


def _decorate(cursor: Any, bookings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add customer, staff and status labels to booking rows (one query each, not per row)."""
    customers = _customer_rows(cursor, [str(b["customer_id"]) for b in bookings])
    cursor.execute("select id, display_name from public.booking_staff "
                   "where tenant_id = app.current_tenant_id()")
    staff = {str(i): n for i, n in cursor.fetchall()}
    for row in bookings:
        customer = customers.get(str(row["customer_id"]), {})
        row["customer"] = customer
        row["customer_name"] = customer.get("name") or "Customer"
        row["staff_name"] = staff.get(str(row["staff_id"]), "")
        row["status_label"] = STATUS_LABELS.get(row["status"], row["status"])
        row["source_label"] = SOURCE_LABELS.get(row["source"], row["source"])
    return bookings


def _parse_day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value).strip()) if value else None
    except ValueError:
        return None


def _day_start(tz: Any, day: date) -> datetime:
    return core.local_to_utc(datetime.combine(day, time(0, 0)), tz)


def _minute(local: datetime) -> int:
    return local.hour * 60 + local.minute


def _hhmm(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _clip(tz: Any, start: datetime, end: datetime, day_start: datetime, day_end: datetime,
          granularity: int) -> tuple[int, int, bool, bool]:
    """Wall-clock minutes of ``[start, end)`` inside one local day, plus "continues" flags."""
    continues_from = start < day_start
    continues_to = end > day_end
    first = 0 if continues_from else _minute(start.astimezone(tz))
    last = 1440 if end >= day_end else _minute(end.astimezone(tz))
    if last <= first:
        last = min(1440, first + granularity)
    return first, last, continues_from, continues_to


# The core list functions return at most this many rows; when a calendar range reaches it the page
# says so instead of silently showing an incomplete day or week.
CALENDAR_ROW_LIMIT = 1000


def calendar_data(settings: Settings, tenant_id: str, *, day: date | None, view: str,
                  staff_id: str | None, show_cancelled: bool, now: datetime | None = None,
                  preferred_staff_id: str | None = None, viewer: Viewer | None = None
                  ) -> dict[str, Any]:
    """Day or week grid for the Calendar page (server-rendered table: see tenant/bookings_calendar)."""
    view = "week" if view == "week" else "day"
    now = _utc(now)

    def work(cursor: Any) -> dict[str, Any]:
        cfg = core.load_settings(cursor)
        tz, gran = cfg.tzinfo, cfg.slot_granularity_minutes
        today = now.astimezone(tz).date()
        focus = day or today
        days = ([focus - timedelta(days=focus.isoweekday() - 1) + timedelta(days=i) for i in range(7)]
                if view == "week" else [focus])
        range_start = _day_start(tz, days[0])
        range_end = _day_start(tz, days[-1] + timedelta(days=1))
        scope = _scope(cursor, tenant_id, viewer)
        staff_all = core.list_staff(tenant_id, cursor=cursor)
        if scope.restricted:        # only the viewer's own profile, or nobody
            staff_all = [s for s in staff_all if str(s["id"]) == scope.staff_id]
        wanted = scope.staff_id if scope.restricted else staff_id
        by_id = {str(s["id"]): s for s in staff_all}
        active = [s for s in staff_all if s["is_active"]]
        chosen = wanted if wanted in by_id else None
        if view == "week" and chosen is None:
            chosen = (preferred_staff_id if preferred_staff_id in by_id else
                      (str(active[0]["id"]) if active else None))
        # A booking that crossed midnight into the range starts the day before it.
        # Only the chosen specialist's bookings when one is picked (always in week view), so the
        # row limit applies per specialist rather than to the whole salon.
        rows = [] if scope.sees_nothing else core.list_bookings(
            tenant_id, range_start - timedelta(days=1), range_end,
            staff_id=chosen, limit=CALENDAR_ROW_LIMIT, cursor=cursor)
        truncated = len(rows) >= CALENDAR_ROW_LIMIT
        rows = [r for r in rows if r["end_at"] > range_start]
        if not show_cancelled:
            rows = [r for r in rows if r["status"] != "cancelled"]
        _decorate(cursor, rows)
        off_rows = [] if scope.sees_nothing else core.time_off_between(
            tenant_id, range_start, range_end, staff_id=chosen, limit=CALENDAR_ROW_LIMIT,
            cursor=cursor)
        truncated = truncated or len(off_rows) >= CALENDAR_ROW_LIMIT

        if view == "week":
            columns = ([{"staff_id": chosen, "day": d, "label": d.strftime("%a %d %b"),
                         "is_today": d == today} for d in days] if chosen else [])
        else:
            with_bookings = {str(r["staff_id"]) for r in rows}
            members = [s for s in staff_all if s["is_active"] or str(s["id"]) in with_bookings]
            if chosen:
                members = [s for s in members if str(s["id"]) == chosen]
            columns = [{"staff_id": str(s["id"]), "day": focus, "label": s["display_name"],
                        "inactive": not s["is_active"], "is_today": focus == today}
                       for s in members]

        hours: dict[str, list[dict[str, Any]]] = {}
        for sid in {c["staff_id"] for c in columns}:
            hours[sid] = core.list_schedule(tenant_id, sid, days[0], cursor=cursor)

        lo, hi = 1440, 0
        for col in columns:
            day_start = _day_start(tz, col["day"])
            day_end = _day_start(tz, col["day"] + timedelta(days=1))
            col["working"] = []
            for start, end in core.working_intervals_utc(tz, col["day"], hours[col["staff_id"]]):
                first, last, _, _ = _clip(tz, start, end, day_start, day_end, gran)
                col["working"].append((first, last))
                lo, hi = min(lo, first), max(hi, last)
            items = []
            for r in rows:
                if str(r["staff_id"]) != col["staff_id"]:
                    continue
                if not (r["start_at"] < day_end and r["end_at"] > day_start):
                    continue
                first, last, c_from, c_to = _clip(tz, r["start_at"], r["end_at"], day_start,
                                                  day_end, gran)
                items.append({
                    "kind": "booking", "id": str(r["id"]), "start": first, "end": last,
                    "time_label": (f"{r['start_at'].astimezone(tz):%H:%M}–"
                                   f"{r['end_at'].astimezone(tz):%H:%M}"),
                    "first_name": _first_name(r["customer_name"]), "service": r["service_name"],
                    "status": r["status"], "status_label": r["status_label"],
                    "staff_name": r["staff_name"], "continues_from": c_from, "continues_to": c_to,
                    "reference": r["reference"]})
            for t in off_rows:
                if t["staff_id"] is not None and str(t["staff_id"]) != col["staff_id"]:
                    continue
                if not (t["start_at"] < day_end and t["end_at"] > day_start):
                    continue
                first, last, c_from, c_to = _clip(tz, t["start_at"], t["end_at"], day_start,
                                                  day_end, gran)
                closure = t["staff_id"] is None
                items.append({
                    "kind": "closure" if closure else "time_off", "id": str(t["id"]),
                    "start": first, "end": last,
                    "label": "Closed" if closure else str(t["kind"]).replace("_", " ").capitalize(),
                    "reason": t.get("reason") or "", "continues_from": c_from, "continues_to": c_to,
                    "time_label": f"{_hhmm(first)}–{_hhmm(last if last < 1440 else 0)}"
                                  if last < 1440 else f"{_hhmm(first)}–24:00"})
            col["items"] = sorted(items, key=lambda i: (i["start"], i["end"]))
            for item in items:
                lo, hi = min(lo, item["start"]), max(hi, item["end"])
        if hi <= lo:
            lo, hi = _DEFAULT_RANGE
        lo, hi = lo // gran * gran, min(1440, -(-hi // gran) * gran)
        count = max(1, (hi - lo) // gran)

        for col in columns:
            clusters: list[dict[str, Any]] = []
            for item in col["items"]:
                r0 = (item["start"] - lo) // gran
                r1 = max(r0 + 1, -(-(item["end"] - lo) // gran))
                if clusters and r0 < clusters[-1]["r1"]:
                    clusters[-1]["r1"] = max(clusters[-1]["r1"], r1)
                    clusters[-1]["items"].append(item)
                else:
                    clusters.append({"r0": r0, "r1": r1, "items": [item]})
            col["clusters"] = {c["r0"]: c for c in clusters}
        grid = []
        skip = [0] * len(columns)
        for r in range(count):
            minute = lo + r * gran
            cells = []
            for index, col in enumerate(columns):
                cluster = col["clusters"].get(r)
                if cluster:
                    span = min(cluster["r1"], count) - r
                    skip[index] = span - 1
                    cells.append({"type": "cluster", "rowspan": span, "blocks": cluster["items"],
                                  "has_booking": any(i["kind"] == "booking" for i in cluster["items"])})
                elif skip[index] > 0:
                    skip[index] -= 1
                    cells.append({"type": "skip"})
                else:
                    on = any(a <= minute < b for a, b in col["working"])
                    cells.append({"type": "empty", "off": not on})
            grid.append({"label": _hhmm(minute), "cells": cells})

        agenda = []
        if view == "day":
            seen: set[str] = set()
            for col in columns:
                for item in col["items"]:
                    if item["kind"] == "closure":
                        if item["id"] in seen:
                            continue
                        seen.add(item["id"])
                    agenda.append({**item, "column": col["label"]})
            agenda.sort(key=lambda i: (i["start"], i["column"]))
        shown = [i for c in columns for i in c["items"] if i["kind"] == "booking"]
        return {
            "tz": tz, "tz_name": cfg.timezone, "granularity": gran, "view": view, "days": days,
            "focus": focus, "today": today, "columns": columns,
            "prev_date": focus - timedelta(days=7 if view == "week" else 1),
            "next_date": focus + timedelta(days=7 if view == "week" else 1), "grid": grid, "agenda": agenda,
            "staff_options": [{"id": str(s["id"]), "name": s["display_name"]} for s in active]
                             + ([{"id": chosen, "name": by_id[chosen]["display_name"]}]
                                if chosen and not by_id[chosen]["is_active"] else []),
            "staff_id": chosen, "has_staff": bool(active), "show_cancelled": show_cancelled,
            "booking_count": len(shown), "truncated": truncated,
            "own_only": scope.restricted, "no_profile": scope.sees_nothing,
            "no_profile_note": _NO_PROFILE_NOTE,
            "week_label": f"{days[0]:%d %b} – {days[-1]:%d %b %Y}"}

    return _run(settings, tenant_id, work)


# ----- list
def list_page(settings: Settings, tenant_id: str, args: Any, *, now: datetime | None = None,
              viewer: Viewer | None = None) -> dict[str, Any]:
    """The filtered, paginated List page. ``args`` is ``request.args``; bad values are ignored."""
    now = _utc(now)

    def work(cursor: Any) -> dict[str, Any]:
        cfg = core.load_settings(cursor)
        tz = cfg.tzinfo
        today = now.astimezone(tz).date()
        raw_from, raw_to = _parse_day(args.get("from")), _parse_day(args.get("to"))
        date_from = raw_from if "from" in args else today
        status = args.get("status") if args.get("status") in STATUS_LABELS else None
        source = args.get("source") if args.get("source") in SOURCE_LABELS else None
        staff_filter = None
        scope = _scope(cursor, tenant_id, viewer)
        staff_all = core.list_staff(tenant_id, cursor=cursor)
        if scope.restricted:
            staff_all = [s for s in staff_all if str(s["id"]) == scope.staff_id]
        if scope.restricted and scope.staff_id:
            staff_filter = scope.staff_id       # whatever the URL says
        elif args.get("staff") in {str(s["id"]) for s in staff_all}:
            staff_filter = args.get("staff")
        query = (args.get("q") or "").strip()[:80]
        try:
            page = max(1, int(args.get("page", "1")))
        except ValueError:
            page = 1
        start = _day_start(tz, date_from) if date_from else None
        end = _day_start(tz, raw_to + timedelta(days=1)) if raw_to else None
        if scope.sees_nothing:
            rows, total = [], 0
        else:
            rows, total = core.search_bookings(
                tenant_id, start=start, end=end, statuses=[status] if status else None,
                staff_id=staff_filter, source=source, query=query or None,
                limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE, cursor=cursor)
        _decorate(cursor, rows)
        return {"rows": rows, "total": total, "page": page, "page_size": PAGE_SIZE,
                "pages": max(1, -(-total // PAGE_SIZE)), "tz": tz, "today": today,
                "staff_options": [{"id": str(s["id"]), "name": s["display_name"]}
                                  for s in staff_all],
                "filters": {"from": date_from.isoformat() if date_from else "",
                            "to": raw_to.isoformat() if raw_to else "", "status": status or "",
                            "source": source or "", "staff": staff_filter or "", "q": query},
                "status_labels": STATUS_LABELS, "source_labels": SOURCE_LABELS,
                "own_only": scope.restricted, "no_profile": scope.sees_nothing,
                "no_profile_note": _NO_PROFILE_NOTE}

    return _run(settings, tenant_id, work)


# ----- detail
def _event_text(event: dict[str, Any], tz: Any, staff: dict[str, str]) -> str:
    kind, detail = event["event"], event.get("detail") or {}

    def when(value: Any) -> str:
        try:
            return datetime.fromisoformat(str(value)).astimezone(tz).strftime("%a %d %b %H:%M")
        except ValueError:
            return "?"

    if kind == "created":
        return f"Booking created ({SOURCE_LABELS.get(detail.get('source'), 'unknown source')})."
    if kind == "confirmed":
        return "Booking confirmed" + (" automatically." if detail.get("auto") else ".")
    if kind == "status_changed":
        return (f"Status changed from {STATUS_LABELS.get(detail.get('from'), detail.get('from'))} "
                f"to {STATUS_LABELS.get(detail.get('to'), detail.get('to'))}.")
    if kind == "cancelled":
        return "Booking cancelled."
    if kind == "rescheduled":
        text = f"Moved from {when(detail.get('from_start_at'))} to {when(detail.get('to_start_at'))}"
        if detail.get("from_staff_id") != detail.get("to_staff_id"):
            text += f" with {staff.get(str(detail.get('to_staff_id')), 'another specialist')}"
        return text + "."
    if kind == "note_changed":
        return "Internal note changed."
    if kind.startswith("reminder_"):
        from . import automations, booking_reminders  # noqa: PLC0415 - avoid an import cycle

        label = booking_reminders.KIND_LABELS.get(str(detail.get("kind")), "Customer message")
        reason = automations.REASON_LABELS.get(str(detail.get("reason")), detail.get("reason"))
        text = {"reminder_scheduled": f"{label} scheduled for {when(detail.get('due_at'))}",
                "reminder_sent": f"{label} sent",
                "reminder_skipped": f"{label} not sent",
                "reminder_stopped": f"{label} stopped",
                "reminder_failed": f"{label} failed" if detail.get("outcome") != "unknown"
                else f"{label}: delivery unknown"}.get(kind, label)
        return text + (f" ({reason})." if reason else ".")
    return kind.replace("_", " ").capitalize() + "."


def _allowed_actions(booking: dict[str, Any], role: str, now: datetime, cutoff_hours: int
                     ) -> dict[str, Any]:
    status, started = booking["status"], booking["start_at"] <= now
    allowed = core.TRANSITIONS[status]
    closed = status in ("completed", "no_show")
    can_close = started and (not closed or role == "owner")
    within_cutoff = role != "owner" and now > booking["start_at"] - timedelta(hours=cutoff_hours)
    open_status = status in core.BLOCKING_STATUSES
    return {
        "confirm": "confirmed" in allowed,
        "complete": "completed" in allowed and can_close,
        "no_show": "no_show" in allowed and can_close,
        "cancel": "cancelled" in allowed and not within_cutoff,
        "reschedule": open_status and not within_cutoff,
        "cutoff_blocked": open_status and within_cutoff,
        "close_waits": (not started) and ("completed" in allowed or "no_show" in allowed),
        "cutoff_hours": cutoff_hours,
    }


def booking_detail(settings: Settings, tenant_id: str, booking_id: str, role: str, *,
                   now: datetime | None = None, user_id: str | None = None) -> dict[str, Any]:
    """``user_id`` is the signed-in user; with the own-calendar rule on, a staff login gets a 404
    for any booking that is not assigned to its own staff profile."""
    booking_id = v.uuid_value(booking_id, "Booking")
    now = _utc(now)

    def work(cursor: Any) -> dict[str, Any]:
        cfg = core.load_settings(cursor)
        try:
            booking = core.get_booking(tenant_id, booking_id, cursor=cursor)
        except core.BookingNotFound:
            raise ServiceError("Not found.", 404) from None
        if not _scope(cursor, tenant_id, _viewer(role, user_id)).allows(booking):
            raise ServiceError("Not found.", 404)
        _decorate(cursor, [booking])
        events = core.list_events(tenant_id, booking_id, cursor=cursor)
        cursor.execute("select id, display_name from public.booking_staff "
                       "where tenant_id = app.current_tenant_id()")
        staff = {str(i): n for i, n in cursor.fetchall()}
        timeline = [{"at": e["created_at"], "actor": _ACTOR_LABELS.get(e["actor_type"], "System"),
                     "text": _event_text(e, cfg.tzinfo, staff)} for e in events]
        conversation_id = booking.get("conversation_id")
        if conversation_id is None and booking["customer"].get("identity_kind") == "whatsapp":
            cursor.execute(
                "select id from public.conversations where tenant_id = app.current_tenant_id() "
                "and customer_id = %s order by last_message_at desc nulls last, created_at desc limit 1",
                (str(booking["customer_id"]),))
            row = cursor.fetchone()
            conversation_id = row[0] if row else None
        from . import booking_reminders  # noqa: PLC0415 - avoid an import cycle

        messages = booking_reminders.for_booking(cursor, booking_id)
        return {"booking": booking, "timeline": timeline, "tz": cfg.tzinfo, "messages": messages,
                "conversation_id": str(conversation_id) if conversation_id else None,
                "actions": _allowed_actions(booking, role, now, cfg.cancellation_cutoff_hours),
                "phone_only": booking["customer"].get("identity_kind") == "phone_only"}

    return _run(settings, tenant_id, work)


def _staff_cutoff_guard(cursor: Any, tenant_id: str, role: str, booking_id: str,
                        version: int | None, now: datetime) -> None:
    """Staff may not cancel or move a booking inside the cancellation cut-off; the owner may.

    The core only applies the cut-off to customer-side actors, so the dashboard adds this rule
    for the ``staff`` role. A stale version or a closed booking is left to the core, which
    raises the more precise error.
    """
    if role == "owner":
        return
    booking = core.get_booking(tenant_id, booking_id, cursor=cursor)
    if booking["status"] not in core.BLOCKING_STATUSES:
        return
    if version is not None and int(booking["version"]) != version:
        return
    hours = core.load_settings(cursor).cancellation_cutoff_hours
    if now > booking["start_at"] - timedelta(hours=hours):
        raise core.CancellationCutoff(f"staff cannot change a booking within {hours} hours of start")


def _version(form: Any) -> int | None:
    return v.integer(form.get("version"), "Version", minimum=1) if form.get("version") else None


def cancel_booking(settings: Settings, admin_id: str, tenant_id: str, role: str, booking_id: str,
                   form: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    booking_id = v.uuid_value(booking_id, "Booking")
    reason = v.text(form.get("reason"), "Reason", max_length=300, required=False)
    version = _version(form)
    now = _utc(now)

    def work(cursor: Any) -> dict[str, Any]:
        _guard_booking(cursor, tenant_id, Viewer(role, admin_id), booking_id)
        _staff_cutoff_guard(cursor, tenant_id, role, booking_id, version, now)
        booking = core.cancel_booking(tenant_id, booking_id, _actor(admin_id, role), reason,
                                      expected_version=version, now=now, cursor=cursor)
        _audit(cursor, admin_id, tenant_id, "bookings.booking_cancelled", "booking",
               booking_id, {})
        return booking

    return _run(settings, tenant_id, work)


def reschedule_booking(settings: Settings, admin_id: str, tenant_id: str, role: str,
                       booking_id: str, form: dict[str, Any], *, now: datetime | None = None
                       ) -> dict[str, Any]:
    booking_id = v.uuid_value(booking_id, "Booking")
    start, staff_id = _slot_value(form.get("slot")) if form.get("slot") else (
        _datetime(form.get("start_at"), "New start"), v.optional_uuid(form.get("staff_id"), "Staff"))
    version = _version(form)
    now = _utc(now)

    def work(cursor: Any) -> dict[str, Any]:
        _guard_booking(cursor, tenant_id, Viewer(role, admin_id), booking_id)
        scope = _scope(cursor, tenant_id, Viewer(role, admin_id))
        if scope.restricted and staff_id and staff_id != scope.staff_id:
            raise ServiceError("You can only move bookings within your own calendar.", 403)
        _staff_cutoff_guard(cursor, tenant_id, role, booking_id, version, now)
        booking = core.reschedule_booking(tenant_id, booking_id, start, staff_id,
                                          _actor(admin_id, role), version, now=now, cursor=cursor)
        _audit(cursor, admin_id, tenant_id, "bookings.booking_rescheduled", "booking",
               booking_id, {})
        return booking

    return _run(settings, tenant_id, work)


def set_booking_status(settings: Settings, admin_id: str, tenant_id: str, role: str,
                       booking_id: str, form: dict[str, Any], *, now: datetime | None = None
                       ) -> dict[str, Any]:
    booking_id = v.uuid_value(booking_id, "Booking")
    status = str(form.get("status") or "").strip()
    version = _version(form)
    now = _utc(now)

    def work(cursor: Any) -> dict[str, Any]:
        _guard_booking(cursor, tenant_id, Viewer(role, admin_id), booking_id)
        booking = core.set_status(tenant_id, booking_id, status, _actor(admin_id, role),
                                  expected_version=version, now=now, cursor=cursor)
        _audit(cursor, admin_id, tenant_id, "bookings.booking_status_changed", "booking",
               booking_id, {"status": status})
        return booking

    return _run(settings, tenant_id, work)


def save_booking_note(settings: Settings, admin_id: str, tenant_id: str, role: str,
                      booking_id: str, form: dict[str, Any]) -> dict[str, Any]:
    booking_id = v.uuid_value(booking_id, "Booking")
    notes = v.text(form.get("notes"), "Note", max_length=2000, required=False)
    version = _version(form)

    def work(cursor: Any) -> dict[str, Any]:
        _guard_booking(cursor, tenant_id, Viewer(role, admin_id), booking_id)
        booking = core.update_notes(tenant_id, booking_id, notes, _actor(admin_id, role),
                                    expected_version=version, cursor=cursor)
        _audit(cursor, admin_id, tenant_id, "bookings.booking_note_changed", "booking",
               booking_id, {})
        return booking

    return _run(settings, tenant_id, work)


# ----- slots, customers and the new-booking form
def _slot_value(value: Any) -> tuple[datetime, str | None]:
    """``"<ISO UTC instant>|<staff id or empty>"`` as posted by a slot button."""
    start_text, _, staff_text = str(value or "").partition("|")
    return _datetime(start_text, "Time"), v.optional_uuid(staff_text or None, "Specialist")


def slot_options(settings: Settings, tenant_id: str, service_id: str, day: date,
                 staff_id: str | None, *, now: datetime | None = None,
                 exclude_booking_id: str | None = None) -> dict[str, Any]:
    """The slots ``core.get_availability`` offers for one local date, as buttons."""
    now = _utc(now)

    def work(cursor: Any) -> dict[str, Any]:
        tz = core.load_settings(cursor).tzinfo
        try:
            slots = core.get_availability(
                tenant_id, service_id, day, day, staff_id, now=now, secret=settings.secret_key,
                exclude_booking_id=exclude_booking_id, cursor=cursor)
        except core.ServiceInactive:
            raise ServiceError("That service is not available.", 409) from None
        except core.BookingNotFound:
            raise ServiceError("That service was not found.", 404) from None
        # The date may be the local day after a UTC conversion: keep only this local date.
        slots = [s for s in slots if s.start_at.astimezone(tz).date() == day]
        return {"tz": tz, "slots": [{
            "value": f"{s.start_at.isoformat()}|{s.staff_id or ''}",
            "label": f"{s.start_at.astimezone(tz):%H:%M}", "start_at": s.start_at,
            "staff_id": s.staff_id} for s in slots]}

    return _run(settings, tenant_id, work)


def search_customers(settings: Settings, tenant_id: str, query: str, limit: int = 8
                     ) -> list[dict[str, Any]]:
    """Existing customers matching a name or phone fragment (simulator test customers hidden)."""
    text = (query or "").strip()[:80]
    if len(text) < 2:
        return []
    like = f"%{text.lower().replace('!', '!!').replace('%', '!%').replace('_', '!_')}%"
    digits = re.sub(r"\D", "", text)
    digit_like = f"%{digits}%" if len(digits) >= 3 else None

    def work(cursor: Any) -> list[dict[str, Any]]:
        cursor.execute(
            f"select c.id from public.customers c where c.tenant_id = app.current_tenant_id() "
            f"{customers_service.SIMULATOR_CUSTOMER_FILTER.format(alias='c.')} "
            "and (lower(coalesce(c.name, '')) like %s escape '!' "
            "     or (%s::text is not null and regexp_replace(coalesce(c.phone_normalized, c.wa_id), "
            "         '[^0-9]', '', 'g') like %s)) "
            "order by (c.identity_kind = 'whatsapp') desc, c.last_interaction_at desc nulls last, "
            "c.created_at desc limit %s", (like, digit_like, digit_like, limit))
        ids = [str(r[0]) for r in cursor.fetchall()]
        found = _customer_rows(cursor, ids)
        return [found[i] for i in ids if i in found]

    return _run(settings, tenant_id, work)


def customer_summary(settings: Settings, tenant_id: str, customer_id: str) -> dict[str, Any] | None:
    customer_id = v.uuid_value(customer_id, "Customer")
    return _run(settings, tenant_id,
                lambda cursor: _customer_rows(cursor, [customer_id]).get(customer_id))


def _resolve_customer(cursor: Any, admin_id: str, tenant_id: str, customer_id: str | None,
                      name: str | None, phone: str | None, token: str) -> str:
    """The customer a manual booking is for: an existing one, one found by phone, or a new
    phone-only / walk-in contact (D-10). A phone-only contact is never messaged."""
    if customer_id:
        cursor.execute("select id from public.customers where id = %s "
                       "and tenant_id = app.current_tenant_id()", (customer_id,))
        row = cursor.fetchone()
        if row is None:
            raise ServiceError("That customer was not found. Search again.", 404)
        return str(row[0])
    phone_e164 = _wa_number(phone)
    if phone_e164:
        digits = phone_e164[1:]
        cursor.execute(
            "select id from public.customers where tenant_id = app.current_tenant_id() "
            "and identity_kind = 'whatsapp' and (wa_id = %s or phone_normalized in (%s, %s)) "
            "order by last_interaction_at desc nulls last, created_at limit 1",
            (digits, digits, phone_e164))
        row = cursor.fetchone()
        if row:
            return str(row[0])
        cursor.execute(
            "select id from public.customers where tenant_id = app.current_tenant_id() "
            "and identity_kind = 'phone_only' and phone_normalized = %s", (phone_e164,))
        row = cursor.fetchone()
        if row:
            return str(row[0])
        wa_id = f"phone:{phone_e164}"
    elif name:
        # A name-only walk-in: the id is derived from the form token, so a double submit
        # finds the same contact instead of creating a second one.
        wa_id = "walkin:" + hashlib.sha256(f"{tenant_id}:{token}".encode()).hexdigest()[:32]
    else:
        raise ServiceError("Choose a customer, or enter a name (and a phone number if you have one).")
    if not name:
        raise ServiceError("Enter the customer's name.")
    cursor.execute(
        "insert into public.customers (tenant_id, wa_id, name, phone_normalized, identity_kind, "
        "metadata) values (app.current_tenant_id(), %s, %s, %s, 'phone_only', "
        "'{\"source\": \"dashboard\"}'::jsonb) on conflict do nothing", (wa_id, name, phone_e164))
    created = cursor.rowcount == 1
    cursor.execute("select id from public.customers where tenant_id = app.current_tenant_id() "
                   "and wa_id = %s", (wa_id,))
    customer = str(cursor.fetchone()[0])
    if created:
        _audit(cursor, admin_id, tenant_id, "bookings.customer_created", "customer", customer,
               {"identity_kind": "phone_only"})
    return customer


def create_booking(settings: Settings, admin_id: str, tenant_id: str, role: str,
                   form: dict[str, Any], *, now: datetime | None = None, walk_in: bool = False
                   ) -> dict[str, Any]:
    """Manual or walk-in booking. ``form['form_token']`` is the idempotency key: a double click
    replays the first booking. The customer is resolved (or created) in the same transaction, so a
    refused booking leaves no stray contact behind."""
    now = _utc(now)
    service_id = v.uuid_value(form.get("service_id"), "Service")
    key = v.text(form.get("form_token"), "Form token", max_length=200)
    notes = v.text(form.get("notes"), "Notes", max_length=2000, required=False)
    customer_id = v.optional_uuid(form.get("customer_id"), "Customer")
    name = v.text(form.get("new_name"), "Name", max_length=120, required=False)
    phone = form.get("new_phone")
    if walk_in:
        source = "walk_in"
        start = now.replace(second=0, microsecond=0)
        staff_id = v.optional_uuid(form.get("staff_id"), "Specialist")
    else:
        source = str(form.get("source") or "dashboard").strip()
        if source not in MANUAL_SOURCES:
            raise ServiceError("Unknown booking source.")
        if form.get("slot"):
            start, staff_id = _slot_value(form.get("slot"))
        else:                                   # an explicit instant (and optional specialist)
            start = _datetime(form.get("start_at"), "Start")
            staff_id = v.optional_uuid(form.get("staff_id"), "Staff")
    actor = _actor(admin_id, role)

    def work(cursor: Any) -> dict[str, Any]:
        nonlocal staff_id
        scope = _scope(cursor, tenant_id, Viewer(role, admin_id))
        if scope.restricted:
            # A staff member only books into their own calendar: "any specialist" means themselves.
            if scope.staff_id is None:
                raise ServiceError(_NO_PROFILE_NOTE, 409)
            if staff_id and staff_id != scope.staff_id:
                raise ServiceError("You can only create bookings in your own calendar.", 403)
            staff_id = scope.staff_id
        cid = _resolve_customer(cursor, admin_id, tenant_id, customer_id, name, phone, key or "")
        booking = core.create_booking(
            tenant_id, cid, service_id, staff_id, start, source, key or "", actor, notes,
            now=now, cursor=cursor)
        if not booking["replayed"]:
            _audit(cursor, admin_id, tenant_id, "bookings.booking_created", "booking",
                   str(booking["id"]), {"source": source, "service_id": service_id})
        return booking

    return _run(settings, tenant_id, work)


def new_booking_choices(settings: Settings, tenant_id: str, *, viewer: Viewer | None = None
                        ) -> dict[str, Any]:
    """Active services with the specialists who perform each (for the service/specialist pickers).
    Under the own-calendar rule a staff member is offered only themselves."""
    def work(cursor: Any) -> dict[str, Any]:
        scope = _scope(cursor, tenant_id, viewer)
        services = core.list_services(tenant_id, only_active=True, cursor=cursor)
        for service in services:
            members = core.list_staff_for_service(tenant_id, str(service["id"]), cursor=cursor)
            service["staff"] = ([m for m in members if str(m["id"]) == scope.staff_id]
                                if scope.restricted else members)
        return {"services": services, "tz": core.load_settings(cursor).tzinfo,
                "own_only": scope.restricted, "own_staff_id": scope.staff_id,
                "no_profile": scope.sees_nothing, "no_profile_note": _NO_PROFILE_NOTE}
    return _run(settings, tenant_id, work)


# ----- integration cards (customer page, overview, inbox)
def customer_bookings(settings: Settings, tenant_id: str, customer_id: str, *,
                      now: datetime | None = None, viewer: Viewer | None = None) -> dict[str, Any]:
    customer_id = v.uuid_value(customer_id, "Customer")
    now = _utc(now)

    def work(cursor: Any) -> dict[str, Any]:
        scope = _scope(cursor, tenant_id, viewer)
        if scope.sees_nothing:
            return {"upcoming": [], "history": [], "history_total": 0}
        upcoming, _ = core.search_bookings(
            tenant_id, customer_id=customer_id, start=now, statuses=["pending", "confirmed"],
            staff_id=scope.staff_id, limit=10, cursor=cursor)
        history, total = core.search_bookings(
            tenant_id, customer_id=customer_id, exclude_upcoming_from=now, newest_first=True,
            staff_id=scope.staff_id, limit=10, cursor=cursor)
        return {"upcoming": _decorate(cursor, upcoming), "history": _decorate(cursor, history),
                "history_total": total}

    return _run(settings, tenant_id, work)


def todays_bookings(settings: Settings, tenant_id: str, *, now: datetime | None = None,
                    viewer: Viewer | None = None) -> dict[str, Any]:
    now = _utc(now)

    def work(cursor: Any) -> dict[str, Any]:
        tz = core.load_settings(cursor).tzinfo
        today = now.astimezone(tz).date()
        scope = _scope(cursor, tenant_id, viewer)
        rows = [] if scope.sees_nothing else core.list_bookings(
            tenant_id, _day_start(tz, today), _day_start(tz, today + timedelta(days=1)),
            staff_id=scope.staff_id, limit=200, cursor=cursor)
        rows = [r for r in rows if r["status"] != "cancelled"]
        return {"bookings": _decorate(cursor, rows)[:8], "count": len(rows),
                "remaining": sum(1 for r in rows if r["end_at"] > now
                                 and r["status"] in core.BLOCKING_STATUSES)}

    return _run(settings, tenant_id, work)


def next_booking_for_customer(settings: Settings, tenant_id: str, customer_id: str, *,
                              now: datetime | None = None, viewer: Viewer | None = None
                              ) -> dict[str, Any] | None:
    customer_id = v.uuid_value(customer_id, "Customer")
    now = _utc(now)

    def work(cursor: Any) -> dict[str, Any] | None:
        scope = _scope(cursor, tenant_id, viewer)
        if scope.sees_nothing:
            return None
        rows, _ = core.search_bookings(
            tenant_id, customer_id=customer_id, start=now, statuses=["pending", "confirmed"],
            staff_id=scope.staff_id, limit=1, cursor=cursor)
        return rows[0] if rows else None

    return _run(settings, tenant_id, work)
