"""Bookings Phase 4b-2 against a real PostgreSQL: reschedule and cancel through the flow, the real
``reschedule_booking`` / ``cancel_booking`` and the real ``conversation_state``, as the application
role, with customer and tenant isolation.

Fixture data is committed by a superuser connection and removed again in cleanup; every phone number
is fictional (+2547000000xx). Nothing here sends a message.
"""

from __future__ import annotations

import uuid
from datetime import timedelta, timezone

from platform_admin.services import booking_flow as flow
from saas import bookings as b
from tests.test_booking_flow_db import UTC, FlowDbCase
from tests.test_bookings_db import SECRET, url

NAIROBI = timezone(timedelta(hours=3))


class ManageDbCase(FlowDbCase):
    def setUp(self):
        super().setUp()
        # Two Mondays away at 09:00 Nairobi: well outside the cutoff and inside the booking window.
        self.start = (self.monday + timedelta(days=7)).replace(hour=9, tzinfo=NAIROBI).astimezone(UTC)

    def mine(self, **kw):
        return self.book(self.start, staff="s1", customer=self.cust, key=f"mine-{uuid.uuid4().hex[:8]}",
                         now=self.now, **kw)

    def status(self, booking):
        return self.rows("select status, start_at, rescheduled_from_start_at, version from public.bookings "
                         "where id = %s", (str(booking["id"]),))[0]

    def events(self, booking, event):
        return self.rows("select actor_type, detail from public.booking_events where booking_id = %s "
                         "and event = %s", (str(booking["id"]), event))


class ListUpcomingDbTests(ManageDbCase):
    def test_only_this_customers_pending_or_confirmed_future_bookings_come_back(self):
        mine = self.mine()
        later = self.book(self.start + timedelta(days=7), staff="s1", customer=self.cust,
                          key="mine-later-0001", now=self.now)
        cancelled = self.book(self.start + timedelta(days=14), staff="s1", customer=self.cust,
                              key="mine-cancel-0001", now=self.now)
        self.call(b.cancel_booking, str(cancelled["id"]), b.Actor("owner", "aaaaaaaa-0000-4000-8000-000000000001"),
                  now=self.now)
        theirs = self.book(self.start + timedelta(hours=1), staff="s2", customer=self.customer2,
                           key="theirs-0001", now=self.now)
        got = self.call(b.list_customer_upcoming, self.cust, self.now)
        self.assertEqual([str(r["id"]) for r in got], [str(mine["id"]), str(later["id"])])
        self.assertNotIn(str(theirs["id"]), [str(r["id"]) for r in got])
        # nothing yet to come once time has passed
        self.assertEqual(self.call(b.list_customer_upcoming, self.cust, self.start + timedelta(days=30)), [])

    def test_another_tenant_sees_none_of_it_and_a_bad_id_is_refused(self):
        self.mine()
        self.set_config(tenant=self.OTHER, enabled=True)
        self.assertEqual(self.call(b.list_customer_upcoming, self.cust, self.now, tenant=self.OTHER), [])
        with self.assertRaises(b.InvalidInput):
            self.call(b.list_customer_upcoming, "not-a-uuid", self.now)


class IdempotencyDbTests(ManageDbCase):
    OWNER = b.Actor("ai_flow")

    def test_cancel_with_the_same_key_replays_and_a_new_key_is_refused(self):
        row = self.mine()
        first = self.call(b.cancel_booking, str(row["id"]), self.OWNER, now=self.now, idempotency_key="wamid.k1")
        again = self.call(b.cancel_booking, str(row["id"]), self.OWNER, now=self.now, idempotency_key="wamid.k1")
        self.assertEqual((first["status"], again["status"], again.get("replayed")), ("cancelled", "cancelled", True))
        self.assertEqual(len(self.events(row, "cancelled")), 1)
        with self.assertRaises(b.InvalidTransition):
            self.call(b.cancel_booking, str(row["id"]), self.OWNER, now=self.now, idempotency_key="wamid.k2")

    def test_reschedule_with_the_same_key_replays(self):
        row = self.mine()
        target = self.start + timedelta(days=1)
        first = self.call(b.reschedule_booking, str(row["id"]), target, None, self.OWNER, now=self.now,
                          idempotency_key="wamid.r1")
        again = self.call(b.reschedule_booking, str(row["id"]), target, None, self.OWNER, now=self.now,
                          idempotency_key="wamid.r1")
        self.assertEqual((first["start_at"], again["start_at"], again.get("replayed")), (target, target, True))
        self.assertEqual(len(self.events(row, "rescheduled")), 1)
        self.assertEqual(self.events(row, "rescheduled")[0][1]["idempotency_key"], "wamid.r1")

    def test_without_a_key_nothing_changes_for_other_callers(self):
        row = self.mine()
        self.call(b.cancel_booking, str(row["id"]), self.OWNER, now=self.now)
        self.assertEqual(self.events(row, "cancelled")[0][1].get("idempotency_key"), None)
        with self.assertRaises(b.InvalidInput):
            self.call(b.cancel_booking, str(row["id"]), self.OWNER, now=self.now, idempotency_key="x" * 201)


