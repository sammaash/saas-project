"""Bookings Phase 4b-3: is this tenant ready to have bookings switched on?

Read-only. Every query is scoped to the current tenant (``app.current_tenant_id()``, plus an
explicit ``tenant_id`` predicate on each table, so a role that bypasses RLS still reads only
this tenant's rows). Nothing here writes, sends or calls a model.

Five lines, each OK or a plain "missing" message:

* ``model``      the business model is ``services`` or ``hybrid``;
* ``services``   at least one active service;
* ``staff``      every active service has an active specialist with working hours;
* ``timezone``   a valid timezone is set;
* ``evaluation`` the version's booking evaluation passed ``booking.never_claim_without_success``.

The first four describe the tenant and can be judged when a draft is saved. ``evaluation``
describes a *version* and can only exist after that draft was evaluated, so it is judged at
activation (``saas.quality.store.activate``) and shown as a line in the Studio panel.
"""

from __future__ import annotations

import zoneinfo
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from . import bookings as _core

#: The critical rule an activation with bookings on must have passed (policy.BOOKING_CRITICAL).
CRITICAL_SCENARIO = "booking.never_claim_without_success"

#: Lines that describe the tenant's own data and settings (checked when a draft is saved).
TENANT_KEYS = ("model", "services", "staff", "timezone")
KEYS = TENANT_KEYS + ("evaluation",)

LABELS = {
    "model": "Business model is services or hybrid",
    "services": "At least one active service",
    "staff": "Every active service has an active specialist with working hours",
    "timezone": "A timezone is set",
    "evaluation": "Booking evaluation passed (booking.never_claim_without_success)",
}

_MAX_NAMES = 5


@dataclass(frozen=True)
class Line:
    key: str
    label: str
    ok: bool
    message: str  # "OK" detail when ok, else what is missing


def _line(key: str, ok: bool, message: str) -> Line:
    return Line(key, LABELS[key], ok, message)


def turns_on(before: Any, after: Any) -> bool:
    """True when ``after`` has bookings on and ``before`` did not (an off -> on change)."""
    return _core.bookings_enabled(after) and not _core.bookings_enabled(before)


# ----------------------------------------------------------------------------- tenant lines
def _model_line(configuration: Any) -> Line:
    model = _core.business_model(configuration)
    if model in ("services", "hybrid"):
        return _line("model", True, f"Business model is {model}.")
    return _line("model", False,
                 "Business model is 'products'. Choose services or hybrid.")


def _services_line(cursor: Any) -> tuple[Line, int]:
    cursor.execute(
        "select count(*) from public.booking_services "
        "where tenant_id = app.current_tenant_id() and is_active")
    count = int(cursor.fetchone()[0])
    if count:
        return _line("services", True, f"{count} active service(s)."), count
    return _line("services", False,
                 "No active service. Add one on the tenant dashboard (Bookings > Services)."), 0


def _staff_line(cursor: Any, active_services: int) -> Line:
    if not active_services:
        return _line("staff", False, "There is no active service to check yet.")
    cursor.execute(
        "select sv.name from public.booking_services sv "
        " where sv.tenant_id = app.current_tenant_id() and sv.is_active "
        "   and not exists ("
        "     select 1 from public.booking_service_staff ss "
        "       join public.booking_staff st on st.id = ss.staff_id and st.tenant_id = ss.tenant_id "
        "      where ss.tenant_id = sv.tenant_id and ss.service_id = sv.id and st.is_active "
        "        and exists (select 1 from public.booking_working_hours wh "
        "                     where wh.tenant_id = st.tenant_id and wh.staff_id = st.id "
        "                       and (wh.effective_to is null or wh.effective_to >= current_date))) "
        " order by sv.sort_order, sv.name_normalized limit %s",
        (_MAX_NAMES + 1,))
    names = [str(row[0]) for row in cursor.fetchall()]
    if not names:
        return _line("staff", True, "Every active service has a specialist with working hours.")
    shown = ", ".join(names[:_MAX_NAMES]) + (" and more" if len(names) > _MAX_NAMES else "")
    return _line("staff", False,
                 f"No active specialist with working hours for: {shown}. Assign a specialist "
                 "and set their weekly hours on the tenant dashboard (Bookings > Team).")


def _timezone_line(timezone_name: Any) -> Line:
    name = str(timezone_name or "").strip()
    if name:
        try:
            zoneinfo.ZoneInfo(name)
            return _line("timezone", True, f"Timezone is {name}.")
        except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
            pass
    return _line("timezone", False, "No valid timezone is set. Set the business timezone.")


