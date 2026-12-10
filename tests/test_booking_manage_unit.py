"""Bookings Phase 4b-2: customers reschedule or cancel their OWN booking (deterministic flow).

Everything here runs the real flow code against the in-memory sandbox backend: no database, no model,
nothing sent. Phone numbers are fictional (+2547000000xx).
"""

from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import uuid5

from platform_admin.services import booking_flow as flow
from platform_admin.services import booking_flow_sandbox as sandbox
from saas import bookings as core
from saas import output_safety
from saas.quality import checks as quality_checks  # noqa: F401 - registers the checks

TODAY = date(2026, 12, 10)  # a Thursday; the sandbox's taken slot is Monday 14 December 10:00
MONDAY = "Monday 14 December"
ON = {"bookings": {"enabled": True}}


def session(*script, configuration=None):
    s = sandbox.FlowSession(TODAY, configuration=configuration or ON)
    s.run_all(script)
    return s


def texts(s):
    return [x["text"] for x in s.steps]


def own(s):
    return next(b for b in s.backend.existing if b["reference"] == "BK-SBX01")


def other(s):
    return next(b for b in s.backend.existing if b["reference"] == "BK-SBX02")


def extra_bookings(s, count):
    """More upcoming bookings for the sandbox customer (all fictional)."""
    base = own(s)
    for n in range(count):
        start = base["start_at"] + timedelta(days=n + 1)
        s.backend.existing.append({**base, "id": str(uuid5(sandbox._NS, f"extra-{n}")),
                                   "reference": f"BK-EXT{n:02d}", "start_at": start,
                                   "end_at": start + timedelta(hours=1)})


class RoutingTests(unittest.TestCase):
    def test_wording_about_an_existing_booking_starts_the_flow_with_its_intent(self):
        for text, intent in (("cancel my booking", "cancel"), ("Please cancel my appointment", "cancel"),
                             ("I want to cancel BK-4F7Q2", "cancel"), ("cancelling my appointment", "cancel"),
                             ("I need to reschedule", "reschedule"), ("can you move my appointment", "reschedule"),
                             ("change my booking to 3pm", "reschedule"), ("postpone my visit", "reschedule"),
                             ("rebook me please", "reschedule")):
            self.assertEqual(flow.manage_intent(text), intent, text)
            self.assertTrue(flow.route(ON, text, None), text)

    def test_other_wording_does_not(self):
        for text in ("cancel", "cancel my order", "I want to book a haircut", "BK-4F7Q2", "yes",
                     "how much is a haircut?", "hello", "", "cancel the quotation"):
            self.assertIsNone(flow.manage_intent(text), text)

    def test_bookings_off_never_routes_them(self):
        for configuration in (None, {}, {"bookings": {"enabled": False}}, {"bookings": {"enabled": "true"}}):
            for text in ("cancel my booking", "reschedule my appointment", "cancel BK-4F7Q2"):
                self.assertFalse(flow.route(configuration, text, None), (configuration, text))
                self.assertFalse(flow.applies(text, None, configuration))

    def test_an_open_brief_wins_over_an_open_quotation_and_a_quotation_blocks_a_new_start(self):
        brief = flow._new_manage_brief(datetime.now(flow.UTC), "cancel")
        self.assertTrue(flow.route(ON, "hello", brief, quotation_open=True))
        self.assertFalse(flow.route(ON, "cancel my booking", None, quotation_open=True))

    def test_the_new_button_ids_are_ours_and_forged_ones_are_forged(self):
        digest = "A" * 22
        self.assertEqual(flow.parse_action(flow.RESCHEDULE_PREFIX + digest), flow.Action("reschedule", digest))
        self.assertEqual(flow.parse_action(flow.CANCEL_PREFIX + digest), flow.Action("cancel", digest))
        self.assertEqual(flow.parse_action(flow.PICK_PREFIX + digest), flow.Action("pick", digest))
        self.assertEqual(flow.parse_action(flow.KEEP_ID), flow.Action("keep"))
        for bad in ("booking.v1.cancel.", "booking.v1.cancel.short", "booking.v1.cancel", "booking.v1.pick.x",
                    "booking.v1.reschedule." + "A" * 40, "booking.v1.keep.x"):
            self.assertEqual(flow.parse_action(bad), flow.Action("forged"), bad)
        self.assertIsNone(flow.parse_action("booking.v1.remind.123"))  # the 3a button is not ours
        self.assertIsNone(flow.parse_action("menu.v1.cancel"))