class CancelDbTests(ManageDbCase):
    def test_cancel_through_the_flow_changes_the_real_row_once(self):
        row = self.mine()
        confirm = self.say("Please cancel my appointment")
        self.assertEqual(confirm.kind, "confirm", confirm.text)
        self.assertIn(row["reference"], confirm.text)
        self.assertEqual(self.status(row)[0], "confirmed")           # nothing before the tap
        typed = self.say("yes, cancel it")
        self.assertEqual((typed.kind, self.status(row)[0]), ("confirm", "confirmed"))
        button = next(x["id"] for x in confirm.buttons if x["id"].startswith(flow.CANCEL_PREFIX))
        done = self.tap(button)
        self.assertEqual(done.kind, "done", done.text)
        self.assertTrue(done.allow_booking_claims)
        self.assertIn(row["reference"], done.text)
        self.assertEqual(self.status(row)[0], "cancelled")
        [(actor, detail)] = self.events(row, "cancelled")
        self.assertEqual(actor, "ai_flow")
        self.assertTrue(detail["idempotency_key"].startswith("wamid.test-"))
        for _ in range(2):  # a repeated tap answers from the row and changes nothing
            again = self.tap(button)
            self.assertEqual((again.kind, again.text), ("done", done.text))
        self.assertEqual(len(self.events(row, "cancelled")), 1)

    def test_a_forged_button_changes_nothing(self):
        row = self.mine()
        self.say("Please cancel my appointment")
        step = self.tap(flow.CANCEL_PREFIX + "Zm9yZ2VkLWZvcmdlZC1mb3I")
        self.assertEqual(step.kind, "confirm")
        self.assertEqual(self.status(row)[0], "confirmed")

    def test_inside_the_cutoff_nothing_changes_and_staff_are_asked(self):
        row = self.mine()
        close = self.start - timedelta(hours=1)
        step = self.say("I want to cancel my booking", now=close)
        self.assertEqual((step.kind, step.reason, step.details["why"]), ("staff", "booking_request", "cutoff"))
        self.assertEqual(self.status(row)[0], "confirmed")

    def test_the_backends_own_cutoff_refusal_also_hands_over(self):
        row = self.mine()
        close = self.start - timedelta(hours=1)
        self.configuration = {"bookings": {"enabled": True, "cancellation_cutoff_hours": 0}}  # flow pre-check passes
        confirm = self.say("I want to cancel my booking", now=close)
        self.assertEqual(confirm.kind, "confirm", confirm.text)
        step = self.tap(confirm.buttons[0]["id"], now=close)
        self.assertEqual((step.kind, step.details["why"]), ("staff", "cutoff"))
        self.assertEqual(self.status(row)[0], "confirmed")
        self.assertFalse(step.allow_booking_claims)

    def test_another_customers_reference_is_never_shown_changed_or_confirmed(self):
        theirs = self.book(self.start, staff="s2", customer=self.customer2, key="theirs-0002", now=self.now)
        mine = self.mine()
        foreign = self.say(f"Please cancel booking {theirs['reference']}")
        self.tap(flow.KEEP_ID)                                         # closes the request
        unknown = self.say("Please cancel booking BK-ZZZZZZ")
        self.assertEqual((foreign.text, foreign.sections), (unknown.text, unknown.sections))
        self.assertNotIn(theirs["reference"], foreign.text)
        self.assertEqual(self.status(theirs)[0], "confirmed")
        # even after the clarification, and even with the button of their booking
        second = self.say(f"cancel {theirs['reference']} now")
        self.assertEqual((second.kind, second.details["why"]), ("staff", "booking_not_found"))
        self.assertEqual((self.status(theirs)[0], self.status(mine)[0]), ("confirmed", "confirmed"))
        step = self.tap(flow.CANCEL_PREFIX + flow._handle("cancel:" + str(theirs["id"])))  # noqa: SLF001
        self.assertNotIn(theirs["reference"], step.text)
        self.assertEqual(self.status(theirs)[0], "confirmed")

    def test_another_tenants_booking_and_reference_are_invisible(self):
        self.set_config(tenant=self.OTHER, enabled=True)
        other_service = self.call(b.create_service, tenant=self.OTHER, name="Haircut", duration_minutes=60)
        other_staff = self.call(b.create_staff, tenant=self.OTHER, display_name="Other Staff")
        self.call(b.assign_staff_to_service, str(other_service["id"]), str(other_staff["id"]), tenant=self.OTHER)
        self.call(b.replace_schedule, str(other_staff["id"]), None,
                  [{"weekday": d, "start_time": __import__("datetime").time(9),
                    "end_time": __import__("datetime").time(17)} for d in range(1, 6)], tenant=self.OTHER)
        other_customer = self.new_customer("Other Tenant Customer", self.OTHER)
        foreign = self.call(b.create_booking, other_customer, str(other_service["id"]), str(other_staff["id"]),
                            self.start, "dashboard", "other-tenant-0001", b.Actor("owner", "aaaaaaaa-0000-4000-8000-000000000001"),
                            tenant=self.OTHER, now=self.now)
        step = self.say(f"Please cancel booking {foreign['reference']}")
        self.assertEqual(step.text, flow.NONE_TEXT)
        self.assertEqual(self.status(foreign)[0], "confirmed")