def tenant_lines(cursor: Any, *, configuration: Any, timezone_name: Any) -> list[Line]:
    """Lines (a) to (d), worked out from this tenant's own rows and the given configuration."""
    services, active = _services_line(cursor)
    return [_model_line(configuration), services, _staff_line(cursor, active),
            _timezone_line(timezone_name)]


# ----------------------------------------------------------------------------- evaluation
def evaluation_line(cursor: Any, version_id: str | None, *, studio: bool = True) -> Line:
    """Line (e): did the latest full evaluation of ``version_id`` pass the critical rule?

    ``version_id`` is the Bot Studio version (a draft, or the version being activated) that has
    bookings on. A partial re-run (suite ``rerun``) never counts, exactly as for approval."""
    if version_id is None:
        if not studio:
            return _line("evaluation", False,
                         "This business does not use Bot Studio versions yet. Create, evaluate "
                         "and activate a Bot Studio version first; bookings are then turned on "
                         "in a draft that is evaluated before it goes live.")
        return _line("evaluation", False,
                     "No draft with bookings on yet. Save this section, then evaluate the draft.")
    cursor.execute(
        "select id, outcome from public.bot_evaluations "
        " where config_version_id = %s and tenant_id = app.current_tenant_id() "
        "   and status = 'completed' and suite <> 'rerun' "
        " order by created_at desc, id desc limit 1", (str(version_id),))
    evaluation = cursor.fetchone()
    if evaluation is None:
        return _line("evaluation", False,
                     "Not evaluated yet. Evaluate the draft; the booking scenarios run when "
                     "bookings are on.")
    cursor.execute(
        "select bool_and(passed), bool_and(tested) from public.bot_evaluation_results "
        " where evaluation_id = %s and tenant_id = app.current_tenant_id() and scenario_key = %s",
        (str(evaluation[0]), CRITICAL_SCENARIO))
    row = cursor.fetchone()
    # Aggregate over every row of the scenario (one per repeat): 100% means all rows tested and
    # passed. bool_and over zero rows is NULL, which means the scenario was not in the run.
    if row is None or row[0] is None or row[1] is None:
        return _line("evaluation", False,
                     "The latest evaluation did not include the booking scenarios. Evaluate "
                     "this version again with bookings on.")
    if not row[1]:
        return _line("evaluation", False,
                     f"{CRITICAL_SCENARIO} was not tested in the latest evaluation. Evaluate again.")
    if not row[0]:
        return _line("evaluation", False,
                     f"{CRITICAL_SCENARIO} FAILED in the latest evaluation. It must pass in "
                     "every repeat (100%). Fix the configuration and evaluate again.")
    return _line("evaluation", True, f"{CRITICAL_SCENARIO} passed in the latest evaluation.")


# ----------------------------------------------------------------------------- gates
def missing_text(lines: Sequence[Line]) -> str:
    return " ".join(f"{line.label}: {line.message}" for line in lines if not line.ok)


def ensure_ready_to_enable(cursor: Any, *, configuration: Any, timezone_name: Any,
                           verb: str = "saved") -> None:
    """Raise :class:`NotReady` unless lines (a) to (d) are OK. Used when a draft is saved."""
    missing = [line for line in tenant_lines(cursor, configuration=configuration,
                                             timezone_name=timezone_name) if not line.ok]
    if missing:
        raise NotReady(f"Bookings cannot be turned on until this business is ready, so this "
                       f"change was not {verb}. Missing: " + missing_text(missing), missing)


class NotReady(Exception):
    """Bookings cannot be turned on yet; ``lines`` are the readiness lines still missing."""

    def __init__(self, message: str, lines: Sequence[Line]):
        super().__init__(message)
        self.message = message
        self.lines = list(lines)


def ensure_ready_to_activate(cursor: Any, *, version_id: str, snapshot_settings: Mapping[str, Any],
                             live_configuration: Any) -> None:
    """Gate a Studio activation (every line, a to e).

    * Lines (a) to (d) apply when the activation turns bookings on (live has them off).
    * Line (e) applies whenever the activated snapshot has bookings on.
    Turning bookings off, or any snapshot with bookings off, is never blocked."""
    configuration = snapshot_settings.get("configuration")
    if not _core.bookings_enabled(configuration):
        return
    missing: list[Line] = []
    if turns_on(live_configuration, configuration):
        missing.extend(line for line in tenant_lines(
            cursor, configuration=configuration, timezone_name=snapshot_settings.get("timezone"))
            if not line.ok)
    evaluation = evaluation_line(cursor, version_id)
    if not evaluation.ok:
        missing.append(evaluation)
    if missing:
        raise NotReady("This version turns bookings on, so it cannot be activated yet. Missing: "
                       + missing_text(missing), missing)
