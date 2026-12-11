"""Bookings Phase 4b-2 review fix: a bare BK- reference starts the deterministic manage flow.

The platform asks (in its own text) whether to reschedule or cancel; the lookup stays scoped to the
verified customer. Fictional data only; nothing is sent or written.
"""

from __future__ import annotations

import unittest
from datetime import date

from platform_admin.services import booking_flow as flow
from platform_admin.services import booking_flow_sandbox as sandbox

TODAY = date(2026, 12, 10)
ON = {"bookings": {"enabled": True}}


def session(*script):
    s = sandbox.FlowSession(TODAY, configuration=ON)
    s.run_all(script)
    return s


class BareReferenceTests(unittest.TestCase):
    def test_a_bare_reference_routes_when_bookings_are_on_and_never_when_off(self):
        for text in ("BK-SBX01", "bk-sbx01 please", "about BK-4F7Q2"):
            self.assertTrue(flow.route(ON, text, None), text)
            self.assertIsNone(flow.manage_intent(text), text)
            for configuration in (None, {}, {"bookings": {"enabled": False}}, {"bookings": {"enabled": "true"}}):
                self.assertFalse(flow.route(configuration, text, None), (configuration, text))

    def test_the_customer_is_asked_which_action_and_nothing_changes(self):
        s = session("event:seed", "BK-SBX01")
        step = s.last_step
        self.assertEqual(step.kind, "ask")
        self.assertIn("BK-SBX01", step.text)
        self.assertIn("reschedule", step.text)
        self.assertIn("cancel", step.text)
        self.assertEqual(s.backend.changes, 0)
        self.assertEqual(s.store.load().brief["stage"], "action")

    def test_answering_cancel_goes_to_the_button_confirm_and_still_needs_the_tap(self):
        s = session("event:seed", "BK-SBX01", "cancel")
        self.assertEqual(s.last_step.kind, "confirm")
        self.assertEqual(s.last_step.buttons[0]["id"][:len(flow.CANCEL_PREFIX)], flow.CANCEL_PREFIX)
        self.assertEqual(s.backend.changes, 0)
        s.run("yes")
        self.assertEqual(s.backend.changes, 0)

    def test_answering_reschedule_asks_for_a_day(self):
        s = session("event:seed", "BK-SBX01", "reschedule")
        self.assertEqual(s.store.load().brief["intent"], "reschedule")
        self.assertEqual(s.backend.changes, 0)

    def test_another_customers_reference_gets_the_same_reply_as_a_missing_one(self):
        foreign = session("event:seed", "BK-SBX02")
        missing = session("event:seed", "BK-ZZZ999")
        self.assertEqual(foreign.last_step.text, missing.last_step.text)
        self.assertNotIn("BK-SBX02", " ".join(x["text"] for x in foreign.steps))
        self.assertEqual(foreign.backend.changes, 0)
        none_foreign = session("BK-SBX02")
        none_missing = session("BK-ZZZ999")
        self.assertEqual(none_foreign.last_step.text, none_missing.last_step.text)
        self.assertEqual(none_foreign.last_step.text, flow.NONE_TEXT)

    def test_an_unclear_answer_is_asked_once_more_then_handed_over(self):
        s = session("event:seed", "BK-SBX01", "hmm what", "blah blah")
        self.assertEqual((s.last_step.kind, s.last_step.reason, s.last_step.details["why"]),
                         ("staff", "booking_request", "booking_not_found"))
        self.assertEqual(s.backend.changes, 0)

    def test_never_mind_stops_without_changing(self):
        s = session("event:seed", "BK-SBX01", "never mind")
        self.assertEqual(s.last_step.text, flow.STOPPED_MANAGE_TEXT)
        self.assertIsNone(s.store.load().brief)

    def test_inside_the_cutoff_it_is_handed_over(self):
        s = session("event:seed", "event:near", "BK-SBX01", "cancel")
        self.assertEqual((s.last_step.kind, s.last_step.details["why"]), ("staff", "cutoff"))
        self.assertEqual(s.backend.changes, 0)

    def test_a_button_tap_on_the_action_question_changes_nothing(self):
        s = session("event:seed", "BK-SBX01")
        step = s.tap(flow.CANCEL_PREFIX + "A" * 22)
        self.assertEqual(s.backend.changes, 0)
        self.assertNotIn("has been cancelled", step.text)


if __name__ == "__main__":
    unittest.main()