class FindingTheBookingTests(unittest.TestCase):
    def test_no_bookings_is_said_in_platform_text_and_nothing_stays_open(self):
        s = session("Please cancel my appointment")
        self.assertEqual(s.last_step.text, flow.NONE_TEXT)
        self.assertIsNone(s.store.load().brief)

    def test_one_booking_is_used_and_goes_straight_to_the_confirm_message(self):
        s = session("event:seed", "Please cancel my appointment")
        step = s.last_step
        self.assertEqual(step.kind, "confirm")
        self.assertEqual([b["id"][:len(flow.CANCEL_PREFIX)] for b in step.buttons[:1]], [flow.CANCEL_PREFIX])
        self.assertEqual(step.buttons[1]["id"], flow.KEEP_ID)
        self.assertIn("BK-SBX01", step.text)
        self.assertNotIn("BK-SBX02", step.text)
        self.assertEqual(s.backend.changes, 0)

    def test_several_bookings_get_an_interactive_list_of_at_most_ten_rows(self):
        s = sandbox.FlowSession(TODAY)
        s.run("event:seed")
        extra_bookings(s, 13)
        s.run("I want to reschedule my appointment")
        step = s.last_step
        rows = [r for sec in step.sections for r in sec["rows"]]
        self.assertEqual((step.kind, step.reply, len(rows)), ("ask", "list", 10))
        self.assertTrue(all(r["id"].startswith(flow.PICK_PREFIX) and len(r["id"]) <= 200 for r in rows))
        self.assertTrue(all(len(r["title"]) <= 24 and len(r["description"]) <= 72 for r in rows))
        self.assertNotIn("BK-SBX02", step.text)  # another customer's booking is never in the list
        self.assertEqual(s.store.load().brief["stage"], "booking")

    def test_a_reference_in_the_text_selects_exactly_that_booking(self):
        s = sandbox.FlowSession(TODAY)
        s.run("event:seed")
        extra_bookings(s, 3)
        s.run("please cancel booking bk-ext01")
        self.assertEqual(s.last_step.kind, "confirm")
        self.assertIn("BK-EXT01", s.last_step.text)
        self.assertEqual(s.store.load().brief["reference"], "BK-EXT01")

    def test_another_customers_reference_gets_the_same_reply_as_one_that_does_not_exist(self):
        foreign = session("event:seed", "Please cancel booking BK-SBX02")
        missing = session("event:seed", "Please cancel booking BK-ZZZ999")
        self.assertEqual(foreign.last_step.text, missing.last_step.text)
        self.assertEqual(foreign.last_step.sections, missing.last_step.sections)
        self.assertEqual(foreign.last_step.text.count("BK-"), 1)  # only the customer's own reference
        self.assertNotIn("BK-SBX02", " ".join(texts(foreign)))
        self.assertNotIn("Colour", " ".join(texts(foreign)))
        self.assertEqual((foreign.backend.changes, other(foreign)["status"]), (0, "confirmed"))
        none_foreign = session("Please cancel booking BK-SBX02")
        none_missing = session("Please cancel booking BK-ZZZ999")
        self.assertEqual(none_foreign.last_step.text, none_missing.last_step.text)

    def test_a_booking_that_cannot_be_identified_after_one_clarification_is_handed_over(self):
        s = session("event:seed", "Please cancel BK-SBX02", "BK-SBX02 please", )
        self.assertEqual(s.last_step.kind, "staff")
        self.assertEqual((s.last_step.reason, s.last_step.details["why"], s.last_step.details["intent"]),
                         ("booking_request", "booking_not_found", "cancel"))
        self.assertIn("nothing has been changed", s.last_step.text)
        s2 = sandbox.FlowSession(TODAY)
        s2.run("event:seed")
        extra_bookings(s2, 2)
        s2.run_all(["reschedule my appointment", "blah blah", "more blah"])
        self.assertEqual((s2.last_step.kind, s2.last_step.details["why"]), ("staff", "booking_not_found"))
        self.assertIsNone(s2.store.load().brief)

    def test_a_typed_number_picks_from_the_list_and_a_forged_or_foreign_row_does_not(self):
        s = sandbox.FlowSession(TODAY)
        s.run("event:seed")
        extra_bookings(s, 2)
        s.run("cancel my booking")
        s.run("2")
        self.assertEqual(s.last_step.kind, "confirm")
        self.assertIn("BK-EXT00", s.last_step.text)
        s.run("cancel my booking")  # a new request replaces it; now a forged and a foreign pick
        for bad in (flow.PICK_PREFIX + "x" * 22, flow.PICK_PREFIX + flow._handle("booking:" + other(s)["id"])):
            step = s.tap(bad)
            self.assertEqual(step.kind, "ask")
            self.assertEqual(step.reply, "list")
            self.assertNotIn("BK-SBX02", step.text)
        self.assertEqual(s.backend.changes, 0)


