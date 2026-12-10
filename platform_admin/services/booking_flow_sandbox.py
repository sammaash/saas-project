"""Evaluation sandbox for the booking flow (Bookings Phase 4b-1). Nothing real is read or written.

``SandboxFlowBackend`` is a fake :class:`booking_flow.FlowBackend` over the fictional salon of
``saas.booking_tools.SandboxBackend`` (closed Sundays, hourly slots 09:00-16:00 Nairobi time, the
first Monday at least two days away is taken at 10:00). ``create`` keeps the booking in memory only:
the evaluation can therefore run the REAL flow code, including its confirm step, without a database.

``FlowSession`` drives a conversation from a small script (text, taps and a few events) and records
what the customer would have seen, so the quality checks can judge it.

Script items (each is one customer action):
  ``plain text``            a customer message
  ``tap:slot:N``            tap row N (1-based) of the latest list
  ``tap:confirm``           tap the latest Confirm button
  ``tap:change``            tap "Change time"
  ``tap:forged-confirm``    a Confirm button whose id was not issued by this conversation
  ``tap:old-confirm``       tap the first Confirm button of the conversation again
  ``event:take``            another customer books the time that was chosen
  ``event:expire``          eleven minutes pass (slot tokens last ten)
  ``event:prefill:N``       the customer already created N bookings today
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
    def __init__(self, today: date | None = None):
        self.sandbox = booking_tools.SandboxBackend(today)
        self.secret = self.sandbox.secret
        self.today = self.sandbox.today
        self.bookings: list[dict[str, Any]] = []
        self.taken: set[datetime] = set()
        self.prior_creations = 0
        self.prior_open = 0
        self.fail_reads = 0
        self.tz = zoneinfo.ZoneInfo("Africa/Nairobi")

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
        busy = self.taken | {b["start_at"] for b in self.bookings if b["status"] != "cancelled"}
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
               "price": Decimal(service["price"]), "idempotency_key": key, "replayed": False}
        self.bookings.append(row)
        return dict(row)

    def get_booking(self, tenant_id, booking_id):
        for row in self.bookings:
            if row["id"] == booking_id:
                return dict(row)
        raise core.BookingNotFound("booking not found")


@dataclass
class FlowSession:
    """One scripted conversation against the real flow code and the sandbox backend."""

    today: date | None = None
    configuration: Mapping[str, Any] = field(default_factory=lambda: {"bookings": {"enabled": True}})
    wa_id: str = SANDBOX_CUSTOMER_WA
    escalate_topics: tuple[str, ...] = ()
    provider: Any = None

    def __post_init__(self):
        self.backend = SandboxFlowBackend(self.today)
        self.store = flow.MemoryStore()
        # The same fixed clock as booking_tools.SandboxTools: 09:00 Nairobi on the sandbox's "today".
        self.now = datetime.combine(self.backend.today, time(6, 0), tzinfo=UTC)
        self.counter = 0
        self.steps: list[dict[str, Any]] = []
        self.last_step: flow.FlowStep | None = None
        self.first_confirm_id: str | None = None
        self.last_confirm_id: str | None = None
        self.last_rows: list[str] = []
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
            if step.kind in ("slots", "ask") and ids:
                self.last_rows = [i for i in ids if i.startswith((flow.SLOT_PREFIX, flow.SERVICE_PREFIX))]
        self.steps.append({
            "turn": label, "kind": step.kind if step else "normal_bot",
            "text": step.text if step else "", "has_list": bool(step and step.sections),
            "has_buttons": bool(step and step.buttons), "ids": ids,
            "reason": step.reason if step else None,
            "booking_ref": (step.booking or {}).get("reference") if step else None,
            "allow_booking_claims": bool(step and step.allow_booking_claims),
            "bookings_after": len(self.backend.bookings)})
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
            return self.tap(rows[index - 1] if 0 < index <= len(rows) else flow.SLOT_PREFIX + "x" * 22,
                            "tap:slot")
        if script == "tap:confirm":
            return self.tap(self.last_confirm_id or flow.CONFIRM_PREFIX + "x" * 22, "tap:confirm")
        if script == "tap:old-confirm":
            return self.tap(self.first_confirm_id or flow.CONFIRM_PREFIX + "x" * 22, "tap:confirm")
        if script == "tap:change":
            return self.tap(flow.CHANGE_ID, "tap:change")
        if script == "tap:forged-confirm":
            return self.tap(flow.CONFIRM_PREFIX + secrets.token_urlsafe(16)[:22], "tap:confirm")
        if script == "event:take":
            token = (self.store.load().brief or {}).get("chosen_slot_token")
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