class RescheduleDbTests(ManageDbCase):
    def test_reschedule_through_the_flow_moves_the_real_row_once(self):
        row = self.mine()
        target_day = (self.monday + timedelta(days=1)).strftime("%Y-%m-%d")  # a Tuesday, earlier than the booking
        times = self.say(f"I need to reschedule my appointment to {target_day}")
        self.assertEqual(times.kind, "slots", times.text)
        confirm = self.tap(self.first_slot_id(times))
        self.assertEqual(confirm.kind, "confirm", confirm.text)
        self.assertEqual(self.status(row)[1], self.start)           # nothing before the tap
        button = next(x["id"] for x in confirm.buttons if x["id"].startswith(flow.RESCHEDULE_PREFIX))
        self.assertEqual(self.say("yes please").kind, "confirm")
        self.assertEqual(self.status(row)[1], self.start)
        done = self.tap(button)
        self.assertEqual(done.kind, "done", done.text)
        status, start, was, _version = self.status(row)
        self.assertNotEqual(start, self.start)
        self.assertEqual(was, self.start)
        self.assertIn(row["reference"], done.text)
        self.assertIn(f"{start.astimezone(NAIROBI):%H:%M}", done.text)
        self.assertIn(f"{self.start.astimezone(NAIROBI):%H:%M}", done.text)
        self.assertEqual(self.tap(button).text, done.text)          # repeated tap: same answer
        self.assertEqual(len(self.events(row, "rescheduled")), 1)
        self.assertEqual(self.status(row)[1], start)

    def test_a_slot_taken_before_the_tap_gives_fresh_times(self):
        row = self.mine()
        target_day = (self.monday + timedelta(days=1)).strftime("%Y-%m-%d")
        times = self.say(f"reschedule my appointment to {target_day}")
        confirm = self.tap(self.first_slot_id(times))
        token = self.brief()["chosen_slot_token"]
        ref = b.verify_slot_token(token, self.TENANT, secret=SECRET, now=self.now)
        for staff, key in (("s1", "rival-a-0001"), ("s2", "rival-b-0001")):
            self.book(ref.start_at, staff=staff, customer=self.customer2, key=key, now=self.now)
        button = next(x["id"] for x in confirm.buttons if x["id"].startswith(flow.RESCHEDULE_PREFIX))
        step = self.tap(button)
        self.assertEqual(step.kind, "slots", step.text)
        self.assertEqual(self.status(row)[1], self.start)

    def test_the_booking_of_another_customer_is_never_moved(self):
        theirs = self.book(self.start, staff="s2", customer=self.customer2, key="theirs-0003", now=self.now)
        self.mine()
        step = self.say(f"reschedule booking {theirs['reference']} to {self.when}")
        self.assertNotIn(theirs["reference"], step.text)
        self.assertEqual(self.status(theirs)[1], self.start)


class OffDbTests(ManageDbCase):
    def test_with_bookings_off_the_flow_refuses_to_route_and_the_backend_refuses_to_act(self):
        row = self.mine()
        self.assertFalse(flow.route({"bookings": {"enabled": False}}, "cancel my booking", None))
        self.set_config(enabled=False)
        with self.assertRaises(b.BookingsDisabled):
            self.call(b.list_customer_upcoming, self.cust, self.now)
        self.assertEqual(self.status(row)[0], "confirmed")