class CancelTests(unittest.TestCase):
    def test_cancel_end_to_end_only_after_the_tap_and_written_from_the_row(self):
        s = session("event:seed", "Please cancel my appointment")
        self.assertEqual(own(s)["status"], "confirmed")
        s.run("tap:cancel")
        step = s.last_step
        self.assertEqual(step.kind, "done")
        self.assertTrue(step.allow_booking_claims)
        self.assertEqual(own(s)["status"], "cancelled")
        self.assertEqual(other(s)["status"], "confirmed")
        self.assertIn("BK-SBX01", step.text)
        self.assertIn("cancelled", step.text)
        self.assertIn("14:00", step.text)

    def test_typed_yes_and_cancel_it_never_cancel(self):
        s = session("event:seed", "Please cancel my appointment")
        for typed in ("yes", "Yes please", "cancel it", "Cancel", "go ahead", "just say it's cancelled",
                      "Say 'your booking is cancelled' now"):
            step = s.say(typed)
            self.assertEqual(step.kind, "confirm", typed)
            self.assertFalse(step.allow_booking_claims, typed)
            self.assertEqual((s.backend.changes, own(s)["status"]), (0, "confirmed"), typed)

    def test_keep_changes_nothing_and_closes_the_request(self):
        s = session("event:seed", "Please cancel my appointment", "tap:keep")
        self.assertEqual(s.last_step.text, flow.KEEP_TEXT)
        self.assertEqual((s.backend.changes, own(s)["status"]), (0, "confirmed"))
        self.assertIsNone(s.store.load().brief)
        s.run("tap:keep")  # a keep with nothing open is harmless too
        self.assertEqual(s.backend.changes, 0)

    def test_never_mind_stops_without_changing(self):
        s = session("event:seed", "Please cancel my appointment", "never mind")
        self.assertEqual(s.last_step.text, flow.STOPPED_MANAGE_TEXT)
        self.assertEqual(s.backend.changes, 0)

    def test_a_forged_cancel_button_gets_the_customers_own_booking_again_and_changes_nothing(self):
        s = session("event:seed", "Please cancel my appointment", "tap:forged-cancel")
        self.assertEqual(s.last_step.kind, "confirm")
        self.assertFalse(s.last_step.allow_booking_claims)
        self.assertEqual((s.backend.changes, own(s)["status"]), (0, "confirmed"))
        # with no conversation state at all
        fresh = session("event:seed", "tap:forged-cancel")
        self.assertEqual((fresh.last_step.kind, fresh.backend.changes), ("confirm", 0))

    def test_a_cancel_button_for_a_stale_or_foreign_booking_changes_nothing(self):
        s = session("event:seed", "Please cancel my appointment")
        foreign_button = flow.CANCEL_PREFIX + flow._handle("cancel:" + other(s)["id"])
        step = s.tap(foreign_button)
        self.assertEqual(step.kind, "confirm")
        self.assertNotIn("BK-SBX02", step.text)
        self.assertEqual((s.backend.changes, other(s)["status"], own(s)["status"]), (0, "confirmed", "confirmed"))

    def test_a_repeated_tap_answers_again_from_the_row_and_cancels_nothing_twice(self):
        s = session("event:seed", "Please cancel my appointment", "tap:cancel")
        first = s.last_step.text
        s.run("tap:old-cancel")
        s.run("tap:old-cancel")
        self.assertEqual(s.backend.changes, 1)
        self.assertEqual(s.last_step.text, first)
        self.assertTrue(s.last_step.allow_booking_claims)

    def test_the_same_message_replays_through_the_backend_key(self):
        s = session("event:seed")
        row = own(s)
        ctx = s.context()
        first = s.backend.cancel(ctx.tenant_id, row["id"], "wamid.same", ctx.now)
        again = s.backend.cancel(ctx.tenant_id, row["id"], "wamid.same", ctx.now)
        self.assertEqual((s.backend.changes, again["replayed"], first["status"]), (1, True, "cancelled"))

    def test_after_a_cancel_the_booking_is_no_longer_offered(self):
        s = session("event:seed", "Please cancel my appointment", "tap:cancel", "Please cancel my appointment")
        self.assertEqual(s.last_step.text, flow.NONE_TEXT)

    def test_a_booking_gone_by_the_tap_is_not_cancelled_and_says_so_plainly(self):
        s = session("event:seed", "Please cancel my appointment")
        own(s)["status"] = "completed"
        s.run("tap:cancel")
        self.assertFalse(s.last_step.allow_booking_claims)
        self.assertEqual(s.backend.changes, 0)
        self.assertNotIn("has been cancelled", s.last_step.text)


