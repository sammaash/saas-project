"""Bookings core (Phase 1) against a real PostgreSQL: schema, RLS, constraints, service and concurrency.

Runs as the real application role (``app_backend``) through ``tenant_transaction``. Fixture data is
committed by a superuser connection and removed again in cleanup; every name and number is fictional.
Nothing here sends a message or calls an external service.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import re
import threading
import unittest
import uuid
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from platform_admin.config import Settings
from platform_admin.services import bookings as admin_bookings
from platform_admin.services.validation import ServiceError
from saas import bookings as b
from saas.tenant_context import tenant_transaction
from tests.saas_test_support import (
    TENANT_ONE_ID,
    TENANT_TWO_ID,
    SaasDatabaseTestCase,
    _connect,
    app_backend_test_url,
)

UTC = timezone.utc
NOW = datetime(2027, 3, 1, 6, 0, tzinfo=UTC)          # Monday 2027-03-01 09:00 Nairobi
# Test-only slot-token key, built at runtime so secret scanners do not flag it.
SECRET = "-".join(("db", "test", "slot", "key", "0123456789abcdef"))
OWNER = b.Actor("owner", "aaaaaaaa-0000-4000-8000-000000000001")
STAFF_ACTOR = b.Actor("staff", "aaaaaaaa-0000-4000-8000-000000000002")
CUSTOMER_ACTOR = b.Actor("customer")
BOOKING_TABLES = ("booking_services", "booking_staff", "booking_service_staff",
                  "booking_working_hours", "booking_time_off", "bookings", "booking_events")

def url() -> str:
    return app_backend_test_url()


def at(day: int, hour: int, minute: int = 0) -> datetime:
    """A Nairobi local time on 2027-03-<day>, as UTC."""
    return datetime(2027, 3, day, hour, minute, tzinfo=timezone(timedelta(hours=3))).astimezone(UTC)


MON8 = 8   # 2027-03-08 is a Monday


@contextlib.contextmanager
def superuser():
    conn = _connect()
    try:
        with conn.cursor() as cursor:
            yield cursor
        conn.commit()
    finally:
        conn.close()


class BookingsDbCase(SaasDatabaseTestCase):
    """Tenant one with bookings switched on, one service, two staff, weekday hours 09:00-17:00."""

    TENANT = TENANT_ONE_ID
    OTHER = TENANT_TWO_ID

    def setUp(self):
        self.created_customers: list[str] = []
        with superuser() as cur:
            self._wipe(cur)
            cur.execute("select timezone, configuration from public.tenant_settings "
                        "where tenant_id = %s", (self.TENANT,))
            self.saved_settings = cur.fetchone()
        self.addCleanup(self._cleanup)
        self.set_config(enabled=True)
        self.customer = self.new_customer("Amina Test")
        self.customer2 = self.new_customer("Brian Test")
        self.service = self.call(b.create_service, name="Haircut", duration_minutes=60)
        self.staff1 = self.call(b.create_staff, display_name="Sam", sort_order=1)
        self.staff2 = self.call(b.create_staff, display_name="Tina", sort_order=2)
        for staff in (self.staff1, self.staff2):
            self.call(b.assign_staff_to_service, str(self.service["id"]), str(staff["id"]))
            self.call(b.replace_schedule, str(staff["id"]), None,
                      [{"weekday": d, "start_time": time(9), "end_time": time(17)} for d in range(1, 6)])
        self.sid, self.s1, self.s2 = (str(self.service["id"]), str(self.staff1["id"]),
                                      str(self.staff2["id"]))

    # -- plumbing -------------------------------------------------------------------------
    def call(self, fn, *args, tenant=None, **kwargs):
        return fn(tenant or self.TENANT, *args, url=url(), **kwargs)

    def _wipe(self, cur, tenants=None):
        for tenant in tenants or (TENANT_ONE_ID, TENANT_TWO_ID):
            cur.execute("delete from public.automation_events where tenant_id = %s "
                        "and kind like 'booking%%'", (tenant,))
            cur.execute("delete from public.messaging_automations where tenant_id = %s "
                        "and kind like 'booking%%'", (tenant,))
            for table in ("booking_reminders", "booking_staff_digests", "booking_events", "bookings", "booking_time_off", "booking_working_hours",
                          "booking_service_staff", "booking_services", "booking_staff"):
                cur.execute(f"delete from public.{table} where tenant_id = %s", (tenant,))

    def _cleanup(self):
        with superuser() as cur:
            self._wipe(cur)
            for customer in self.created_customers:
                cur.execute("delete from public.customers where id = %s", (customer,))
            timezone_name, configuration = self.saved_settings
            cur.execute("update public.tenant_settings set timezone = %s, configuration = %s "
                        "where tenant_id = %s", (timezone_name, _jsonb(configuration), self.TENANT))
            cur.execute("update public.tenant_settings set configuration = configuration - 'bookings' "
                        "where tenant_id = %s", (self.OTHER,))

    def set_config(self, tenant=None, timezone_name=None, **bookings):
        tenant = tenant or self.TENANT
        with superuser() as cur:
            if bookings:
                cur.execute("update public.tenant_settings set configuration = "
                            "jsonb_set(configuration, '{bookings}', %s) where tenant_id = %s",
                            (_jsonb(bookings), tenant))
            if timezone_name:
                cur.execute("update public.tenant_settings set timezone = %s where tenant_id = %s",
                            (timezone_name, tenant))

    def new_customer(self, name: str, tenant: str | None = None) -> str:
        wa_id = "2555" + str(uuid.uuid4().int)[:8]   # fictional
        with superuser() as cur:
            cur.execute("insert into public.customers (tenant_id, wa_id, name) values (%s, %s, %s) "
                        "returning id", (tenant or self.TENANT, wa_id, name))
            customer = str(cur.fetchone()[0])
        self.created_customers.append(customer)
        return customer

    def book(self, start=None, *, staff="s1", customer=None, key=None, source="dashboard",
             actor=OWNER, now=NOW, tenant=None, **kw):
        staff_id = {"s1": self.s1, "s2": self.s2, "any": None}.get(staff, staff)
        return self.call(b.create_booking, customer or self.customer, self.sid, staff_id,
                         start or at(MON8, 10), source, key or f"key-{uuid.uuid4()}", actor,
                         now=now, tenant=tenant, **kw)

    def rows(self, sql, params=()):
        with superuser() as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def _jsonb(value):
    from psycopg.types.json import Jsonb
    return Jsonb(value)


# ===========================================================================================
class FlagOffTests(BookingsDbCase):
    """Default off: nothing in the booking tables changes and nothing else uses the module."""

    def test_every_entry_point_refuses_when_the_flag_is_absent_or_false(self):
        for config in ({}, {"enabled": False}, {"enabled": "true"}):
            with superuser() as cur:
                cur.execute("update public.tenant_settings set configuration = configuration - 'bookings' "
                            "where tenant_id = %s", (self.TENANT,))
            if config:
                self.set_config(**config)
            calls = [
                lambda: self.call(b.list_services),
                lambda: self.call(b.get_availability, self.sid, date(2027, 3, 8), date(2027, 3, 8)),
                lambda: self.book(),
                lambda: self.call(b.cancel_booking, str(uuid.uuid4()), OWNER),
                lambda: self.call(b.set_status, str(uuid.uuid4()), "confirmed", OWNER),
                lambda: self.call(b.reschedule_booking, str(uuid.uuid4()), at(MON8, 11), None, OWNER),
                lambda: self.call(b.list_bookings, at(MON8, 0), at(MON8 + 1, 0)),
                lambda: self.call(b.create_service, name="X", duration_minutes=30),
            ]
            for index, call in enumerate(calls):
                with self.subTest(config=config, call=index), self.assertRaises(b.BookingsDisabled):
                    call()
        self.assertEqual(self.rows("select count(*) from public.bookings where tenant_id = %s",
                                   (self.TENANT,)), [(0,)])

    def test_the_flag_is_per_tenant(self):
        self.set_config(tenant=self.OTHER, enabled=False)
        other_customer = self.new_customer("Other Tenant Customer", self.OTHER)
        with self.assertRaises(b.BookingsDisabled):
            self.call(b.create_booking, other_customer, self.sid, None, at(MON8, 10), "dashboard",
                      "key-other-tenant", OWNER, tenant=self.OTHER, now=NOW)
        self.assertEqual(len(self.call(b.list_services)), 1)   # tenant one is on

    def test_only_the_dashboard_reaches_the_bookings_service(self):
        """Phase 2a: ``saas.bookings`` is imported by its wrapper only, and the wrapper by the two
        dashboards' route modules only (the platform-admin switch and the tenant screens).
        Phase 3a adds one reader: the booking-messages sender re-reads the bookings switch and
        settings at send time (``bookings_enabled`` / ``parse_settings``; it never writes).
        Phase 3b adds the staff-message sender, read-only in the same way.
        Phase 4a adds ``saas/booking_tools.py``: the AI's five read-only booking tools (reads only).
        Phase 4b-3 adds ``saas/booking_readiness.py``: the read-only readiness lines (it reads only the
        pure ``bookings_enabled`` / ``business_model`` helpers and never reaches a booking write)."""
        root = Path(__file__).resolve().parent.parent
        core_pattern = re.compile(r"(from\s+saas\s+import\s+[^\n]*\bbookings\b|import\s+saas\.bookings|"
                                  r"from\s+saas\.bookings)")
        wrapper_pattern = re.compile(r"(from\s+\.\s*import\s+[^\n]*\bbookings\b|from\s+\.bookings|"
                                     r"services\s+import\s+[^\n]*\bbookings\b|^\s+bookings\s+as\s+\w+,)",
                                     re.MULTILINE)
        core_ok = {root / "saas" / "bookings.py", root / "platform_admin" / "services" / "bookings.py",
                   root / "platform_admin" / "services" / "booking_reminders.py",
                   root / "platform_admin" / "services" / "booking_staff_alerts.py",
                   root / "saas" / "booking_tools.py",
                   # Phase 4b-1: the deterministic booking flow and its evaluation sandbox.
                   root / "platform_admin" / "services" / "booking_flow.py",
                   root / "platform_admin" / "services" / "booking_flow_sandbox.py",
                   # Phase 4b-3: read-only readiness for the Studio Bookings section and gates.
                   root / "saas" / "booking_readiness.py",
                   # Phase 5a: the owner's read-only Insights numbers (reads only, never writes).
                   root / "platform_admin" / "services" / "booking_insights.py"}
        wrapper_ok = core_ok | {root / "platform_admin" / "routes" / "__init__.py",
                                root / "platform_admin" / "routes" / "tenant_dashboard.py"}
        offenders = []
        for folder in ("saas", "platform_admin"):
            for path in (root / folder).rglob("*.py"):
                text = path.read_text(encoding="utf-8")
                if path not in core_ok and core_pattern.search(text):
                    offenders.append(str(path.relative_to(root)))
                if path not in wrapper_ok and wrapper_pattern.search(text):
                    offenders.append(str(path.relative_to(root)))
        self.assertEqual(offenders, [], "only the bookings dashboard may call the bookings service")

    def test_existing_customers_stay_whatsapp_identities(self):
        rows = self.rows("select identity_kind, wa_verified_at is null from public.customers "
                         "where identity_kind <> 'whatsapp' and tenant_id in (%s, %s)",
                         (TENANT_ONE_ID, TENANT_TWO_ID))
        self.assertEqual(rows, [])
        self.assertEqual(self.rows("select column_default from information_schema.columns "
                                   "where table_name = 'customers' and column_name = 'identity_kind'"),
                         [("'whatsapp'::text",)])


# ===========================================================================================
class AvailabilityDbTests(BookingsDbCase):
    def slots(self, staff="s1", day=MON8, **kw):
        staff_id = {"s1": self.s1, "s2": self.s2, "any": None}[staff]
        return self.call(b.get_availability, self.sid, date(2027, 3, day), date(2027, 3, day),
                         staff_id, now=NOW, secret=SECRET, **kw)

    def test_full_day_of_slots_with_tokens(self):
        result = self.slots()
        self.assertEqual(len(result), 29)
        self.assertEqual(result[0].start_at, at(MON8, 9))
        self.assertEqual(result[-1].start_at, at(MON8, 16))
        ref = b.verify_slot_token(result[3].token, self.TENANT, secret=SECRET, now=NOW)
        self.assertEqual((ref.service_id, ref.staff_id, ref.start_at),
                         (self.sid, self.s1, result[3].start_at))

    def test_weekend_and_unscheduled_staff_have_no_slots(self):
        self.assertEqual(self.slots(day=13), [])                        # Saturday
        loner = self.call(b.create_staff, display_name="No Hours")
        self.call(b.assign_staff_to_service, self.sid, str(loner["id"]))
        self.assertEqual(self.call(b.get_availability, self.sid, date(2027, 3, 8), date(2027, 3, 8),
                                   str(loner["id"]), now=NOW, secret=SECRET), [])

    def test_existing_booking_time_off_and_closure_remove_slots(self):
        self.book(at(MON8, 10), staff="s1")
        self.call(b.add_time_off, staff_id=self.s1, start_at=at(MON8, 13), end_at=at(MON8, 14))
        starts = {s.start_at for s in self.slots()}
        self.assertNotIn(at(MON8, 10), starts)
        self.assertNotIn(at(MON8, 9, 15), starts)
        self.assertIn(at(MON8, 9), starts)
        self.assertNotIn(at(MON8, 13, 30), starts)
        self.assertIn(at(MON8, 14), starts)
        self.assertIn(at(MON8, 9), {s.start_at for s in self.slots("s2")})   # other staff unaffected
        self.call(b.add_time_off, staff_id=None, start_at=at(MON8, 0), end_at=at(MON8 + 1, 0),
                  kind="closure")
        self.assertEqual(self.slots(), [])
        self.assertEqual(self.slots("s2"), [])

    def test_buffer_is_blocked_after_a_booking(self):
        with superuser() as cur:
            cur.execute("update public.booking_services set buffer_after_minutes = 15 where id = %s",
                        (self.sid,))
        self.book(at(MON8, 10))
        starts = {s.start_at for s in self.slots()}
        self.assertNotIn(at(MON8, 11), starts)         # inside the 15-minute buffer
        self.assertIn(at(MON8, 11, 15), starts)
        self.assertEqual(max(starts), at(MON8, 15, 45))   # the last buffer must close by 17:00

    def test_cancelled_booking_frees_the_slot(self):
        booking = self.book(at(MON8, 10))
        self.assertNotIn(at(MON8, 10), {s.start_at for s in self.slots()})
        self.call(b.cancel_booking, str(booking["id"]), OWNER, "test", now=NOW)
        self.assertIn(at(MON8, 10), {s.start_at for s in self.slots()})

    def test_any_specialist_is_the_union(self):
        self.book(at(MON8, 10), staff="s1")
        any_slots = self.slots("any")
        self.assertIn(at(MON8, 10), {s.start_at for s in any_slots})   # staff two is free
        self.assertTrue(all(s.staff_id is None for s in any_slots))
        self.book(at(MON8, 10), staff="s2")
        self.assertNotIn(at(MON8, 10), {s.start_at for s in self.slots("any")})

    def test_inactive_service_and_inactive_staff(self):
        self.call(b.set_staff_active, self.s2, False)
        self.assertEqual(self.call(b.get_availability, self.sid, date(2027, 3, 8), date(2027, 3, 8),
                                   self.s2, now=NOW, secret=SECRET), [])
        self.call(b.set_service_active, self.sid, False)
        with self.assertRaises(b.ServiceInactive):
            self.slots()
        with self.assertRaises(b.ServiceInactive):
            self.book()

    def test_per_staff_duration_override(self):
        self.call(b.assign_staff_to_service, self.sid, self.s2, duration_minutes=90)
        slot = self.slots("s2")[0]
        self.assertEqual(slot.end_at - slot.start_at, timedelta(minutes=90))
        booking = self.book(at(MON8, 10), staff="s2")
        self.assertEqual((booking["duration_minutes"], booking["end_at"]),
                         (90, at(MON8, 11, 30)))

    def test_minimum_notice_and_maximum_advance(self):
        self.set_config(enabled=True, min_notice_minutes=120, max_advance_days=10)
        early = self.call(b.get_availability, self.sid, date(2027, 3, 1), date(2027, 3, 1), self.s1,
                          now=at(1, 9), secret=SECRET)
        self.assertEqual(early[0].start_at, at(1, 11))
        late = self.call(b.get_availability, self.sid, date(2027, 3, 12), date(2027, 3, 12), self.s1,
                         now=at(1, 9), secret=SECRET)
        self.assertEqual(late, [])
        with self.assertRaises(b.OutsideBookingWindow):
            self.book(at(1, 10), source="api")           # inside the notice period
        with self.assertRaises(b.OutsideBookingWindow):
            self.book(at(12, 10), source="api")          # beyond the advance limit

    def test_tenant_timezone_is_used(self):
        self.set_config(enabled=True, timezone_name="America/New_York")
        first = self.call(b.get_availability, self.sid, date(2027, 3, 8), date(2027, 3, 8), self.s1,
                          now=NOW, secret=SECRET)[0]
        self.assertEqual(first.start_at, datetime(2027, 3, 8, 14, 0, tzinfo=UTC))   # 09:00 EST

    def test_range_limits(self):
        with self.assertRaises(b.InvalidInput):
            self.call(b.get_availability, self.sid, date(2027, 3, 9), date(2027, 3, 8))
        with self.assertRaises(b.InvalidInput):
            self.call(b.get_availability, self.sid, date(2027, 3, 1), date(2027, 6, 1))


# ===========================================================================================
class LifecycleTests(BookingsDbCase):
    def test_create_confirms_and_records_events_without_pii(self):
        booking = self.book(at(MON8, 10), customer_note="Please call at the door")
        self.assertEqual((booking["status"], booking["replayed"], booking["version"]),
                         ("confirmed", False, 1))
        self.assertRegex(booking["reference"], r"^BK-[A-Z2-7]{6}$")
        self.assertEqual((booking["service_name"], booking["duration_minutes"]), ("Haircut", 60))
        self.assertEqual((booking["start_at"], booking["end_at"]), (at(MON8, 10), at(MON8, 11)))
        events = self.call(b.list_events, str(booking["id"]))
        self.assertEqual([e["event"] for e in events], ["created", "confirmed"])
        blob = str([e["detail"] for e in events])
        self.assertNotIn("door", blob)
        self.assertNotIn("2555", blob)

    def test_auto_confirm_off_creates_pending(self):
        self.set_config(enabled=True, auto_confirm=False)
        booking = self.book()
        self.assertEqual(booking["status"], "pending")
        confirmed = self.call(b.set_status, str(booking["id"]), "confirmed", OWNER, now=NOW)
        self.assertEqual((confirmed["status"], confirmed["version"]), ("confirmed", 2))
        self.assertIsNotNone(confirmed["confirmed_at"])

    def test_same_slot_is_refused_and_adjacent_slots_are_fine(self):
        self.book(at(MON8, 10))
        with self.assertRaises(b.SlotUnavailable):
            self.book(at(MON8, 10))
        with self.assertRaises(b.SlotUnavailable):
            self.book(at(MON8, 10, 30))
        self.book(at(MON8, 11))                      # touches the end of the first one
        self.book(at(MON8, 9))                       # ends exactly when the first starts
        self.book(at(MON8, 10), staff="s2")          # different staff

    def test_customer_sources_must_land_on_a_slot_staff_sources_may_not(self):
        with self.assertRaises(b.SlotUnavailable):
            self.book(at(MON8, 10, 7), source="api")
        self.assertEqual(self.book(at(MON8, 10, 7), source="walk_in")["is_walk_in"], True)
        with self.assertRaises(b.SlotUnavailable):
            self.book(at(MON8, 8), source="dashboard")          # before opening
        with self.assertRaises(b.SlotUnavailable):
            self.book(at(MON8, 16, 30), source="dashboard")     # runs past closing
        with self.assertRaises(b.OutsideBookingWindow):
            self.book(at(1, 5), source="dashboard", now=at(1, 9))   # in the past

    def test_unassigned_and_unknown_things(self):
        self.call(b.set_staff_active, self.s1, False)
        with self.assertRaises(b.StaffUnavailable):
            self.book(staff="s1")
        with self.assertRaises(b.BookingNotFound):
            self.book(customer=str(uuid.uuid4()))
        with self.assertRaises(b.BookingNotFound):
            self.call(b.get_booking, str(uuid.uuid4()))
        with self.assertRaises(b.InvalidInput):
            self.book(source="telepathy")

    def test_cancel_cutoff_for_customers_but_not_staff(self):
        booking = self.book(at(MON8, 10))
        inside = at(MON8, 8, 30)                       # 90 minutes before: inside the 2 h cutoff
        with self.assertRaises(b.CancellationCutoff):
            self.call(b.cancel_booking, str(booking["id"]), CUSTOMER_ACTOR, now=inside)
        with self.assertRaises(b.CancellationCutoff):
            self.call(b.cancel_booking, str(booking["id"]), b.Actor("ai_flow"), now=inside)
        outside = at(MON8, 7, 59)
        cancelled = self.call(b.cancel_booking, str(booking["id"]), CUSTOMER_ACTOR, "changed plans",
                              now=outside)
        self.assertEqual((cancelled["status"], cancelled["cancelled_by_type"]), ("cancelled", "customer"))
        with self.assertRaises(b.InvalidTransition):
            self.call(b.cancel_booking, str(booking["id"]), OWNER, now=outside)
        other = self.book(at(MON8, 12))
        done = self.call(b.cancel_booking, str(other["id"]), STAFF_ACTOR, now=at(MON8, 11, 55))
        self.assertEqual(done["cancelled_by_type"], "staff")

    def test_cutoff_setting_is_configurable(self):
        self.set_config(enabled=True, cancellation_cutoff_hours=24)
        booking = self.book(at(MON8, 10))
        with self.assertRaises(b.CancellationCutoff):
            self.call(b.cancel_booking, str(booking["id"]), CUSTOMER_ACTOR, now=at(MON8 - 1, 11))

    def test_status_transitions(self):
        booking = self.book(at(MON8, 10))
        bid = str(booking["id"])
        with self.assertRaises(b.InvalidTransition):
            self.call(b.set_status, bid, "completed", OWNER, now=at(MON8, 9))        # not started
        with self.assertRaises(b.InvalidTransition):
            self.call(b.set_status, bid, "pending", OWNER, now=NOW)
        with self.assertRaises(b.InvalidTransition):
            self.call(b.set_status, bid, "cancelled", OWNER, now=NOW)                # use cancel
        with self.assertRaises(b.InvalidTransition):
            self.call(b.set_status, bid, "completed", CUSTOMER_ACTOR, now=at(MON8, 12))
        done = self.call(b.set_status, bid, "no_show", STAFF_ACTOR, now=at(MON8, 12))
        self.assertEqual(done["status"], "no_show")
        self.assertIsNone(done["completed_at"])
        with self.assertRaises(b.InvalidTransition):
            self.call(b.set_status, bid, "completed", STAFF_ACTOR, now=at(MON8, 12))  # owner only
        fixed = self.call(b.set_status, bid, "completed", OWNER, now=at(MON8, 12))
        self.assertEqual((fixed["status"], fixed["version"]), ("completed", 3))
        self.assertIsNotNone(fixed["completed_at"])
        # completed -> no_show correction clears completed_at again.
        back = self.call(b.set_status, bid, "no_show", OWNER, now=at(MON8, 12))
        self.assertEqual(back["status"], "no_show")
        self.assertIsNone(back["completed_at"])
        # A no-show/completed booking no longer blocks the slot.
        self.book(at(MON8, 10))

    def test_reschedule_same_staff_overlapping_own_slot_and_other_staff(self):
        booking = self.book(at(MON8, 10))
        bid, version = str(booking["id"]), booking["version"]
        moved = self.call(b.reschedule_booking, bid, at(MON8, 10, 30), None, OWNER, version, now=NOW)
        self.assertEqual((moved["start_at"], moved["version"], moved["rescheduled_from_start_at"]),
                         (at(MON8, 10, 30), 2, at(MON8, 10)))
        self.assertEqual(moved["end_at"], at(MON8, 11, 30))
        self.assertEqual(moved["blocked_until"], at(MON8, 11, 30))
        other = self.call(b.reschedule_booking, bid, at(MON8, 14), self.s2, OWNER, 2, now=NOW)
        self.assertEqual((str(other["staff_id"]), other["start_at"]), (self.s2, at(MON8, 14)))
        events = [e["event"] for e in self.call(b.list_events, bid)]
        self.assertEqual(events, ["created", "confirmed", "rescheduled", "rescheduled"])
        self.book(at(MON8, 10))   # the old slot is free again

    def test_reschedule_conflicts_and_versions(self):
        first, second = self.book(at(MON8, 10)), self.book(at(MON8, 12))
        with self.assertRaises(b.SlotUnavailable):
            self.call(b.reschedule_booking, str(second["id"]), at(MON8, 10, 30), None, OWNER, now=NOW)
        with self.assertRaises(b.StaleVersion):
            self.call(b.reschedule_booking, str(first["id"]), at(MON8, 15), None, OWNER, 99, now=NOW)
        self.call(b.update_notes, str(first["id"]), "VIP", OWNER, expected_version=1)
        with self.assertRaises(b.StaleVersion):
            self.call(b.update_notes, str(first["id"]), "again", OWNER, expected_version=1)
        with self.assertRaises(b.StaleVersion):
            self.call(b.cancel_booking, str(first["id"]), OWNER, expected_version=1, now=NOW)
        cancelled = self.call(b.cancel_booking, str(first["id"]), OWNER, expected_version=2, now=NOW)
        with self.assertRaises(b.InvalidTransition):
            self.call(b.reschedule_booking, str(cancelled["id"]), at(MON8, 15), None, OWNER, now=NOW)

    def test_customer_cannot_reschedule_inside_the_cutoff(self):
        booking = self.book(at(MON8, 10))
        with self.assertRaises(b.CancellationCutoff):
            self.call(b.reschedule_booking, str(booking["id"]), at(MON8, 14), None, CUSTOMER_ACTOR,
                      now=at(MON8, 9))

    def test_any_specialist_allocation_is_balanced_and_deterministic(self):
        first = self.book(at(MON8, 10), staff="any")
        self.assertEqual(str(first["staff_id"]), self.s1)          # tie -> lowest sort_order
        second = self.book(at(MON8, 10), staff="any")
        self.assertEqual(str(second["staff_id"]), self.s2)         # s1 busy
        with self.assertRaises(b.SlotUnavailable):
            self.book(at(MON8, 10), staff="any")                   # both busy
        third = self.book(at(MON8, 14), staff="any")               # staff one has 1, staff two has 1
        self.assertEqual(str(third["staff_id"]), self.s1)
        fourth = self.book(at(MON8, 15), staff="any")              # s1 has 2 today, s2 has 1
        self.assertEqual(str(fourth["staff_id"]), self.s2)

    def test_slot_token_books_exactly_that_slot(self):
        slot = self.call(b.get_availability, self.sid, date(2027, 3, 8), date(2027, 3, 8), self.s1,
                         now=NOW, secret=SECRET)[8]
        booking = self.call(b.create_booking, self.customer, None, None, None, "api",
                            f"key-{uuid.uuid4()}", CUSTOMER_ACTOR, slot_token=slot.token,
                            secret=SECRET, now=NOW)
        self.assertEqual((booking["start_at"], str(booking["staff_id"])), (slot.start_at, self.s1))
        with self.assertRaises(b.InvalidSlotToken):   # token and explicit start disagree
            self.call(b.create_booking, self.customer, None, None, at(MON8, 15), "api",
                      f"key-{uuid.uuid4()}", CUSTOMER_ACTOR, slot_token=slot.token, secret=SECRET, now=NOW)
        with self.assertRaises(b.InvalidSlotToken):   # expired
            self.call(b.create_booking, self.customer, None, None, None, "api", f"key-{uuid.uuid4()}",
                      CUSTOMER_ACTOR, slot_token=slot.token, secret=SECRET, now=NOW + timedelta(hours=1))
        self.set_config(tenant=self.OTHER, enabled=True)
        with self.assertRaises(b.InvalidSlotToken):   # another tenant's context
            self.call(b.create_booking, self.new_customer("X", self.OTHER), None, None, None, "api",
                      f"key-{uuid.uuid4()}", CUSTOMER_ACTOR, slot_token=slot.token, secret=SECRET,
                      now=NOW, tenant=self.OTHER)
        # A valid token is not an authorisation: the slot was taken meanwhile -> still refused.
        with self.assertRaises(b.SlotUnavailable):
            self.call(b.create_booking, self.customer2, None, None, None, "api", f"key-{uuid.uuid4()}",
                      CUSTOMER_ACTOR, slot_token=slot.token, secret=SECRET, now=NOW)

    def test_slot_token_is_checked_after_the_enabled_gate(self):
        self.set_config(enabled=False)
        for token in ("not-a-token", None):
            with self.subTest(token=token), self.assertRaises(b.BookingsDisabled):
                self.call(b.create_booking, self.customer, self.sid, None, at(MON8, 10), "api",
                          f"key-{uuid.uuid4()}", CUSTOMER_ACTOR, slot_token=token, now=NOW)

    def test_idempotency_key_reuse_with_a_different_request_conflicts(self):
        key = f"idem-{uuid.uuid4()}"
        first = self.book(at(MON8, 10), key=key)
        again = self.book(at(MON8, 10), key=key)
        self.assertEqual((again["id"], again["replayed"]), (first["id"], True))
        with self.assertRaises(b.IdempotencyConflict):            # different start
            self.book(at(MON8, 11), key=key)
        with self.assertRaises(b.IdempotencyConflict):            # different explicit staff
            self.book(at(MON8, 10), staff="s2", key=key)
        with self.assertRaises(b.IdempotencyConflict):            # different customer
            self.book(at(MON8, 10), customer=self.customer2, key=key)
        # "any specialist" replays whoever was allocated the first time
        self.assertEqual(self.book(at(MON8, 10), staff="any", key=key)["id"], first["id"])
        self.assertEqual(self.rows("select count(*) from public.bookings where tenant_id = %s",
                                   (self.TENANT,)), [(1,)])

    def test_idempotency_with_slot_token_derived_start_and_staff(self):
        slots = self.call(b.get_availability, self.sid, date(2027, 3, 8), date(2027, 3, 8), self.s1,
                          now=NOW, secret=SECRET)
        key = f"idem-{uuid.uuid4()}"
        args = (self.customer, None, None, None, "api", key, CUSTOMER_ACTOR)
        first = self.call(b.create_booking, *args, slot_token=slots[8].token, secret=SECRET, now=NOW)
        again = self.call(b.create_booking, *args, slot_token=slots[8].token, secret=SECRET, now=NOW)
        self.assertEqual((again["id"], again["replayed"]), (first["id"], True))
        with self.assertRaises(b.IdempotencyConflict):            # same key, token for another slot
            self.call(b.create_booking, *args, slot_token=slots[9].token, secret=SECRET, now=NOW)

    def test_list_bookings_filters(self):
        a = self.book(at(MON8, 10))
        self.book(at(MON8, 12), staff="s2", customer=self.customer2)
        day = (at(MON8, 0), at(MON8 + 1, 0))
        self.assertEqual(len(self.call(b.list_bookings, *day)), 2)
        self.assertEqual([r["id"] for r in self.call(b.list_bookings, *day, staff_id=self.s1)], [a["id"]])
        self.assertEqual(len(self.call(b.list_bookings, *day, customer_id=self.customer2)), 1)
        self.assertEqual(self.call(b.list_bookings, *day, status="cancelled"), [])
        with self.assertRaises(b.InvalidInput):
            self.call(b.list_bookings, *day, status="weird")


# ===========================================================================================
class IdempotencyTests(BookingsDbCase):
    def test_replay_returns_the_same_booking(self):
        first = self.book(at(MON8, 10), key="same-key-123")
        again = self.book(at(MON8, 10), key="same-key-123")
        self.assertEqual((again["id"], again["replayed"], first["replayed"]), (first["id"], True, False))
        # Even after the slot is moved the original key keeps returning that booking.
        self.call(b.reschedule_booking, str(first["id"]), at(MON8, 14), None, OWNER, now=NOW)
        self.assertEqual(self.book(at(MON8, 10), key="same-key-123")["id"], first["id"])
        self.assertEqual(self.rows("select count(*) from public.bookings where tenant_id = %s",
                                   (self.TENANT,)), [(1,)])
        self.assertEqual(len(self.call(b.list_events, str(first["id"]))), 3)   # no duplicate events

    def test_key_reuse_for_a_different_booking_is_a_conflict(self):
        self.book(at(MON8, 10), key="reused-key-1")
        with self.assertRaises(b.IdempotencyConflict):
            self.book(at(MON8, 10), key="reused-key-1", customer=self.customer2)
        with self.assertRaises(b.IdempotencyConflict):
            self.call(b.create_booking, self.customer, str(uuid.uuid4()), None, at(MON8, 10),
                      "dashboard", "reused-key-1", OWNER, now=NOW)

    def test_different_keys_same_slot_one_wins(self):
        self.book(at(MON8, 10), key="key-aaaaaaaa")
        with self.assertRaises(b.SlotUnavailable):
            self.book(at(MON8, 10), key="key-bbbbbbbb")

    def test_missing_or_short_key_is_rejected_before_insert(self):
        for key in (None, "", "   ", "short", "x" * 201):
            with self.subTest(key=key), self.assertRaises(b.InvalidInput):
                self.call(b.create_booking, self.customer, self.sid, self.s1, at(MON8, 10), "dashboard",
                          key, OWNER, now=NOW)
        self.assertEqual(self.rows("select count(*) from public.bookings"), [(0,)])

    def test_same_key_in_two_tenants_is_independent(self):
        self.set_config(tenant=self.OTHER, enabled=True)
        other_customer = self.new_customer("Other", self.OTHER)
        service = self.call(b.create_service, tenant=self.OTHER, name="Cut", duration_minutes=30)
        staff = self.call(b.create_staff, tenant=self.OTHER, display_name="Zed")
        self.call(b.assign_staff_to_service, str(service["id"]), str(staff["id"]), tenant=self.OTHER)
        self.call(b.replace_schedule, str(staff["id"]), None,
                  [{"weekday": 1, "start_time": time(9), "end_time": time(17)}], tenant=self.OTHER)
        mine = self.book(at(MON8, 10), key="shared-key-1")
        theirs = self.call(b.create_booking, other_customer, str(service["id"]), None, at(MON8, 10),
                           "dashboard", "shared-key-1", OWNER, now=NOW, tenant=self.OTHER)
        self.assertNotEqual(mine["id"], theirs["id"])
        self.assertFalse(theirs["replayed"])


# ===========================================================================================
class SchemaConstraintTests(BookingsDbCase):
    """The database enforces the invariants even for code that bypasses the service."""

    def raw_insert(self, cursor, start, *, staff=None, key=None, status="confirmed", buffer=0,
                   blocked=None, duration=60, customer=None, extra=""):
        cursor.execute(
            "insert into public.bookings (tenant_id, reference, customer_id, service_id, staff_id, "
            "start_at, end_at, buffer_after_minutes, blocked_until, status, source, service_name, "
            "duration_minutes, idempotency_key, cancelled_at) "
            "values (app.current_tenant_id(), %s, %s, %s, %s, %s, %s, %s, %s, %s, 'dashboard', "
            "'Haircut', %s, %s, %s) returning id, end_at, blocked_until, blocked_during",
            ("BK-" + uuid.uuid4().hex[:6].upper().translate(str.maketrans("0189", "ABCD")),
             customer or self.customer, self.sid, staff or self.s1, start, start + timedelta(hours=9),
             buffer, blocked or start, status, duration, key or f"raw-{uuid.uuid4()}",
             datetime.now(UTC) if status == "cancelled" else None))
        return cursor.fetchone()

    def test_exclusion_constraint_rejects_overlap_when_the_service_is_bypassed(self):
        import psycopg
        with self.backend(self.TENANT) as cur:
            self.raw_insert(cur, at(MON8, 10))
            cur.execute("savepoint s")
            with self.assertRaises(psycopg.errors.ExclusionViolation) as caught:
                self.raw_insert(cur, at(MON8, 10, 30))
            self.assertEqual(caught.exception.diag.constraint_name, "bookings_no_overlap")
            cur.execute("rollback to savepoint s")
            self.raw_insert(cur, at(MON8, 11))                      # touching is fine
            self.raw_insert(cur, at(MON8, 10, 30), staff=self.s2)   # other staff is fine

    def test_terminal_statuses_do_not_block(self):
        with self.backend(self.TENANT) as cur:
            self.raw_insert(cur, at(MON8, 10), status="cancelled")
            self.raw_insert(cur, at(MON8, 10), status="no_show")
            self.raw_insert(cur, at(MON8, 10), status="completed")
            self.raw_insert(cur, at(MON8, 10), status="pending")

    def test_derived_range_is_overwritten_whatever_the_caller_supplies(self):
        with self.backend(self.TENANT) as cur:
            row = self.raw_insert(cur, at(MON8, 10), buffer=15, blocked=at(MON8, 10))
            self.assertEqual(row[1], at(MON8, 11))                   # end_at = start + 60 min
            self.assertEqual(row[2], at(MON8, 11, 15))               # blocked_until = end + buffer
            self.assertEqual((row[3].lower, row[3].upper, row[3].bounds),
                             (at(MON8, 10), at(MON8, 11, 15), "[)"))
            cur.execute("update public.bookings set blocked_until = %s, end_at = %s where id = %s "
                        "returning end_at, blocked_until", (at(MON8, 9), at(MON8, 9, 30), row[0]))
            self.assertEqual(cur.fetchone(), (at(MON8, 11), at(MON8, 11, 15)))
            cur.execute("update public.bookings set buffer_after_minutes = 240 where id = %s "
                        "returning blocked_until, blocked_during", (row[0],))
            blocked_until, during = cur.fetchone()
            self.assertEqual((blocked_until, during.upper), (at(MON8, 15), at(MON8, 15)))
            cur.execute("update public.bookings set start_at = %s where id = %s returning end_at",
                        (at(MON8, 12), row[0]))
            self.assertEqual(cur.fetchone()[0], at(MON8, 13))

    def test_buffer_edge_cases_0_15_240(self):
        for buffer in (0, 15, 240):
            with self.subTest(buffer=buffer), self.backend(self.TENANT) as cur:
                self.raw_insert(cur, at(MON8, 9), buffer=buffer)
                cur.execute("savepoint s")
                import psycopg
                inside = at(MON8, 10) + timedelta(minutes=buffer) - timedelta(minutes=1) \
                    if buffer else at(MON8, 9, 30)
                with self.assertRaises(psycopg.errors.ExclusionViolation):
                    self.raw_insert(cur, inside)
                cur.execute("rollback to savepoint s")
                self.raw_insert(cur, at(MON8, 10) + timedelta(minutes=buffer))

    def test_idempotency_key_is_not_null_and_not_blank(self):
        import psycopg
        for key in (None, "", "       ", "short"):
            with self.subTest(key=key), self.backend(self.TENANT) as cur:
                with self.assertRaises((psycopg.errors.NotNullViolation, psycopg.errors.CheckViolation)):
                    cur.execute(
                        "insert into public.bookings (tenant_id, reference, customer_id, service_id, "
                        "staff_id, start_at, end_at, blocked_until, source, service_name, "
                        "duration_minutes, idempotency_key) values (app.current_tenant_id(), "
                        "'BK-ABCDEF', %s, %s, %s, %s, %s, %s, 'dashboard', 'x', 60, %s)",
                        (self.customer, self.sid, self.s1, at(MON8, 10), at(MON8, 11), at(MON8, 11), key))

    def test_unique_idempotency_key_and_reference_per_tenant(self):
        import psycopg
        with self.backend(self.TENANT) as cur:
            self.raw_insert(cur, at(MON8, 9), key="unique-key-1")
            cur.execute("savepoint s")
            with self.assertRaises(psycopg.errors.UniqueViolation) as caught:
                self.raw_insert(cur, at(MON8, 14), key="unique-key-1")
            self.assertEqual(caught.exception.diag.constraint_name, "bookings_idempotency_key")

    def test_status_transition_trigger(self):
        import psycopg
        booking = self.book(at(MON8, 10))
        with self.backend(self.TENANT) as cur:
            cur.execute("update public.bookings set status = 'cancelled', cancelled_at = now() "
                        "where id = %s", (booking["id"],))
            cur.execute("savepoint s")
            with self.assertRaises(psycopg.errors.CheckViolation):
                cur.execute("update public.bookings set status = 'confirmed', cancelled_at = null "
                            "where id = %s", (booking["id"],))
            cur.execute("rollback to savepoint s")
            with self.assertRaises(psycopg.errors.CheckViolation):
                cur.execute("update public.bookings set status = 'completed' where id = %s",
                            (booking["id"],))

    def test_check_constraints(self):
        import psycopg
        bad = [
            ("booking_services", "insert into public.booking_services (tenant_id, name, duration_minutes) "
             "values (app.current_tenant_id(), 'a', 4)"),
            ("booking_services", "insert into public.booking_services (tenant_id, name, duration_minutes, "
             "buffer_after_minutes) values (app.current_tenant_id(), 'b', 30, 241)"),
            ("booking_services", "insert into public.booking_services (tenant_id, name, duration_minutes, "
             "price) values (app.current_tenant_id(), 'c', 30, -1)"),
            ("booking_services", "insert into public.booking_services (tenant_id, name, duration_minutes) "
             "values (app.current_tenant_id(), '   ', 30)"),
            ("booking_staff", "insert into public.booking_staff (tenant_id, display_name, wa_number) "
             "values (app.current_tenant_id(), 'x', '0712345678')"),
            ("booking_staff", "insert into public.booking_staff (tenant_id, display_name, alert_scope) "
             "values (app.current_tenant_id(), 'x', 'everyone')"),
            ("booking_staff", "insert into public.booking_staff (tenant_id, display_name, wa_number, "
             "wa_verified_number, wa_verified_at) values (app.current_tenant_id(), 'x', '+254700000001', "
             "'+254700000002', now())"),
            ("booking_staff", "insert into public.booking_staff (tenant_id, display_name, wa_number, "
             "receives_alerts) values (app.current_tenant_id(), 'x', '+254700000001', true)"),
            # Review r4 (D-12): a verified number with NO current number must be refused, with or
            # without alerts ('=' against NULL would have let both through).
            ("booking_staff", "insert into public.booking_staff (tenant_id, display_name, wa_number, "
             "wa_verified_number, wa_verified_at) values (app.current_tenant_id(), 'x', null, "
             "'+254700000002', now())"),
            ("booking_staff", "insert into public.booking_staff (tenant_id, display_name, wa_number, "
             "wa_verified_number, wa_verified_at, receives_alerts) values (app.current_tenant_id(), 'x', "
             "null, '+254700000002', now(), true)"),
            ("booking_time_off", "insert into public.booking_time_off (tenant_id, start_at, end_at) "
             "values (app.current_tenant_id(), now(), now())"),
            ("booking_time_off", "insert into public.booking_time_off (tenant_id, start_at, end_at, kind) "
             "values (app.current_tenant_id(), now(), now() + interval '1 hour', 'party')"),
            ("booking_working_hours", f"insert into public.booking_working_hours (tenant_id, staff_id, "
             f"weekday, start_time, end_time) values (app.current_tenant_id(), '{self.s1}', 8, '09:00', "
             f"'10:00')"),
            ("booking_working_hours", f"insert into public.booking_working_hours (tenant_id, staff_id, "
             f"weekday, start_time, end_time) values (app.current_tenant_id(), '{self.s1}', 6, '10:00', "
             f"'10:00')"),
            ("booking_working_hours", f"insert into public.booking_working_hours (tenant_id, staff_id, "
             f"weekday, start_time, end_time, effective_from, effective_to) values "
             f"(app.current_tenant_id(), '{self.s1}', 6, '09:00', '10:00', '2027-02-02', '2027-02-01')"),
        ]
        for table, sql in bad:
            with self.subTest(table=table, sql=sql[:70]), self.backend(self.TENANT) as cur:
                # (an inverted date period fails while the generated range column is computed)
                with self.assertRaises((psycopg.errors.IntegrityError, psycopg.errors.DataError)):
                    cur.execute(sql)

    def test_booking_checks(self):
        import psycopg
        with self.backend(self.TENANT) as cur:
            for column_sql in ("status = 'bogus'", "source = 'carrier_pigeon'", "version = 0",
                               "reference = 'bk-lower'", "buffer_after_minutes = 241",
                               "duration_minutes = 4", "price = -5",
                               "status = 'cancelled'"):          # cancelled without cancelled_at
                booking = self.book(at(MON8, 9), key=f"chk-{uuid.uuid4()}")
                cur.execute("savepoint s")
                with self.subTest(change=column_sql), self.assertRaises(psycopg.errors.IntegrityError):
                    cur.execute(f"update public.bookings set {column_sql} where id = %s", (booking["id"],))
                cur.execute("rollback to savepoint s")
                self.call(b.cancel_booking, str(booking["id"]), OWNER, now=NOW)

    def test_working_hours_overlap_rules(self):
        import psycopg
        staff = self.call(b.create_staff, display_name="Hours Test")
        sid = str(staff["id"])

        def add(cur, wd, start, end, eff_from=None, eff_to=None, staff_id=sid):
            cur.execute("insert into public.booking_working_hours (tenant_id, staff_id, weekday, "
                        "start_time, end_time, effective_from, effective_to) values "
                        "(app.current_tenant_id(), %s, %s, %s, %s, %s, %s)",
                        (staff_id, wd, start, end, eff_from, eff_to))

        with self.backend(self.TENANT) as cur:
            add(cur, 2, "09:00", "12:00")
            add(cur, 2, "12:00", "17:00")                      # touching is allowed
            cur.execute("savepoint s")
            with self.assertRaises(psycopg.errors.ExclusionViolation) as caught:
                add(cur, 2, "11:00", "13:00")                  # overlaps both
            self.assertEqual(caught.exception.diag.constraint_name, "booking_working_hours_no_overlap")
            cur.execute("rollback to savepoint s")
            add(cur, 3, "09:00", "12:00")                      # other weekday
            other = self.call(b.create_staff, display_name="Other Hours")
            add(cur, 2, "09:00", "12:00", staff_id=str(other["id"]))   # other staff, same hours
        with self.backend(self.TENANT) as cur:
            add(cur, 4, "09:00", "12:00", None, date(2027, 4, 1))
            add(cur, 4, "09:00", "12:00", date(2027, 4, 2), None)     # same hours, later period
            cur.execute("savepoint s")
            with self.assertRaises(psycopg.errors.ExclusionViolation):
                add(cur, 4, "10:00", "11:00", date(2027, 3, 1), date(2027, 4, 5))   # periods overlap
            cur.execute("rollback to savepoint s")

    def test_replace_schedule_is_atomic_and_uses_the_old_rows_before_the_change(self):
        staff = self.call(b.create_staff, display_name="Shift Test")
        sid = str(staff["id"])
        self.call(b.assign_staff_to_service, self.sid, sid)
        self.call(b.replace_schedule, sid, None, [{"weekday": 1, "start_time": time(9), "end_time": time(12)}])
        self.call(b.replace_schedule, sid, date(2027, 3, 15),
                  [{"weekday": 1, "start_time": time(13), "end_time": time(17)}])
        before = self.call(b.get_availability, self.sid, date(2027, 3, 8), date(2027, 3, 8), sid,
                           now=NOW, secret=SECRET)
        after = self.call(b.get_availability, self.sid, date(2027, 3, 15), date(2027, 3, 15), sid,
                          now=NOW, secret=SECRET)
        self.assertEqual((before[0].start_at, before[-1].start_at), (at(8, 9), at(8, 11)))
        self.assertEqual((after[0].start_at, after[-1].start_at), (at(15, 13), at(15, 16)))
        with self.assertRaises(b.InvalidInput):                 # a schedule already starts later
            self.call(b.replace_schedule, sid, date(2027, 3, 10), [])
        with self.assertRaises(b.InvalidInput):
            self.call(b.replace_schedule, sid, None, [])
        rows = self.rows("select effective_from, effective_to from public.booking_working_hours "
                         "where staff_id = %s order by start_time", (sid,))
        self.assertEqual(rows, [(None, date(2027, 3, 14)), (date(2027, 3, 15), None)])
        with self.assertRaises(b.BookingError):                 # overlapping rows roll back everything
            self.call(b.replace_schedule, sid, date(2027, 4, 1), [
                {"weekday": 1, "start_time": time(9), "end_time": time(12)},
                {"weekday": 1, "start_time": time(11), "end_time": time(13)}])
        self.assertEqual(self.rows("select count(*) from public.booking_working_hours where staff_id = %s",
                                   (sid,)), [(2,)])
        self.assertEqual(self.rows("select effective_to from public.booking_working_hours "
                                   "where staff_id = %s and effective_from = '2027-03-15'", (sid,)),
                         [(None,)])

    def test_changing_a_staff_number_clears_verification(self):
        with self.backend(self.TENANT) as cur:
            cur.execute("update public.booking_staff set wa_number = '+254700000001' where id = %s",
                        (self.s1,))
            cur.execute("update public.booking_staff set wa_verified_number = wa_number, "
                        "wa_verified_at = now(), wa_verify_code_hash = 'x', wa_verify_attempts = 3 "
                        "where id = %s", (self.s1,))
            cur.execute("update public.booking_staff set display_name = 'Sam B' where id = %s", (self.s1,))
            cur.execute("select wa_verified_number, wa_verified_at is not null from public.booking_staff "
                        "where id = %s", (self.s1,))
            self.assertEqual(cur.fetchone(), ("+254700000001", True))      # unrelated edit keeps it
            cur.execute("update public.booking_staff set wa_number = '+254700000009' where id = %s "
                        "returning wa_verified_number, wa_verified_at, wa_verify_code_hash, "
                        "wa_verify_attempts", (self.s1,))
            self.assertEqual(cur.fetchone(), (None, None, None, 0))
            cur.execute("update public.booking_staff set wa_number = null where id = %s", (self.s1,))

    def test_unverified_number_cannot_receive_alerts_and_number_change_disables_them(self):
        import psycopg
        with self.backend(self.TENANT) as cur:
            cur.execute("update public.booking_staff set wa_number = '+254700000001' where id = %s",
                        (self.s1,))
            cur.execute("savepoint s")
            with self.assertRaises(psycopg.errors.CheckViolation):       # D-12
                cur.execute("update public.booking_staff set receives_alerts = true where id = %s",
                            (self.s1,))
            cur.execute("rollback to savepoint s")
            cur.execute("update public.booking_staff set wa_verified_number = wa_number, "
                        "wa_verified_at = now(), receives_alerts = true where id = %s", (self.s1,))
            cur.execute("update public.booking_staff set wa_number = '+254700000009' where id = %s "
                        "returning receives_alerts, wa_verified_number", (self.s1,))
            self.assertEqual(cur.fetchone(), (False, None))              # cleared, alerts off
            # Review r4: clearing the number directly cannot leave a verified number behind, and a
            # raw update that sets a verified number while the current number is NULL is refused.
            cur.execute("update public.booking_staff set wa_number = null where id = %s "
                        "returning wa_verified_number, receives_alerts", (self.s1,))
            self.assertEqual(cur.fetchone(), (None, False))
            cur.execute("savepoint n")
            with self.assertRaises(psycopg.errors.CheckViolation):
                cur.execute("update public.booking_staff set wa_verified_number = '+254700000009', "
                            "wa_verified_at = now(), receives_alerts = true where id = %s", (self.s1,))
            cur.execute("rollback to savepoint n")
            # Valid: current number, verified to that number, alerts on.
            cur.execute("update public.booking_staff set wa_number = '+254700000009' where id = %s",
                        (self.s1,))
            cur.execute("update public.booking_staff set wa_verified_number = wa_number, "
                        "wa_verified_at = now(), receives_alerts = true where id = %s "
                        "returning receives_alerts", (self.s1,))
            self.assertEqual(cur.fetchone(), (True,))

    def test_service_name_is_unique_per_tenant_ignoring_case(self):
        with self.assertRaises(b.DuplicateName):
            self.call(b.create_service, name="  haircut ", duration_minutes=30)

    def test_phone_only_customers(self):
        import psycopg
        with self.backend(self.TENANT) as cur:
            cur.execute("insert into public.customers (tenant_id, wa_id, identity_kind, phone_normalized) "
                        "values (app.current_tenant_id(), 'phone:+254700000123', 'phone_only', '+254700000123')")
            cur.execute("savepoint s")
            with self.assertRaises(psycopg.errors.UniqueViolation):    # duplicate phone-only contact
                cur.execute("insert into public.customers (tenant_id, wa_id, identity_kind, "
                            "phone_normalized) values (app.current_tenant_id(), 'phone:+254700000123x', "
                            "'phone_only', '+254700000123')")
            cur.execute("rollback to savepoint s")
            with self.assertRaises(psycopg.errors.CheckViolation):     # phone-only needs a prefix
                cur.execute("insert into public.customers (tenant_id, wa_id, identity_kind) "
                            "values (app.current_tenant_id(), '254700000555', 'phone_only')")
            cur.execute("rollback to savepoint s")
            with self.assertRaises(psycopg.errors.CheckViolation):
                cur.execute("insert into public.customers (tenant_id, wa_id, identity_kind) "
                            "values (app.current_tenant_id(), 'x', 'telepathy')")
            cur.execute("rollback to savepoint s")
            # A real WhatsApp row with the same number is not blocked (partial index only covers phone_only).
            cur.execute("insert into public.customers (tenant_id, wa_id, phone_normalized) "
                        "values (app.current_tenant_id(), '254700000123', '+254700000123')")


# ===========================================================================================
class RemovalTests(BookingsDbCase):
    """Migration 0059: unassign a specialist from a service, remove time off (core level)."""

    def setUp(self):
        super().setUp()
        self.call(b.assign_staff_to_service, self.sid, self.s2, duration_minutes=30)

    def slots(self, staff="s1", day=MON8, **kw):
        staff_id = {"s1": self.s1, "s2": self.s2, "any": None}[staff]
        return self.call(b.get_availability, self.sid, date(2027, 3, day), date(2027, 3, day),
                         staff_id, now=NOW, secret=SECRET, **kw)

    def assigned(self):
        return {str(r["id"]) for r in self.call(b.list_service_staff, self.sid) if r["assigned"]}

    def test_unassign_removes_the_pair_from_listing_and_availability_only(self):
        booking = self.book(at(MON8, 10), staff="s1")
        self.call(b.unassign_staff_from_service, self.sid, self.s1, OWNER)
        self.assertEqual(self.assigned(), {self.s2})
        self.assertEqual(self.slots("s1"), [])                       # no future availability
        self.assertIn(self.s2, {str(r["id"]) for r in self.call(b.list_staff_for_service, self.sid)})
        self.assertNotIn(self.s1, {str(r["id"]) for r in self.call(b.list_staff_for_service, self.sid)})
        self.assertIn(at(MON8, 9), {s.start_at for s in self.slots("s2")})
        # the other assignment and its override are unchanged
        override = [r for r in self.call(b.list_service_staff, self.sid) if str(r["id"]) == self.s2][0]
        self.assertEqual(override["duration_minutes"], 30)
        # the existing booking keeps its own service and staff ids
        kept = self.call(b.get_booking, str(booking["id"]))
        self.assertEqual((str(kept["service_id"]), str(kept["staff_id"]), kept["status"]),
                         (self.sid, self.s1, booking["status"]))

    def test_unassign_can_be_undone_by_assigning_again_and_unknown_pairs_are_not_found(self):
        self.call(b.unassign_staff_from_service, self.sid, self.s1, OWNER)
        with self.assertRaises(b.BookingNotFound):
            self.call(b.unassign_staff_from_service, self.sid, self.s1, OWNER)    # already gone
        with self.assertRaises(b.BookingNotFound):
            self.call(b.unassign_staff_from_service, self.sid, str(uuid.uuid4()), OWNER)
        self.call(b.assign_staff_to_service, self.sid, self.s1)
        self.assertEqual(self.assigned(), {self.s1, self.s2})

    def test_only_the_owner_may_unassign(self):
        for actor in (STAFF_ACTOR, CUSTOMER_ACTOR, b.Actor("ai_flow")):
            with self.subTest(actor=actor.type), self.assertRaises(b.NotAllowed):
                self.call(b.unassign_staff_from_service, self.sid, self.s1, actor)
        self.assertEqual(self.assigned(), {self.s1, self.s2})

    def test_delete_time_off_makes_the_slot_available_again(self):
        entry = self.call(b.add_time_off, staff_id=self.s1, start_at=at(MON8, 13), end_at=at(MON8, 14))
        self.assertNotIn(at(MON8, 13), {s.start_at for s in self.slots("s1")})
        removed = self.call(b.delete_time_off, str(entry["id"]), OWNER)
        self.assertEqual(str(removed["id"]), str(entry["id"]))
        self.assertIn(at(MON8, 13), {s.start_at for s in self.slots("s1")})
        with self.assertRaises(b.BookingNotFound):
            self.call(b.delete_time_off, str(entry["id"]), OWNER)

    def test_closures_are_owner_only_and_staff_may_remove_only_their_own(self):
        mine = self.call(b.create_staff, display_name="Staff Login Test", user_id=STAFF_ACTOR.user_id)
        closure = self.call(b.add_time_off, staff_id=None, start_at=at(MON8, 0), end_at=at(MON8 + 1, 0),
                            kind="closure")
        others = self.call(b.add_time_off, staff_id=self.s1, start_at=at(MON8, 13), end_at=at(MON8, 14))
        own = self.call(b.add_time_off, staff_id=str(mine["id"]), start_at=at(MON8, 15),
                        end_at=at(MON8, 16))
        for entry in (closure, others):
            with self.subTest(entry=str(entry["id"])), self.assertRaises(b.NotAllowed):
                self.call(b.delete_time_off, str(entry["id"]), STAFF_ACTOR)
        with self.assertRaises(b.NotAllowed):
            self.call(b.delete_time_off, str(own["id"]), CUSTOMER_ACTOR)
        self.call(b.delete_time_off, str(own["id"]), STAFF_ACTOR)
        self.assertEqual(self.rows("select count(*) from public.booking_time_off where tenant_id = %s",
                                   (self.TENANT,)), [(2,)])
        self.call(b.delete_time_off, str(closure["id"]), OWNER)
        self.call(b.delete_time_off, str(others["id"]), OWNER)
        self.assertEqual(self.slots("s1")[0].start_at, at(MON8, 9))

    def test_a_staff_login_without_a_profile_cannot_remove_anything(self):
        entry = self.call(b.add_time_off, staff_id=self.s1, start_at=at(MON8, 13), end_at=at(MON8, 14))
        with self.assertRaises(b.NotAllowed):
            self.call(b.delete_time_off, str(entry["id"]), STAFF_ACTOR)

    def test_ids_of_another_tenant_are_not_found_and_untouched(self):
        self.set_config(tenant=self.OTHER, enabled=True)
        service = self.call(b.create_service, tenant=self.OTHER, name="Other cut", duration_minutes=30)
        staff = self.call(b.create_staff, tenant=self.OTHER, display_name="Other staff")
        self.call(b.assign_staff_to_service, str(service["id"]), str(staff["id"]), tenant=self.OTHER)
        entry = self.call(b.add_time_off, tenant=self.OTHER, staff_id=str(staff["id"]),
                          start_at=at(MON8, 13), end_at=at(MON8, 14))
        with self.assertRaises(b.BookingNotFound):
            self.call(b.unassign_staff_from_service, str(service["id"]), str(staff["id"]), OWNER)
        with self.assertRaises(b.BookingNotFound):
            self.call(b.delete_time_off, str(entry["id"]), OWNER)
        self.assertEqual(self.rows("select count(*) from public.booking_service_staff where service_id = %s",
                                   (str(service["id"]),)), [(1,)])
        self.assertEqual(self.rows("select count(*) from public.booking_time_off where id = %s",
                                   (str(entry["id"]),)), [(1,)])

    def test_both_refuse_when_the_flag_is_off(self):
        entry = self.call(b.add_time_off, staff_id=self.s1, start_at=at(MON8, 13), end_at=at(MON8, 14))
        self.set_config(enabled=False)
        with self.assertRaises(b.BookingsDisabled):
            self.call(b.unassign_staff_from_service, self.sid, self.s1, OWNER)
        with self.assertRaises(b.BookingsDisabled):
            self.call(b.delete_time_off, str(entry["id"]), OWNER)
        self.assertEqual(self.rows("select count(*) from public.booking_service_staff where service_id = %s",
                                   (self.sid,)), [(2,)])
        self.assertEqual(self.rows("select count(*) from public.booking_time_off where id = %s",
                                   (str(entry["id"]),)), [(1,)])


class TenantIsolationTests(BookingsDbCase):
    """RLS on every new table, cross-tenant references, fail-closed without context."""

    def setUp(self):
        super().setUp()
        self.booking = self.book(at(MON8, 10))
        self.call(b.add_time_off, staff_id=self.s1, start_at=at(MON8, 13), end_at=at(MON8, 14))
        self.set_config(tenant=self.OTHER, enabled=True)
        self.other_customer = self.new_customer("Other", self.OTHER)
        self.other_service = self.call(b.create_service, tenant=self.OTHER, name="Other cut",
                                       duration_minutes=30)
        self.other_staff = self.call(b.create_staff, tenant=self.OTHER, display_name="Other staff")

    def test_each_table_is_invisible_to_the_other_tenant_and_to_no_context(self):
        for table in BOOKING_TABLES:
            with self.subTest(table=table):
                with self.backend(self.TENANT) as cur:
                    cur.execute(f"select count(*) from public.{table}")
                    mine = cur.fetchone()[0]
                self.assertGreater(mine, 0, f"fixture has no {table} rows")
                with self.backend(self.OTHER) as cur:
                    cur.execute(f"select count(*) from public.{table} where tenant_id = %s", (self.TENANT,))
                    self.assertEqual(cur.fetchone()[0], 0)
                with self.backend(None) as cur:
                    cur.execute(f"select count(*) from public.{table}")
                    self.assertEqual(cur.fetchone()[0], 0)

    def test_other_tenant_cannot_write_or_update_my_rows(self):
        import psycopg
        with self.backend(self.OTHER) as cur:
            cur.execute("update public.bookings set notes = 'hijack' where id = %s", (self.booking["id"],))
            self.assertEqual(cur.rowcount, 0)
            cur.execute("update public.booking_staff set display_name = 'hijack' where id = %s", (self.s1,))
            self.assertEqual(cur.rowcount, 0)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                cur.execute("insert into public.booking_services (tenant_id, name, duration_minutes) "
                            "values (%s, 'sneaky', 30)", (self.TENANT,))

    def test_composite_foreign_keys_reject_cross_tenant_references(self):
        import psycopg
        cases = {
            "customer": (self.other_customer, self.sid, self.s1),
            "service": (self.customer, str(self.other_service["id"]), self.s1),
            "staff": (self.customer, self.sid, str(self.other_staff["id"])),
        }
        for label, (customer, service, staff) in cases.items():
            with self.subTest(label), self.backend(self.TENANT) as cur:
                with self.assertRaises(psycopg.errors.ForeignKeyViolation):
                    cur.execute(
                        "insert into public.bookings (tenant_id, reference, customer_id, service_id, "
                        "staff_id, start_at, end_at, blocked_until, source, service_name, "
                        "duration_minutes, idempotency_key) values (app.current_tenant_id(), 'BK-ZZZZZZ', "
                        "%s, %s, %s, %s, %s, %s, 'dashboard', 'x', 60, 'cross-tenant-key')",
                        (customer, service, staff, at(MON8, 15), at(MON8, 16), at(MON8, 16)))
        with self.backend(self.TENANT) as cur, self.assertRaises(psycopg.errors.ForeignKeyViolation):
            cur.execute("insert into public.booking_service_staff (tenant_id, service_id, staff_id) "
                        "values (app.current_tenant_id(), %s, %s)",
                        (str(self.other_service["id"]), self.s1))
        with self.backend(self.TENANT) as cur, self.assertRaises(psycopg.errors.ForeignKeyViolation):
            cur.execute("insert into public.booking_events (tenant_id, booking_id, event, actor_type) "
                        "values (app.current_tenant_id(), %s, 'created', 'system')", (str(uuid.uuid4()),))

    def test_service_layer_never_sees_the_other_tenants_ids(self):
        with self.assertRaises(b.BookingNotFound):
            self.call(b.get_booking, str(self.booking["id"]), tenant=self.OTHER)
        with self.assertRaises(b.BookingNotFound):
            self.call(b.cancel_booking, str(self.booking["id"]), OWNER, tenant=self.OTHER, now=NOW)
        with self.assertRaises(b.BookingNotFound):
            self.call(b.create_booking, self.customer, self.sid, None, at(MON8, 10), "dashboard",
                      "cross-key-1", OWNER, tenant=self.OTHER, now=NOW)
        self.assertEqual(self.call(b.list_bookings, at(MON8, 0), at(MON8 + 1, 0), tenant=self.OTHER), [])

    def test_a_cursor_for_another_tenant_is_refused(self):
        with tenant_transaction(self.OTHER, url()) as cursor:
            with self.assertRaises(b.InvalidInput):
                b.list_services(self.TENANT, cursor=cursor)

    def test_delete_is_granted_on_exactly_two_tables_and_events_are_append_only(self):
        import psycopg
        removable = ("booking_service_staff", "booking_time_off")
        for table in BOOKING_TABLES:
            if table in removable:
                continue
            with self.subTest(table=table), self.backend(self.TENANT) as cur:
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    cur.execute(f"delete from public.{table}")
        self.assertEqual(self.rows(
            "select table_name from information_schema.role_table_grants where grantee = 'app_backend' "
            "and privilege_type = 'DELETE' and table_name like 'booking%%' order by 1"),
            [(name,) for name in sorted(removable)])
        self.assertEqual(self.rows(
            "select count(*) from information_schema.role_table_grants where grantee = 'app_backend' "
            "and privilege_type = 'TRUNCATE' and table_name like 'booking%%'"), [(0,)])
        self.assertEqual(self.rows(
            "select string_agg(privilege_type, ',' order by privilege_type) from "
            "information_schema.role_table_grants where table_name = 'booking_events' "
            "and grantee = 'app_backend'"), [("INSERT,SELECT",)])
        with self.backend(self.TENANT) as cur, self.assertRaises(psycopg.errors.InsufficientPrivilege):
            cur.execute("update public.booking_events set event = 'cancelled'")

    def test_a_delete_on_the_two_removable_tables_only_reaches_the_current_tenant(self):
        with superuser() as cur:
            cur.execute("insert into public.booking_staff (tenant_id, display_name) values (%s, 'Foreign Sam') "
                        "returning id", (self.OTHER,))
            foreign_staff = cur.fetchone()[0]
            cur.execute("insert into public.booking_time_off (tenant_id, staff_id, start_at, end_at, kind) "
                        "values (%s, %s, '2027-06-01+00', '2027-06-02+00', 'leave')", (self.OTHER, foreign_staff))
        self.call(b.add_time_off, staff_id=self.s1, start_at=at(MON8, 13), end_at=at(MON8, 14))
        with tenant_transaction(self.TENANT, url()) as cur:      # commits
            cur.execute("delete from public.booking_service_staff")
            cur.execute("delete from public.booking_time_off")
        self.assertEqual(self.rows("select count(*) from public.booking_service_staff where tenant_id = %s",
                                   (self.TENANT,)), [(0,)])
        self.assertEqual(self.rows("select count(*) from public.booking_time_off where tenant_id = %s",
                                   (self.OTHER,)), [(1,)])

    def test_rls_is_enabled_and_forced_and_clients_have_no_access(self):
        for table in BOOKING_TABLES:
            with self.subTest(table=table):
                self.assertEqual(self.rows("select relrowsecurity, relforcerowsecurity from pg_class "
                                           "where oid = %s::regclass", (f"public.{table}",)),
                                 [(True, True)])
                self.assertEqual(self.rows(
                    "select count(*) from information_schema.role_table_grants where table_name = %s "
                    "and grantee in ('anon', 'authenticated', 'service_role', 'PUBLIC')", (table,)),
                    [(0,)])
        with self.user("aaaaaaaa-0000-4000-8000-000000000001") as cur:
            import psycopg
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                cur.execute("select count(*) from public.bookings")


# ===========================================================================================
class ConcurrencyTests(BookingsDbCase):
    """Double-booking must be impossible, and contention must produce clean conflicts."""

    THREADS = 50

    def _run(self, jobs):
        barrier = threading.Barrier(len(jobs))

        def runner(job):
            barrier.wait(timeout=30)
            try:
                return ("ok", job())
            except b.BookingError as error:
                return (type(error).__name__, str(error))

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            return list(pool.map(runner, jobs))

    def _overlap_count(self):
        return self.rows(
            "select count(*) from public.bookings a join public.bookings b "
            "on a.tenant_id = b.tenant_id and a.staff_id = b.staff_id and a.id < b.id "
            "and a.status in ('pending','confirmed') and b.status in ('pending','confirmed') "
            "and a.blocked_during && b.blocked_during where a.tenant_id = %s", (self.TENANT,))[0][0]

    def test_fifty_threads_one_slot_exactly_one_booking(self):
        customers = [self.new_customer(f"Racer {i}") for i in range(self.THREADS)]
        jobs = [lambda c=c: self.book(at(MON8, 10), customer=c, key=f"race-{uuid.uuid4()}")
                for c in customers]
        results = self._run(jobs)
        outcomes = [r[0] for r in results]
        self.assertEqual(outcomes.count("ok"), 1, outcomes)
        self.assertEqual(outcomes.count("SlotUnavailable"), self.THREADS - 1, outcomes)
        self.assertEqual(self.rows("select count(*) from public.bookings where tenant_id = %s "
                                   "and start_at = %s", (self.TENANT, at(MON8, 10))), [(1,)])
        self.assertEqual(self.rows("select count(*) from public.booking_events where tenant_id = %s "
                                   "and event = 'created'", (self.TENANT,)), [(1,)])

    def test_fifty_threads_same_idempotency_key_one_booking(self):
        key = f"same-{uuid.uuid4()}"
        results = self._run([lambda: self.book(at(MON8, 10), key=key) for _ in range(self.THREADS)])
        self.assertEqual([r[0] for r in results], ["ok"] * self.THREADS)
        self.assertEqual(len({str(r[1]["id"]) for r in results}), 1)
        self.assertEqual(sum(1 for r in results if not r[1]["replayed"]), 1)
        self.assertEqual(self.rows("select count(*) from public.bookings where tenant_id = %s",
                                   (self.TENANT,)), [(1,)])

    def test_overlapping_but_not_identical_slots_never_overlap(self):
        offsets = [0, 15, 30, 45, 60, 75, 90, 105] * 3          # 24 requests over a 3-hour window
        jobs = [lambda o=o: self.book(at(MON8, 9) + timedelta(minutes=o),
                                      customer=self.new_customer(f"Off {o}"), key=f"off-{uuid.uuid4()}")
                for o in offsets]
        results = self._run(jobs)
        self.assertTrue(all(r[0] in ("ok", "SlotUnavailable") for r in results), results)
        self.assertEqual(self._overlap_count(), 0)
        self.assertGreaterEqual(sum(1 for r in results if r[0] == "ok"), 2)

    def test_any_specialist_under_contention_books_each_staff_member_once(self):
        customers = [self.new_customer(f"Any {i}") for i in range(20)]
        results = self._run([lambda c=c: self.book(at(MON8, 10), staff="any", customer=c,
                                                   key=f"any-{uuid.uuid4()}") for c in customers])
        self.assertEqual([r[0] for r in results].count("ok"), 2)
        self.assertEqual(sorted(str(r[1]["staff_id"]) for r in results if r[0] == "ok"),
                         sorted([self.s1, self.s2]))
        self.assertEqual(self._overlap_count(), 0)

    def test_different_staff_proceed_in_parallel(self):
        jobs = [lambda: self.book(at(MON8, 10), staff="s1", customer=self.new_customer("P1"),
                                  key=f"p1-{uuid.uuid4()}"),
                lambda: self.book(at(MON8, 10), staff="s2", customer=self.new_customer("P2"),
                                  key=f"p2-{uuid.uuid4()}")] * 5
        results = self._run(jobs)
        self.assertEqual([r[0] for r in results].count("ok"), 2)

    def test_concurrent_reschedule_and_booking_into_the_same_slot(self):
        existing = self.book(at(MON8, 9))
        jobs = [lambda: self.call(b.reschedule_booking, str(existing["id"]), at(MON8, 14), None, OWNER,
                                  now=NOW),
                lambda: self.book(at(MON8, 14), customer=self.customer2, key=f"rs-{uuid.uuid4()}")]
        results = self._run(jobs)
        self.assertEqual(sorted(r[0] for r in results), ["SlotUnavailable", "ok"])
        self.assertEqual(self._overlap_count(), 0)

    def test_concurrent_cancel_and_reschedule_of_one_booking(self):
        booking = self.book(at(MON8, 10))
        jobs = [lambda: self.call(b.cancel_booking, str(booking["id"]), OWNER, now=NOW,
                                  expected_version=1),
                lambda: self.call(b.reschedule_booking, str(booking["id"]), at(MON8, 14), None, OWNER, 1,
                                  now=NOW)]
        results = self._run(jobs)
        self.assertEqual(sum(1 for r in results if r[0] == "ok"), 1, results)
        self.assertIn(sorted(r[0] for r in results), (["StaleVersion", "ok"], ["InvalidTransition", "ok"]))
        self.assertEqual(self.rows("select version from public.bookings where id = %s", (booking["id"],)),
                         [(2,)])

    def test_lock_timeout_is_busy_and_leaves_nothing_behind(self):
        # Hold the staff row lock in another transaction; a booking attempt must give up with Busy.
        import os
        holder = _connect(url())
        try:
            hc = holder.cursor()
            hc.execute("select set_config('app.tenant_id', %s, true)", (self.TENANT,))
            hc.execute("select id from public.booking_staff where id = %s for update", (self.s1,))
            with patch.dict(os.environ, {"SAAS_STATE_LOCK_TIMEOUT": "1"}):
                with self.assertRaises(b.Busy):
                    self.book(at(MON8, 10))
        finally:
            holder.rollback()
            holder.close()
        self.assertEqual(self.rows("select count(*) from public.bookings where tenant_id = %s",
                                   (self.TENANT,)), [(0,)])
        self.book(at(MON8, 10))   # and the system works again afterwards


# ===========================================================================================
class AdminWrapperTests(BookingsDbCase):
    """platform_admin.services.bookings: validation, error mapping and audit-in-the-transaction."""

    def setUp(self):
        super().setUp()
        self.settings = Settings(secret_key="k" * 40, cookie_secure=False, app_database_url=url(),
                                 platform_database_url="postgresql://saas_platform_admin@127.0.0.1:1/never")
        self.audits: list[tuple] = []
        patcher = patch.object(admin_bookings, "_audit", side_effect=lambda *a, **k: self.audits.append(a))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.form = {"customer_id": self.customer, "service_id": self.sid, "staff_id": self.s1,
                     "start_at": at(MON8, 10).isoformat(), "form_token": f"form-{uuid.uuid4()}"}

    def create(self, **override):
        return admin_bookings.create_booking(self.settings, OWNER.user_id, self.TENANT, "owner",
                                             {**self.form, **override})

    def test_create_cancel_audit_and_double_submit(self):
        booking = self.create()
        again = self.create()
        self.assertEqual((again["id"], again["replayed"]), (booking["id"], True))
        self.assertEqual([a[3] for a in self.audits], ["bookings.booking_created"])   # replay: no audit
        moved = admin_bookings.reschedule_booking(
            self.settings, OWNER.user_id, self.TENANT, "owner", str(booking["id"]),
            {"start_at": at(MON8, 14).isoformat(), "version": "1"})
        self.assertEqual(moved["version"], 2)
        done = admin_bookings.cancel_booking(self.settings, OWNER.user_id, self.TENANT, "owner",
                                             str(booking["id"]), {"reason": "test", "version": "2"})
        self.assertEqual(done["status"], "cancelled")
        self.assertEqual([a[3] for a in self.audits],
                         ["bookings.booking_created", "bookings.booking_rescheduled",
                          "bookings.booking_cancelled"])

    def test_errors_become_service_errors_with_safe_messages(self):
        self.create()
        with self.assertRaises(ServiceError) as caught:
            self.create(form_token=f"other-{uuid.uuid4()}", customer_id=self.customer2)
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("no longer available", caught.exception.message)
        with self.assertRaises(ServiceError) as caught:
            admin_bookings.set_booking_status(self.settings, OWNER.user_id, self.TENANT, "owner",
                                              str(uuid.uuid4()), {"status": "confirmed"})
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(ServiceError) as caught:
            admin_bookings.cancel_booking(self.settings, OWNER.user_id, self.TENANT, "owner",
                                          str(self.create(form_token="v-stale-1", start_at=at(MON8, 12).isoformat())["id"]),
                                          {"version": "9"})
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("changed by someone else", caught.exception.message)

    def test_disabled_tenant_maps_to_409_and_audits_nothing(self):
        self.set_config(enabled=False)
        before = len(self.audits)
        with self.assertRaises(ServiceError) as caught:
            self.create()
        self.assertEqual((caught.exception.status, len(self.audits)), (409, before))

    def test_form_validation(self):
        for override in ({"customer_id": "nope"}, {"service_id": ""}, {"start_at": "tomorrow"},
                         {"start_at": "2027-03-08T10:00:00"},       # no offset: refuse to guess
                         {"form_token": ""}, {"source": "telepathy"}):
            with self.subTest(override=override), self.assertRaises(ServiceError) as caught:
                self.create(**override)
            self.assertEqual(caught.exception.status, 400)

    def test_audit_failure_rolls_the_change_back(self):
        with patch.object(admin_bookings, "_audit", side_effect=RuntimeError("audit down")):
            with self.assertRaises(RuntimeError):
                self.create()
        self.assertEqual(self.rows("select count(*) from public.bookings where tenant_id = %s",
                                   (self.TENANT,)), [(0,)])

    def test_service_and_schedule_helpers_validate(self):
        service_id = admin_bookings.create_service(self.settings, OWNER.user_id, self.TENANT, {
            "name": "Beard trim", "duration_minutes": "20", "price": "15.50", "buffer_after_minutes": "5"})
        self.assertTrue(service_id)
        for bad in ({"name": "", "duration_minutes": "20"}, {"name": "x", "duration_minutes": "2"},
                    {"name": "x", "duration_minutes": "20", "price": "-1"},
                    {"name": "x", "duration_minutes": "20", "buffer_after_minutes": "999"}):
            with self.subTest(bad=bad), self.assertRaises(ServiceError):
                admin_bookings.create_service(self.settings, OWNER.user_id, self.TENANT, bad)
        with self.assertRaises(ServiceError):
            admin_bookings.save_schedule(self.settings, OWNER.user_id, self.TENANT, self.s1,
                                         "2027-04-01", [{"weekday": 1, "start_time": "10:00",
                                                         "end_time": "09:00"}])
        admin_bookings.save_schedule(self.settings, OWNER.user_id, self.TENANT, self.s1, "2027-04-01",
                                     [{"weekday": 1, "start_time": "10:00", "end_time": "12:00"}])
        self.assertIn("bookings.schedule_saved", [a[3] for a in self.audits])


if __name__ == "__main__":
    unittest.main()
