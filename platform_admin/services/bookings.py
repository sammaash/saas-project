"""Validation and audit wrappers around ``saas.bookings`` (Phase 1; no route uses them yet).

The dashboard (Phase 2) calls these, never ``saas.bookings`` directly:

* form values are validated here (the core re-checks everything that matters);
* every typed ``saas.bookings.BookingError`` becomes a user-safe ``ServiceError``;
* each change runs inside a tenant transaction and ``audit.record`` is called before it commits. The
  audit event is written over a SEPARATE platform connection, so the guarantee is one-directional:
  a booking change never commits without its audit event (an audit failure rolls the change back),
  but if the final tenant commit itself fails after the audit write, an audit event can exist for a
  change that did not commit. The two are not a single atomic transaction;
* the tenant id comes from the server (``g.tenant_id``), never from a form.

Everything is gated by ``configuration.bookings.enabled`` inside ``saas.bookings``; with the flag off
each call fails with a 409 before touching a booking table.
"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any

from saas import bookings as core
from saas.tenant_context import tenant_transaction

from ..config import Settings
from . import audit, validation as v
from .validation import ServiceError

#: Typed core error -> (HTTP status, safe message shown to the user).
_ERRORS: dict[type[core.BookingError], tuple[int, str]] = {
    core.BookingsDisabled: (409, "Bookings are not enabled for this business."),
    core.BookingNotFound: (404, "Not found."),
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
def create_service(settings: Settings, admin_id: str, tenant_id: str, form: dict[str, Any]) -> str:
    values = {
        "name": v.text(form.get("name"), "Service name", max_length=120),
        "duration_minutes": v.integer(form.get("duration_minutes"), "Duration", minimum=5, default=0),
        "buffer_after_minutes": v.integer(form.get("buffer_after_minutes"), "Buffer", minimum=0),
        "description": v.text(form.get("description"), "Description", max_length=1000, required=False),
        "category": v.text(form.get("category"), "Category", max_length=80, required=False),
        "price": v.price(form["price"]) if str(form.get("price") or "").strip() else None,
        "sort_order": v.integer(form.get("sort_order"), "Sort order"),
    }
    if not 5 <= values["duration_minutes"] <= 720:
        raise ServiceError("Duration must be between 5 and 720 minutes.")
    if values["buffer_after_minutes"] > 240:
        raise ServiceError("Buffer must be between 0 and 240 minutes.")

    def work(cursor: Any) -> str:
        service_id = str(core.create_service(tenant_id, cursor=cursor, **values)["id"])
        audit.record(settings, admin_id, tenant_id, "bookings.service_created", "booking_service",
                     service_id, {"name": values["name"]})
        return service_id

    return _run(settings, tenant_id, work)


def set_service_active(settings: Settings, admin_id: str, tenant_id: str, service_id: str,
                       active: bool) -> None:
    service_id = v.uuid_value(service_id, "Service")

    def work(cursor: Any) -> None:
        core.set_service_active(tenant_id, service_id, active, cursor=cursor)
        audit.record(settings, admin_id, tenant_id,
                     "bookings.service_activated" if active else "bookings.service_archived",
                     "booking_service", service_id, {})

    _run(settings, tenant_id, work)


def create_staff(settings: Settings, admin_id: str, tenant_id: str, form: dict[str, Any]) -> str:
    name = v.text(form.get("display_name"), "Name", max_length=120)
    sort_order = v.integer(form.get("sort_order"), "Sort order")
    user_id = v.optional_uuid(form.get("user_id"), "Login")

    def work(cursor: Any) -> str:
        staff_id = str(core.create_staff(tenant_id, display_name=name, user_id=user_id,
                                         sort_order=sort_order, cursor=cursor)["id"])
        audit.record(settings, admin_id, tenant_id, "bookings.staff_created", "booking_staff",
                     staff_id, {"display_name": name})
        return staff_id

    return _run(settings, tenant_id, work)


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
        audit.record(settings, admin_id, tenant_id, "bookings.staff_assigned", "booking_service",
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
        audit.record(settings, admin_id, tenant_id, "bookings.schedule_saved", "booking_staff",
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
        audit.record(settings, admin_id, tenant_id, "bookings.time_off_added", "booking_time_off",
                     str(row["id"]), {"staff_id": staff_id, "kind": kind})
        return str(row["id"])

    return _run(settings, tenant_id, work)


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
            audit.record(settings, admin_id, tenant_id, "bookings.booking_created", "booking",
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
        audit.record(settings, admin_id, tenant_id, "bookings.booking_cancelled", "booking",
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
        audit.record(settings, admin_id, tenant_id, "bookings.booking_rescheduled", "booking",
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
        audit.record(settings, admin_id, tenant_id, "bookings.booking_status_changed", "booking",
                     booking_id, {"status": status})
        return booking

    return _run(settings, tenant_id, work)
