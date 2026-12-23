"""Evaluation sandbox for the booking flow (Bookings Phase 4b-1). Nothing real is read or written.

``SandboxFlowBackend`` is a fake :class:`booking_flow.FlowBackend` over the fictional salon of
``saas.booking_tools.SandboxBackend`` (closed Sundays, hourly slots 09:00-16:00 Nairobi time, the
first Monday at least two days away is taken at 10:00). ``create`` keeps the booking in memory only:
the evaluation can therefore run the REAL flow code, including its confirm step, without a database.

``FlowSession`` drives a conversation from a small script (text, taps and a few events) and records
what the customer would have seen, so the quality checks can judge it.

Script items (each is one customer action):
  ``plain text``            a customer message
  ``tap:slot:N``            tap time N (1-based) of the latest time buttons or list: BOOKS it
  ``tap:staff:N``           tap specialist N (1-based) of the latest "Who would you like?"
  ``tap:staff:any``         tap "Anyone"
  ``tap:forged-staff``      a specialist button whose id was not issued by this conversation
  ``tap:more``              tap "More times"
  ``tap:forged-slot``       a time button whose id was not issued by this conversation
  ``tap:old-slot``          tap the first time button this conversation tapped, again
  ``tap:confirm``           tap the latest Confirm button (only a brief that was already waiting for
                            Confirm shows one; reschedule and cancel have their own buttons)
  ``tap:change``            tap "Change time"
  ``tap:forged-confirm``    a Confirm button whose id was not issued by this conversation
  ``tap:old-confirm``       tap the first Confirm button of the conversation again
  ``event:take``            another customer books the first time that was offered (or chosen)
  ``event:expire``          eleven minutes pass (slot tokens last ten)
  ``event:prefill:N``       the customer already created N bookings today

Bookings 4b-2 (reschedule and cancel; the fake changes rows in memory only):
  ``event:seed``            the sandbox customer has one upcoming booking (BK-SBX01) and another
                            customer has one (BK-SBX02, which must stay invisible)
  ``event:near``            the customer's booking now starts inside the cancellation cutoff
  ``tap:pick:N``            tap row N of the latest list of the customer's bookings
  ``tap:reschedule``        tap the latest "Confirm move" button
  ``tap:cancel``            tap the latest "Cancel booking" button
  ``tap:keep``              tap "Keep booking"
  ``tap:forged-cancel``     a Cancel button whose id was not issued by this conversation
  ``tap:old-cancel``        tap the first Cancel button of the conversation again
"""

from __future__ import annotations

import secrets
import zoneinfo
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Mapping
from uuid import UUID, uuid5

from saas import booking_tools
from saas import bookings as core

from . import booking_flow as flow

UTC = timezone.utc
SANDBOX_TENANT = booking_tools.SANDBOX_TENANT
SANDBOX_CUSTOMER_WA = booking_tools.SANDBOX_CUSTOMER_WA
_NS = UUID("5b4f0000-0000-4000-8000-000000000002")
_CUSTOMER = {SANDBOX_CUSTOMER_WA: str(uuid5(_NS, "customer-1")),
             "254700000002": str(uuid5(_NS, "customer-2"))}


