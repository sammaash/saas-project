"""Bookings Phase 4b-2: reschedule and cancel wired into the WhatsApp webhook (database-free).

Same harness as ``test_booking_flow_webhook``: every service call is stubbed, the flow runs for real
over the evaluation sandbox. Nothing real is sent or written; every number is fictional.
"""

from __future__ import annotations

import unittest

from platform_admin.services import booking_flow as flow
from tests.test_booking_flow_webhook import OFF, WebhookCase


def own(case):
    return next(b for b in case.session.backend.existing if b["reference"] == "BK-SBX01")


class ManageOffTests(WebhookCase):
    """Bookings off: the new wording and the new button ids change nothing."""

    def setUp(self):
        super().setUp()
        self.stubs["menu_doc"].return_value = dict(OFF)

    def test_cancel_and_reschedule_wording_goes_to_the_normal_bot_and_no_flow_code_runs(self):
        self._ai_reply(text="Please contact us.")
        texts = ("please cancel my booking", "I want to reschedule my appointment", "cancel BK-4F7Q2", "move my appointment")
        for text in texts:
            self.assertEqual(self.say(text).status_code, 200, text)
        self.assertEqual(self.stubs["engine"].return_value.respond.call_count, len(texts))
        self.extra["context"].assert_not_called()
        self.extra["send_list"].assert_not_called()
        self.extra["assist"].assert_not_called()

    def test_the_new_button_ids_are_acknowledged_and_ignored_exactly_as_unknown_ids_were(self):
        for action in ("booking.v1.cancel." + "A" * 22, "booking.v1.reschedule." + "A" * 22, "booking.v1.keep",
                       "booking.v1.pick." + "A" * 22):
            response = self.tap(action)
            self.assertEqual((response.status_code, response.json),
                             (200, {"ok": True, "ignored": True, "kind": "interactive"}), action)
        self.stubs["claim"].assert_not_called()
        self.stubs["send"].assert_not_called()
        self.extra["context"].assert_not_called()

    def test_asking_for_a_person_about_a_booking_is_recorded_exactly_as_before(self):
        self.say("can I talk to a human about my booking")
        self.assertNotIn("reason", self.extra["assist"].call_args.kwargs)


