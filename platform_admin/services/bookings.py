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

import json
import re
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from saas import bookings as core
from saas.tenant_admin import tenant_admin
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import audit, bot_config, validation as v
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
    core.CancellationCutoff: (409, "It is too close to the start time to change this booking."),
    core.IdempotencyConflict: (409, "This request was already used for a different booking."),
    core.InvalidSlotToken: (409, "That slot offer expired. Please choose a time again."),
}


def _service_error(error: core.BookingError) -> ServiceError:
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
        before = core.get_service(tenant_id, service_id, cursor=cursor)
        if values.get("product_id") != (str(before["product_id"]) if before.get("product_id") else None):
            _hybrid_only(cursor, values)
        core.update_service(tenant_id, service_id, cursor=cursor, **values)
        changed = sorted(k for k, new in values.items()
                         if (before.get(k) if k != "product_id" else
                             (str(before["product_id"]) if before.get("product_id") else None)) != new)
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
        before = core.get_staff(tenant_id, staff_id, cursor=cursor)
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
def get_switch(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """The switch as the configuration editor shows it (a Bot Studio tenant's working copy)."""
    stored = bot_config.editor_configuration(settings, v.uuid_value(tenant_id, "Tenant"))
    configuration = stored.get("configuration") or {}
    return {"model": core.business_model(configuration),
            "enabled": core.bookings_enabled(configuration),
            "studio": stored.get("studio") is not None,
            "version": bot_config.version_of(stored)}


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
            "enabled": core.bookings_enabled(configuration),
            "model": core.business_model(configuration),
            "timezone": stored.get("timezone") or "Africa/Nairobi"}


def number_status(staff: dict[str, Any]) -> str:
    """"Verified" only when the verified number equals the current one (D-12); Phase 3 sets it."""
    if not staff.get("wa_number"):
        return "No number"
    if staff.get("wa_verified_number") and staff["wa_verified_number"] == staff["wa_number"]:
        return "Verified"
    return "Not verified"


def own_staff(settings: Settings, tenant_id: str, user_id: str) -> dict[str, Any] | None:
    return _run(settings, tenant_id, lambda cur: core.staff_for_user(tenant_id, user_id, cursor=cur))