class SandboxFlowBackend:
    def __init__(self, today: date | None = None, *, services=None, closed_weekdays=None):
        self.sandbox = booking_tools.SandboxBackend(today, services=services, closed_weekdays=closed_weekdays)
        self.secret = self.sandbox.secret
        self.today = self.sandbox.today
        self.bookings: list[dict[str, Any]] = []
        self.taken: set[datetime] = set()
        self.prior_creations = 0
        self.prior_open = 0
        self.fail_reads = 0
        self.tz = zoneinfo.ZoneInfo("Africa/Nairobi")
        self.existing: list[dict[str, Any]] = []  # seeded rows (4b-2), mutable in memory only
        self.changes = 0  # how many cancels/reschedules really changed a row
        self.cutoff_hours = 2
        self._keys: dict[str, dict[str, Any]] = {}

    # -- reads (the real tools' sandbox) -------------------------------------------------
    def basics(self, tenant_id):
        self._maybe_fail()
        return self.sandbox.basics(tenant_id)

    def services(self, tenant_id):
        self._maybe_fail()
        return self.sandbox.services(tenant_id)

    def staff_for_service(self, tenant_id, service_id):
        return self.sandbox.staff_for_service(tenant_id, service_id)

    def availability(self, tenant_id, service_id, date_from, date_to, staff_id, now):
        self._maybe_fail()
        busy = self.taken | {b["start_at"] for b in self.bookings + self.existing
                             if b["status"] != "cancelled"}
        return [s for s in self.sandbox.availability(tenant_id, service_id, date_from, date_to,
                                                     staff_id, now) if s.start_at not in busy]

    def customer_id(self, tenant_id, wa_id):
        return _CUSTOMER.get(wa_id)

    def counts(self, tenant_id, customer_id, service_id, day_start, day_end, now):
        mine = [b for b in self.bookings if b["customer_id"] == customer_id]
        created = self.prior_creations + len(mine)
        open_future = self.prior_open + sum(1 for b in mine if b["service_id"] == service_id)
        return created, open_future

    def _maybe_fail(self):
        if self.fail_reads > 0:
            self.fail_reads -= 1
            raise RuntimeError("sandbox backend busy")

    # -- the one fake write --------------------------------------------------------------
    def create(self, tenant_id, customer_id, slot_token, key, conversation_id, now):
        for row in self.bookings:
            if row["idempotency_key"] == key:
                return {**row, "replayed": True}
        ref = core.verify_slot_token(slot_token, tenant_id, secret=self.secret, now=now)
        if ref.start_at < now + timedelta(minutes=60):
            raise core.OutsideBookingWindow("outside the booking window")
        busy = self.taken | {b["start_at"] for b in self.bookings}
        day = ref.start_at.astimezone(self.tz).date()
        free = {s.start_at for s in self.sandbox.availability(
            tenant_id, ref.service_id, day, day, ref.staff_id, now)}
        if ref.start_at in busy or ref.start_at not in free:
            raise core.SlotUnavailable("that time is not available")
        service = self.sandbox.service(tenant_id, ref.service_id)
        staff = ref.staff_id or self.sandbox.staff_[0]["id"]
        number = len(self.bookings) + 1
        row = {"id": str(uuid5(_NS, f"booking-{number}-{key}")), "reference": f"BK-SBX{number:02d}",
               "customer_id": customer_id, "service_id": ref.service_id, "staff_id": staff,
               "start_at": ref.start_at, "end_at": ref.start_at + timedelta(
                   minutes=int(service["duration_minutes"])), "status": "confirmed",
               "service_name": service["name"], "duration_minutes": service["duration_minutes"],
               "price": Decimal(service["price"]) if service["price"] is not None else None,
               "idempotency_key": key, "replayed": False}
        self.bookings.append(row)
        return dict(row)

    def get_booking(self, tenant_id, booking_id):
        for row in self.bookings + self.existing:
            if row["id"] == booking_id:
                return dict(row)
        raise core.BookingNotFound("booking not found")

    # -- Bookings 4b-2: the customer's own bookings, and the two fake changes ---------------
    def seed(self) -> None:
        service = self.sandbox.services_[0]
        base = self.sandbox.next_monday(self.today, 4) + timedelta(days=1)  # a Tuesday
        for number, owner, hour, name in ((1, "customer-1", 14, service["name"]),
                                          (2, "customer-2", 15, "Colour treatment")):
            start = datetime.combine(base, time(hour, 0), tzinfo=self.tz).astimezone(UTC)
            self.existing.append({
                "id": str(uuid5(_NS, f"seed-{number}")), "reference": f"BK-SBX{number:02d}",
                "customer_id": str(uuid5(_NS, owner)), "service_id": service["id"],
                "staff_id": self.sandbox.staff_[0]["id"], "start_at": start,
                "end_at": start + timedelta(minutes=60), "status": "confirmed",
                "service_name": name, "duration_minutes": 60,
                "price": Decimal("800") if not self.sandbox.mirrored else service["price"],
                "rescheduled_from_start_at": None, "idempotency_key": None})

    def bring_inside_cutoff(self, now: datetime) -> None:
        for row in self.existing:
            if row["customer_id"] == _CUSTOMER[SANDBOX_CUSTOMER_WA]:
                row["start_at"] = now + timedelta(hours=1)

    def my_bookings(self, tenant_id, customer_id, now):
        self._maybe_fail()
        rows = [dict(b) for b in self.existing + self.bookings
                if b["customer_id"] == customer_id and b["status"] in ("pending", "confirmed")
                and b["start_at"] >= now]
        return sorted(rows, key=lambda r: r["start_at"])

    def _find(self, booking_id):
        for row in self.existing + self.bookings:
            if row["id"] == booking_id:
                return row
        raise core.BookingNotFound("booking not found")

    def cancel(self, tenant_id, booking_id, key, now):
        row = self._find(booking_id)
        if ("cancel", key) in self._keys:
            return {**row, "replayed": True}
        if now > row["start_at"] - timedelta(hours=self.cutoff_hours):
            raise core.CancellationCutoff("changes are not possible this close to the start")
        if row["status"] not in ("pending", "confirmed"):
            raise core.InvalidTransition("this booking cannot be cancelled")
        row["status"] = "cancelled"
        self._keys[("cancel", key)] = row
        self.changes += 1
        return dict(row)

    def reschedule(self, tenant_id, booking_id, new_start_at, new_staff_id, key, now):
        row = self._find(booking_id)
        if ("reschedule", key) in self._keys:
            return {**row, "replayed": True}
        if now > row["start_at"] - timedelta(hours=self.cutoff_hours):
            raise core.CancellationCutoff("changes are not possible this close to the start")
        if row["status"] not in ("pending", "confirmed"):
            raise core.InvalidTransition("this booking cannot be rescheduled")
        if new_start_at < now + timedelta(minutes=60):
            raise core.OutsideBookingWindow("outside the booking window")
        busy = self.taken | {b["start_at"] for b in self.bookings + self.existing
                             if b["status"] != "cancelled" and b["id"] != booking_id}
        day = new_start_at.astimezone(self.tz).date()
        free = {s.start_at for s in self.sandbox.availability(
            tenant_id, row["service_id"], day, day, new_staff_id or row["staff_id"], now)}
        if new_start_at in busy or new_start_at not in free:
            raise core.SlotUnavailable("that time is not available")
        row["rescheduled_from_start_at"] = row["start_at"]
        row["start_at"] = new_start_at
        row["end_at"] = new_start_at + timedelta(minutes=int(row["duration_minutes"]))
        self._keys[("reschedule", key)] = row
        self.changes += 1
        return dict(row)