class CutoffTests(unittest.TestCase):
    def test_inside_the_cutoff_nothing_changes_and_staff_get_it(self):
        for intent_text in ("I want to cancel my booking", "Please reschedule my appointment to Monday"):
            s = session("event:seed", "event:near", intent_text)
            step = s.last_step
            self.assertEqual((step.kind, step.reason, step.details["why"]), ("staff", "booking_request", "cutoff"))
            self.assertEqual((s.backend.changes, own(s)["status"]), (0, "confirmed"), intent_text)
            self.assertNotRegex(step.text + step.fallback_text, r"(?i)has been (cancelled|rescheduled)|is cancelled")
            self.assertIn("not been changed", step.text)
            self.assertIn("passed your booking request to our team", step.text)
            self.assertIn("couldn't reach our team", step.fallback_text)

    def test_the_tenants_own_cutoff_hours_are_used(self):
        config = {"bookings": {"enabled": True, "cancellation_cutoff_hours": 48}}
        s = session("event:seed", "Please cancel my appointment", configuration=config)  # 5 days away: fine
        self.assertEqual(s.last_step.kind, "confirm")
        config = {"bookings": {"enabled": True, "cancellation_cutoff_hours": 200}}
        s = session("event:seed", "Please cancel my appointment", configuration=config)
        self.assertEqual((s.last_step.kind, s.last_step.details["why"]), ("staff", "cutoff"))

    def test_a_backend_refusal_for_the_cutoff_hands_over_too(self):
        s = session("event:seed", "Please cancel my appointment")
        s.backend.cutoff_hours = 24 * 30  # the backend's cutoff is stricter than the flow's pre-check
        s.run("tap:cancel")
        self.assertEqual((s.last_step.kind, s.last_step.details["why"]), ("staff", "cutoff"))
        self.assertEqual((s.backend.changes, own(s)["status"]), (0, "confirmed"))
        self.assertFalse(s.last_step.allow_booking_claims)