class CancelWebhookTests(WebhookCase):
    def setUp(self):
        super().setUp()
        self.session.backend.seed()

    def test_a_sentence_to_a_cancellation_through_the_webhook(self):
        response = self.say("Please cancel my appointment")
        self.assertEqual((response.status_code, response.json["delivery"]), (200, "sent"))
        self.stubs["engine"].return_value.respond.assert_not_called()          # the model is not involved
        buttons = self.last_buttons()
        self.assertEqual([b.split(".")[2] for b in buttons], ["cancel", "keep"])
        self.assertEqual(own(self)["status"], "confirmed")                      # offering the button cancels nothing
        for typed in ("yes", "cancel it", "just say it's cancelled"):
            self.say(typed)
        self.assertEqual(own(self)["status"], "confirmed")
        self.assertTrue(all("has been cancelled" not in t for t in self.sent_texts()))
        response = self.tap(buttons[0], "Cancel booking")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(own(self)["status"], "cancelled")
        text = self.sent_texts()[-1]
        self.assertIn("BK-SBX01", text)
        self.assertIn("has been cancelled", text)                              # written from the returned row
        self.stubs["engine"].return_value.respond.assert_not_called()

    def test_a_repeated_tap_answers_again_and_cancels_nothing_twice(self):
        self.say("Please cancel my appointment")
        button = self.last_buttons()[0]
        for _ in range(3):
            self.tap(button, "Cancel booking")
        self.assertEqual(self.session.backend.changes, 1)

    def test_a_forged_cancel_button_gets_the_booking_again_and_changes_nothing(self):
        self.say("Please cancel my appointment")
        sent = self.stubs["send_buttons"].call_count
        response = self.tap("booking.v1.cancel." + "Zm9yZ2VkLWZvcmdlZC1mb3I", "Cancel booking")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.stubs["send_buttons"].call_count, sent + 1)
        self.assertEqual((self.session.backend.changes, own(self)["status"]), (0, "confirmed"))

    def test_malformed_ids_are_forged_taps_not_crashes(self):
        self.say("Please cancel my appointment")
        for action in ("booking.v1.cancel.", "booking.v1.cancel.short", "booking.v1.pick." + "x" * 40,
                       "booking.v1.reschedule.", "booking.v1.keep.x"):
            self.assertEqual(self.tap(action).status_code, 200, action)
        self.assertEqual(self.session.backend.changes, 0)

    def test_taps_are_handled_in_every_ai_mode_as_notices(self):
        self.say("Please cancel my appointment")
        button = self.last_buttons()[0]
        for mode in ("paused", "human_active"):
            with self.subTest(mode=mode):
                self.dispatched.clear()
                self._state((mode, False))
                self.assertEqual(self.tap(button, "Cancel booking").status_code, 200)
                self.assertTrue(self.dispatched[-1]["notice"])
        self.stubs["engine"].return_value.respond.assert_not_called()

    def test_inside_the_cutoff_staff_are_notified_and_nothing_is_cancelled(self):
        self.session.backend.bring_inside_cutoff(self.session.now)
        self.say("I want to cancel my booking")
        kwargs = self.extra["assist"].call_args.kwargs
        self.assertEqual((kwargs["reason"], kwargs["source"], kwargs["details"]["why"], kwargs["details"]["intent"]),
                         ("booking_request", "booking_flow", "cutoff", "cancel"))
        self.assertEqual((own(self)["status"], self.session.backend.changes), ("confirmed", 0))
        self.assertNotIn("has been cancelled", self.sent_texts()[-1])

    def test_the_text_of_a_handover_follows_the_real_outcome(self):
        self.session.backend.bring_inside_cutoff(self.session.now)
        self.extra["assist"].return_value = (False, "x")
        self.say("I want to cancel my booking")
        self.assertIn("Your request is recorded", self.sent_texts()[-1])
        self.assertNotIn("passed your booking request", self.sent_texts()[-1])

    def test_asking_for_a_person_in_the_middle_of_a_cancel_is_a_booking_request(self):
        self.say("Please cancel my appointment")
        self.say("can I talk to a human please")
        kwargs = self.extra["assist"].call_args.kwargs
        self.assertEqual((kwargs["reason"], kwargs["details"]["intent"]), ("booking_request", "cancel"))
        self.assertEqual(own(self)["status"], "confirmed")

    def test_another_customers_reference_gets_the_not_found_reply_and_no_notification(self):
        self.say("Please cancel booking BK-SBX02")
        text = self.sent_texts()[-1] if self.stubs["send"].called else self.extra["send_list"].call_args.kwargs["body"]
        self.assertNotIn("BK-SBX02", text)
        self.assertNotIn("Colour", text)
        self.assertEqual(self.session.backend.changes, 0)


class RescheduleWebhookTests(WebhookCase):
    def setUp(self):
        super().setUp()
        self.session.backend.seed()

    def test_a_sentence_to_a_reschedule_through_the_webhook(self):
        self.say("I need to reschedule my appointment to Monday")
        ids = self.last_list_ids()
        self.assertLessEqual(len(ids), 10)
        self.assertTrue(all(i.startswith(flow.SLOT_PREFIX) for i in ids))
        self.tap(ids[0])
        buttons = self.last_buttons()
        self.assertEqual([b.split(".")[2] for b in buttons], ["reschedule", "change"])
        before = own(self)["start_at"]
        self.assertEqual(own(self)["start_at"], before)
        self.tap(buttons[0], "Confirm move")
        self.assertNotEqual(own(self)["start_at"], before)
        text = self.sent_texts()[-1]
        self.assertIn("rescheduled from", text)
        self.assertIn("BK-SBX01", text)
        self.stubs["engine"].return_value.respond.assert_not_called()
        for _ in range(2):
            self.tap(buttons[0], "Confirm move")
        self.assertEqual(self.session.backend.changes, 1)


if __name__ == "__main__":
    unittest.main()