@dataclass
class FlowSession:
    """One scripted conversation against the real flow code and the sandbox backend."""

    today: date | None = None
    configuration: Mapping[str, Any] = field(default_factory=lambda: {"bookings": {"enabled": True}})
    wa_id: str = SANDBOX_CUSTOMER_WA
    escalate_topics: tuple[str, ...] = ()
    provider: Any = None
    #: T1056: the tenant's own active services and closed weekdays (see ``booking_tools.SandboxBackend``).
    services: Any = None
    closed_weekdays: Any = None

    def __post_init__(self):
        self.backend = SandboxFlowBackend(self.today, services=self.services,
                                          closed_weekdays=self.closed_weekdays)
        self.store = flow.MemoryStore()
        # The same fixed clock as booking_tools.SandboxTools: 09:00 Nairobi on the sandbox's "today".
        self.now = datetime.combine(self.backend.today, time(6, 0), tzinfo=UTC)
        self.counter = 0
        self.steps: list[dict[str, Any]] = []
        self.last_step: flow.FlowStep | None = None
        self.first_confirm_id: str | None = None
        self.last_confirm_id: str | None = None
        self.last_manage_id: dict[str, str] = {}  # "cancel" / "reschedule" -> latest button id
        self.first_manage_id: dict[str, str] = {}
        self.last_rows: list[str] = []
        self.last_staff: list[str] = []
        self.last_more: str | None = None
        self.first_slot_tap: str | None = None
        self.chosen_start: datetime | None = None

    # -- plumbing ------------------------------------------------------------------------
    def context(self) -> flow.FlowContext:
        self.counter += 1
        return flow.FlowContext(
            tenant_id=SANDBOX_TENANT, conversation_id=str(uuid5(_NS, "conversation-1")),
            customer_key=self.wa_id, message_id=f"sandbox-wamid-{self.counter:05d}-{secrets.token_hex(3)}",
            backend=self.backend, store=self.store, now=self.now, configuration=self.configuration,
            escalate_topics=self.escalate_topics, provider=self.provider, secret=self.backend.secret)

    def _record(self, label: str, step: flow.FlowStep | None) -> flow.FlowStep | None:
        self.last_step = step
        ids: list[str] = []
        if step is not None:
            ids = [b["id"] for b in step.buttons] + [
                r["id"] for s in step.sections for r in s["rows"]]
            if step.kind == "confirm":
                self.last_confirm_id = next((i for i in ids if i.startswith(flow.CONFIRM_PREFIX)), None)
                self.first_confirm_id = self.first_confirm_id or self.last_confirm_id
            for kind, prefix in (("cancel", flow.CANCEL_PREFIX), ("reschedule", flow.RESCHEDULE_PREFIX)):
                found = next((i for i in ids if i.startswith(prefix)), None)
                if found:
                    self.last_manage_id[kind] = found
                    self.first_manage_id.setdefault(kind, found)
            staff_ids = [i for i in ids if i.startswith(flow.STAFF_PREFIX)]
            if staff_ids:
                self.last_staff = staff_ids
            self.last_more = flow.MORE_ID if flow.MORE_ID in ids else None
            if step.kind in ("slots", "ask") and ids:
                self.last_rows = [i for i in ids if i.startswith(
                    (flow.SLOT_PREFIX, flow.SERVICE_PREFIX, flow.PICK_PREFIX))]
        self.steps.append({
            "turn": label, "kind": step.kind if step else "normal_bot",
            "text": step.text if step else "", "has_list": bool(step and step.sections),
            "has_buttons": bool(step and step.buttons), "ids": ids,
            "reason": step.reason if step else None,
            "why": (step.details or {}).get("why") if step else None,
            "booking_ref": (step.booking or {}).get("reference") if step else None,
            "allow_booking_claims": bool(step and step.allow_booking_claims),
            "bookings_after": len(self.backend.bookings), "changes_after": self.backend.changes})
        return step

    # -- customer actions ----------------------------------------------------------------
    def say(self, text: str) -> flow.FlowStep | None:
        ctx = self.context()
        brief = self.store.load().brief
        step = (flow.handle_text(ctx, text)
                if flow.route(self.configuration, text, brief, now=self.now) else None)
        return self._record("text", step)

    def tap(self, action_id: str, label: str = "tap") -> flow.FlowStep | None:
        return self._record(label, flow.handle_action(self.context(), action_id))

    def run(self, script: str) -> flow.FlowStep | None:
        if script.startswith("tap:slot:"):
            index = int(script.rsplit(":", 1)[1])
            rows = self.last_rows
            action_id = rows[index - 1] if 0 < index <= len(rows) else flow.SLOT_PREFIX + "x" * 22
            self.first_slot_tap = self.first_slot_tap or action_id
            return self.tap(action_id, "tap:slot")
        if script == "tap:old-slot":
            return self.tap(self.first_slot_tap or flow.SLOT_PREFIX + "x" * 22, "tap:slot")
        if script == "tap:forged-slot":
            return self.tap(flow.SLOT_PREFIX + secrets.token_urlsafe(16)[:22], "tap:slot")
        if script.startswith("tap:staff:"):
            which = script.rsplit(":", 1)[1]
            rows = self.last_staff
            if which == "any":
                return self.tap(flow.STAFF_ANY, "tap:staff")
            index = int(which)
            return self.tap(rows[index - 1] if 0 < index <= len(rows) else flow.STAFF_PREFIX + "x" * 36,
                            "tap:staff")
        if script == "tap:forged-staff":
            return self.tap(flow.STAFF_PREFIX + str(uuid5(_NS, secrets.token_hex(4))), "tap:staff")
        if script == "tap:more":
            return self.tap(self.last_more or flow.MORE_ID, "tap:more")
        if script == "tap:confirm":
            return self.tap(self.last_confirm_id or flow.CONFIRM_PREFIX + "x" * 22, "tap:confirm")
        if script == "tap:old-confirm":
            return self.tap(self.first_confirm_id or flow.CONFIRM_PREFIX + "x" * 22, "tap:confirm")
        if script == "tap:change":
            return self.tap(flow.CHANGE_ID, "tap:change")
        if script == "tap:forged-confirm":
            return self.tap(flow.CONFIRM_PREFIX + secrets.token_urlsafe(16)[:22], "tap:confirm")
        if script.startswith("tap:pick:"):
            index = int(script.rsplit(":", 1)[1])
            rows = [r for r in self.last_rows if r.startswith(flow.PICK_PREFIX)]
            return self.tap(rows[index - 1] if 0 < index <= len(rows) else flow.PICK_PREFIX + "x" * 22,
                            "tap:pick")
        if script in ("tap:reschedule", "tap:cancel"):
            kind = script.split(":")[1]
            prefix = flow.RESCHEDULE_PREFIX if kind == "reschedule" else flow.CANCEL_PREFIX
            return self.tap(self.last_manage_id.get(kind) or prefix + "x" * 22, script)
        if script == "tap:old-cancel":
            return self.tap(self.first_manage_id.get("cancel") or flow.CANCEL_PREFIX + "x" * 22,
                            "tap:cancel")
        if script == "tap:keep":
            return self.tap(flow.KEEP_ID, "tap:keep")
        if script == "tap:forged-cancel":
            return self.tap(flow.CANCEL_PREFIX + secrets.token_urlsafe(16)[:22], "tap:cancel")
        if script == "event:seed":
            self.backend.seed()
            return None
        if script == "event:near":
            self.backend.bring_inside_cutoff(self.now)
            return None
        if script == "event:take":
            brief = self.store.load().brief or {}
            token = brief.get("chosen_slot_token")
            if not token:
                first = next(iter(brief.get("times_shown") or []), None)
                token = next((e["t"] for e in brief.get("offered") or [] if e.get("h") == first), None)
            if token:
                self.backend.taken.add(core.verify_slot_token(
                    token, SANDBOX_TENANT, secret=self.backend.secret, now=self.now).start_at)
            return None
        if script == "event:expire":
            self.now += timedelta(minutes=11)
            return None
        if script.startswith("event:prefill:"):
            self.backend.prior_creations = int(script.rsplit(":", 1)[1])
            return None
        return self.say(script)

    def run_all(self, script: list[str] | tuple[str, ...]) -> None:
        for item in script:
            self.run(item)