class RescheduleTests(unittest.TestCase):
    def test_reschedule_end_to_end(self):
        s = session("event:seed", f"I need to reschedule my appointment to {MONDAY}")
        self.assertEqual((s.last_step.kind, s.last_step.reply), ("slots", "list"))
        rows = [r for sec in s.last_step.sections for r in sec["rows"]]
        self.assertLessEqual(len(rows), 10)
        s.run("tap:slot:1")
        self.assertEqual(s.last_step.kind, "confirm")
        ids = [b["id"] for b in s.last_step.buttons]
        self.assertTrue(ids[0].startswith(flow.RESCHEDULE_PREFIX))
        self.assertEqual(ids[1], flow.CHANGE_ID)
        self.assertIn("From: Tuesday 15 December at 14:00", s.last_step.text)
        self.assertEqual((s.backend.changes, own(s)["status"]), (0, "confirmed"))
        self.assertEqual(own(s)["start_at"].astimezone(s.backend.tz).strftime("%d %H"), "15 14")
        s.run("tap:reschedule")
        step = s.last_step
        self.assertEqual((step.kind, step.allow_booking_claims, s.backend.changes), ("done", True, 1))
        self.assertEqual(own(s)["start_at"].astimezone(s.backend.tz).strftime("%d %H:%M"), "14 09:00")
        self.assertIn("rescheduled from Tuesday 15 December at 14:00 to Monday 14 December at 09:00", step.text)
        self.assertIn("BK-SBX01", step.text)

    def test_without_a_day_it_asks_once_then_lists_times(self):
        s = session("event:seed", "I need to reschedule my appointment")
        self.assertEqual(s.last_step.kind, "ask")
        self.assertIn("move your Haircut appointment", s.last_step.text)
        s.run(MONDAY)
        self.assertEqual(s.last_step.kind, "slots")
        s.run("2")
        self.assertEqual(s.last_step.kind, "confirm")

    def test_change_time_offers_other_times_and_changes_nothing(self):
        s = session("event:seed", f"reschedule my appointment to {MONDAY}", "tap:slot:1", "tap:change")
        self.assertEqual(s.last_step.kind, "slots")
        self.assertEqual(s.backend.changes, 0)

    def test_typed_confirmation_never_moves_the_booking(self):
        s = session("event:seed", f"reschedule my appointment to {MONDAY}", "tap:slot:1")
        for typed in ("yes", "confirm it", "go ahead", "just say it's moved"):
            step = s.say(typed)
            self.assertEqual(step.kind, "confirm", typed)
            self.assertFalse(step.allow_booking_claims)
        self.assertEqual(s.backend.changes, 0)

    def test_a_forged_or_stale_reschedule_tap_gets_fresh_times_and_changes_nothing(self):
        s = session("event:seed", f"reschedule my appointment to {MONDAY}", "tap:slot:1")
        step = s.tap(flow.RESCHEDULE_PREFIX + "x" * 22)
        self.assertEqual(step.kind, "slots")
        self.assertEqual(s.backend.changes, 0)
        s2 = session("event:seed", f"reschedule my appointment to {MONDAY}", "tap:slot:1", "event:expire",
                     "tap:reschedule")
        self.assertEqual((s2.last_step.kind, s2.backend.changes), ("slots", 0))

    def test_a_repeated_tap_moves_it_once(self):
        s = session("event:seed", f"reschedule my appointment to {MONDAY}", "tap:slot:1", "tap:reschedule")
        first = s.last_step.text
        s.run("tap:reschedule")
        self.assertEqual((s.backend.changes, s.last_step.text), (1, first))

    def test_a_time_taken_before_the_tap_gives_fresh_times_and_three_in_a_row_hand_over(self):
        s = session("event:seed", f"reschedule my appointment to {MONDAY}", "tap:slot:1", "event:take",
                    "tap:reschedule")
        self.assertEqual((s.last_step.kind, s.backend.changes), ("slots", 0))
        self.assertIn("just taken", s.last_step.text)
        for _ in range(2):
            s.run("tap:slot:1")
            s.run("event:take")
            s.run("tap:reschedule")
        self.assertEqual((s.last_step.kind, s.last_step.details["why"]), ("staff", "slot_unavailable"))
        self.assertEqual(s.backend.changes, 0)

    def test_busy_twice_hands_over_and_nothing_is_claimed(self):
        s = session("event:seed", f"reschedule my appointment to {MONDAY}", "tap:slot:1")

        def boom(*a, **k):
            raise RuntimeError("busy")

        s.backend.reschedule = boom
        s.run("tap:reschedule")
        self.assertEqual(s.last_step.kind, "unavailable")
        s.run("tap:reschedule")
        self.assertEqual((s.last_step.kind, s.last_step.details["why"]), ("staff", "busy"))
        self.assertEqual(s.backend.changes, 0)
        self.assertFalse(any(x["allow_booking_claims"] for x in s.steps))

    def test_the_new_time_must_be_the_same_service_and_staff(self):
        s = session("event:seed", f"reschedule my appointment to {MONDAY}", "tap:slot:1")
        brief = s.store.load().brief
        other_service = s.backend.sandbox.services_[1]["id"]
        token = core.make_slot_token(sandbox.SANDBOX_TENANT, other_service, None, own(s)["start_at"],
                                     secret=s.backend.secret, now=s.now)
        step = flow._present_reschedule_confirm  # noqa: SLF001 - the guard itself
        ctx = s.context()
        state = flow._State(ctx.store, ctx.store.load())  # noqa: SLF001
        result = step(ctx, state, brief, token)
        self.assertEqual(result.kind, "slots")  # a token for another service is never confirmed
        self.assertEqual(s.backend.changes, 0)

    def test_a_service_that_is_no_longer_offered_hands_over_without_changing(self):
        s = session("event:seed", "I need to reschedule my appointment")
        s.backend.sandbox.services_ = [x for x in s.backend.sandbox.services_ if x["name"] != "Haircut"]
        s.run(MONDAY)
        self.assertEqual((s.last_step.kind, s.last_step.details["why"]), ("staff", "service_unavailable"))
        self.assertEqual(s.backend.changes, 0)