def services_overview(settings: Settings, tenant_id: str) -> list[dict[str, Any]]:
    """Active services first, then archived; each with its assigned specialists' names."""
    def work(cursor: Any) -> list[dict[str, Any]]:
        services = core.list_services(tenant_id, only_active=False, cursor=cursor)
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
        service = core.get_service(tenant_id, service_id, cursor=cursor)
        return {"service": service,
                "staff": core.list_service_staff(tenant_id, service_id, cursor=cursor),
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
        rows = core.list_service_staff(tenant_id, service_id, cursor=cursor)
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
        staff = core.list_staff(tenant_id, cursor=cursor)
        for row in staff:
            row["number_status"] = number_status(row)
        return {"staff": staff,
                "closures": core.list_time_off(tenant_id, tenant_wide=True, from_at=now,
                                               cursor=cursor),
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
        staff = core.get_staff(tenant_id, staff_id, cursor=cursor)
        staff["number_status"] = number_status(staff)
        schedule = core.list_schedule(tenant_id, staff_id, today, cursor=cursor)
        current = [r for r in schedule
                   if (r["effective_from"] is None or r["effective_from"] <= today)]
        upcoming = [r for r in schedule if r["effective_from"] and r["effective_from"] > today]
        return {"staff": staff, "current": current, "upcoming": upcoming,
                "time_off": core.list_time_off(tenant_id, staff_id=staff_id, from_at=now,
                                               cursor=cursor),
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
            target = core.get_time_off(tenant_id, entry_id, cursor=cursor)["staff_id"]
            target = str(target) if target else None
        if role != "owner":
            mine = core.staff_for_user(tenant_id, user_id, cursor=cursor)
            if target is None or mine is None or str(mine["id"]) != target:
                raise ServiceError("You can only change your own time off.", 403)
        if target is not None:
            core.get_staff(tenant_id, target, cursor=cursor)       # 404 for an unknown / foreign id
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
        entry = core.get_time_off(tenant_id, entry_id, cursor=cursor)
        staff = core.get_staff(tenant_id, str(entry["staff_id"]), cursor=cursor) \
            if entry["staff_id"] else None
        return {"entry": entry, "staff": staff, "tz": core.load_settings(cursor).tzinfo}
    return _run(settings, tenant_id, work)


_SETTINGS_FIELDS = (
    ("slot_granularity_minutes", "Time slot length (minutes)"),
    ("min_notice_minutes", "Minimum notice (minutes)"),
    ("max_advance_days", "How far ahead customers can book (days)"),
    ("cancellation_cutoff_hours", "Cancellation cut-off (hours before the start)"),
)


def get_booking_settings(settings: Settings, tenant_id: str) -> dict[str, Any]:
    """The rules exactly as ``parse_settings`` reads them back (defaults filled in)."""
    parsed = _run(settings, tenant_id, lambda cur: core.load_settings(cur))
    return {**parsed.__dict__, "bounds": core.SETTINGS_BOUNDS, "fields": _SETTINGS_FIELDS}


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

    def work(cursor: Any) -> None:
        core.update_settings(tenant_id, values, cursor=cursor)
        _audit(cursor, admin_id, tenant_id, "bookings.settings_saved", "tenant_settings",
               tenant_id, values)

    _run(settings, tenant_id, work)


# -- bookings ---------------------------------------------------------------------------------
def create_booking(settings: Settings, admin_id: str, tenant_id: str, role: str,
                   form: dict[str, Any]) -> dict[str, Any]:
    """Manual / walk-in booking from the dashboard. ``form['form_token']`` is the idempotency key."""
    source = str(form.get("source") or "dashboard").strip()
    if source not in ("dashboard", "walk_in", "phone"):
        raise ServiceError("Unknown booking source.")
    customer_id = v.uuid_value(form.get("customer_id"), "Customer")
    service_id = v.uuid_value(form.get("service_id"), "Service")
    staff_id = v.optional_uuid(form.get("staff_id"), "Staff")
    start = _datetime(form.get("start_at"), "Start")
    key = v.text(form.get("form_token"), "Form token", max_length=200)
    notes = v.text(form.get("notes"), "Notes", max_length=2000, required=False)
    actor = _actor(admin_id, role)

    def work(cursor: Any) -> dict[str, Any]:
        booking = core.create_booking(
            tenant_id, customer_id, service_id, staff_id, start, source, key or "", actor, notes,
            cursor=cursor)
        if not booking["replayed"]:
            _audit(cursor, admin_id, tenant_id, "bookings.booking_created", "booking",
                         str(booking["id"]), {"source": source, "service_id": service_id})
        return booking

    return _run(settings, tenant_id, work)


def cancel_booking(settings: Settings, admin_id: str, tenant_id: str, role: str, booking_id: str,
                   form: dict[str, Any]) -> dict[str, Any]:
    booking_id = v.uuid_value(booking_id, "Booking")
    reason = v.text(form.get("reason"), "Reason", max_length=300, required=False)
    version = v.integer(form.get("version"), "Version", minimum=1) if form.get("version") else None

    def work(cursor: Any) -> dict[str, Any]:
        booking = core.cancel_booking(tenant_id, booking_id, _actor(admin_id, role), reason,
                                      expected_version=version, cursor=cursor)
        _audit(cursor, admin_id, tenant_id, "bookings.booking_cancelled", "booking",
                     booking_id, {})
        return booking

    return _run(settings, tenant_id, work)


def reschedule_booking(settings: Settings, admin_id: str, tenant_id: str, role: str,
                       booking_id: str, form: dict[str, Any]) -> dict[str, Any]:
    booking_id = v.uuid_value(booking_id, "Booking")
    start = _datetime(form.get("start_at"), "New start")
    staff_id = v.optional_uuid(form.get("staff_id"), "Staff")
    version = v.integer(form.get("version"), "Version", minimum=1) if form.get("version") else None

    def work(cursor: Any) -> dict[str, Any]:
        booking = core.reschedule_booking(tenant_id, booking_id, start, staff_id,
                                          _actor(admin_id, role), version, cursor=cursor)
        _audit(cursor, admin_id, tenant_id, "bookings.booking_rescheduled", "booking",
                     booking_id, {})
        return booking

    return _run(settings, tenant_id, work)


def set_booking_status(settings: Settings, admin_id: str, tenant_id: str, role: str,
                       booking_id: str, form: dict[str, Any]) -> dict[str, Any]:
    booking_id = v.uuid_value(booking_id, "Booking")
    status = str(form.get("status") or "").strip()
    version = v.integer(form.get("version"), "Version", minimum=1) if form.get("version") else None

    def work(cursor: Any) -> dict[str, Any]:
        booking = core.set_status(tenant_id, booking_id, status, _actor(admin_id, role),
                                  expected_version=version, cursor=cursor)
        _audit(cursor, admin_id, tenant_id, "bookings.booking_status_changed", "booking",
                     booking_id, {"status": status})
        return booking

    return _run(settings, tenant_id, work)