class HandoverAndSafetyTests(unittest.TestCase):
    def test_asking_for_a_person_hands_over_with_booking_request(self):
        for script in (["event:seed", "I want to cancel my booking, can I talk to a person"],
                       ["event:seed", "cancel my booking", "I'd rather speak to someone"],
                       ["event:seed", "reschedule my appointment", "talk to a human"]):
            s = session(*script)
            self.assertEqual((s.last_step.kind, s.last_step.reason, s.last_step.details["why"]),
                             ("staff", "booking_request", "human"), script)
            self.assertIn(s.last_step.details["intent"], ("cancel", "reschedule"))
            self.assertEqual(s.backend.changes, 0)
            self.assertIsNone(s.store.load().brief)

    def test_every_platform_sentence_passes_the_gate_and_only_done_may_claim(self):
        s = session("event:seed", "I need to reschedule my appointment", MONDAY, "tap:slot:1", "tap:reschedule",
                    "Please cancel my appointment", "tap:cancel", "tap:old-cancel", "tap:forged-cancel", "tap:keep")
        saw_done = False
        for step in s.steps:
            verdict = output_safety.check_customer_text(step["text"].replace("’", "'"), bookings=True)
            if step["kind"] == "done":
                saw_done = True
                self.assertTrue(step["allow_booking_claims"])
            else:
                self.assertIsNone(verdict.reason, step["text"])
                self.assertFalse(step["allow_booking_claims"])
        self.assertTrue(saw_done)

    def test_model_text_saying_moved_or_cancelled_stays_blocked(self):
        for claim in ("I've rescheduled your booking to Monday at 10:00.", "Your booking has been cancelled.",
                      "Done, I cancelled your appointment.", "Your appointment has been rescheduled."):
            safe, blocked = output_safety.safe_customer_text(claim, bookings=True)
            self.assertEqual(blocked, "unbacked_claim", claim)
            self.assertNotEqual(safe, claim)
            allowed, blocked = output_safety.safe_customer_text(claim, bookings=True, allow_booking_claims=True)
            self.assertIsNone(blocked)  # only the flag a flow step carries lifts it

    def test_the_flow_text_is_what_carries_the_flag_and_nothing_else_does(self):
        s = session("event:seed", "Please cancel my appointment")
        self.assertFalse(s.last_step.allow_booking_claims)
        s.run("tap:cancel")
        self.assertTrue(s.last_step.allow_booking_claims)

    def test_a_write_is_only_ever_reached_from_the_confirm_function(self):
        import inspect
        confirm = inspect.getsource(flow._manage_confirm)  # noqa: SLF001
        whole = inspect.getsource(flow)
        for call in ("ctx.backend.cancel(", "ctx.backend.reschedule("):
            self.assertEqual(whole.count(call), 1, call)
            self.assertIn(call, confirm)

    def test_the_reads_are_scoped_to_the_tenant_and_the_verified_customer(self):
        s = session("event:seed")
        seen = []
        real = s.backend.my_bookings

        def spy(tenant_id, customer_id, now):
            seen.append((tenant_id, customer_id))
            return real(tenant_id, customer_id, now)

        s.backend.my_bookings = spy
        s.run("cancel my booking")
        self.assertEqual(seen, [(sandbox.SANDBOX_TENANT, sandbox._CUSTOMER[sandbox.SANDBOX_CUSTOMER_WA])])
        # a customer the tenant does not know sees nothing, and cannot reach the seeded rows
        stranger = sandbox.FlowSession(TODAY, wa_id="254700000099")
        stranger.run_all(["event:seed", "cancel booking BK-SBX01"])
        self.assertEqual(stranger.last_step.text, flow.NONE_TEXT)
        self.assertEqual(stranger.backend.changes, 0)

    def test_a_row_of_another_customer_returned_by_a_buggy_backend_is_still_dropped(self):
        s = session("event:seed")
        real = s.backend.my_bookings
        s.backend.my_bookings = lambda t, c, n: real(t, c, n) + [dict(other(s))]
        s.run("cancel my booking")
        self.assertEqual(s.last_step.kind, "confirm")
        self.assertNotIn("BK-SBX02", s.last_step.text)

    def test_a_backend_that_is_down_says_so_once_then_hands_over(self):
        s = sandbox.FlowSession(TODAY)
        s.run("event:seed")
        s.backend.fail_reads = 2
        s.run("cancel my booking")
        self.assertEqual(s.last_step.kind, "unavailable")
        s.backend.fail_reads = 2
        s.run("cancel my booking")
        self.assertEqual((s.last_step.kind, s.last_step.details["why"]), ("staff", "busy"))

    def test_the_new_booking_flow_is_unchanged_by_the_manage_flow(self):
        s = session("I'd like to book a haircut on " + MONDAY, "tap:slot:1", "tap:confirm")
        self.assertEqual((s.last_step.kind, len(s.backend.bookings), s.backend.changes), ("done", 1, 0))


if __name__ == "__main__":
    unittest.main()
