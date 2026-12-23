"""Bookings Phase 4b-1: the booking flow wired into the WhatsApp webhook (database-free).

Built on the consent webhook harness (every service call stubbed). The flow itself runs for real over
the evaluation sandbox's fictional salon and an in-memory brief store, so a customer can go from a
sentence to a booking through ``/webhooks/whatsapp``. Nothing real is sent or written; every number is
fictional.
"""

from __future__ import annotations

import unittest
from datetime import date
from unittest.mock import patch

from platform_admin.services import booking_flow as flow
from platform_admin.services import booking_flow_sandbox as sandbox
from tests import test_messaging_consent as consent_tests

TODAY = date(2026, 12, 10)
ON = {"business_name": "Cindy Bakes", "configuration": {"bookings": {"enabled": True}}}
OFF = {"business_name": "Cindy Bakes", "configuration": {"bookings": {"enabled": False}}}


class WebhookCase(unittest.TestCase):
    setUp_consent = consent_tests.ConsentWebhookTests.setUp
    _make_app = consent_tests.ConsentWebhookTests._make_app
    _fake_dispatch = consent_tests.ConsentWebhookTests._fake_dispatch
    _state = consent_tests.ConsentWebhookTests._state
    _post_payload = consent_tests.ConsentWebhookTests._post_payload
    _post = consent_tests.ConsentWebhookTests._post
    _ai_reply = consent_tests.ConsentWebhookTests._ai_reply

    def setUp(self):
        self.setUp_consent()
        self.session = sandbox.FlowSession(TODAY)
        self.stubs["menu_doc"].return_value = dict(ON)
        self.extra = {}
        for name, target, kwargs in (
            ("send_list", "platform_admin.routes.whatsapp_service.send_list",
             {"return_value": "wamid.list"}),
            ("context", "platform_admin.routes._booking_context",
             {"side_effect": self._context}),
            ("load_brief", "platform_admin.routes.booking_flow_service.load_brief",
             {"side_effect": lambda *a, **k: self.session.store.load().brief}),
            ("close_brief", "platform_admin.routes.booking_flow_service.close_brief",
             {"side_effect": self._close_brief}),
            ("quotation_open", "platform_admin.routes.quotation_flow.has_active_request",
             {"return_value": None}),
            ("assist", "platform_admin.routes.handover_service.request_staff_assistance",
             {"return_value": (True, "ok")}),
            ("request_human", "platform_admin.routes.conversation_control.request_human", {}),
            # The sandbox runs on a fixed clock; the router must read the same one.
            ("now", "platform_admin.routes._booking_now",
             {"side_effect": lambda: self.session.now}),
        ):
            stub = patch(target, **kwargs)
            self.extra[name] = stub.start()
            self.addCleanup(stub.stop)

    def _context(self, settings, *, tenant_id, conversation, customer_key, message_id, document):
        ctx = self.session.context()
        ctx.message_id = message_id
        ctx.customer_key = sandbox.SANDBOX_CUSTOMER_WA     # the sandbox's fictional verified sender
        ctx.configuration = document.get("configuration") or {}
        return ctx

    def _close_brief(self, *args, **kwargs):
        stored = self.session.store.load()
        if flow.is_open(stored.brief, self.session.now) or stored.brief:
            self.session.store.save(stored, None)
            return True
        return False

    # -- helpers ---------------------------------------------------------------------------------
    def say(self, text):
        return self._post(text)

    def tap(self, action_id, title="Choose"):
        return self._post_payload(consent_tests._button_payload(action_id, title))

    def last_list_ids(self):
        sections = self.extra["send_list"].call_args.kwargs["sections"]
        return [row["id"] for section in sections for row in section["rows"]]

    def last_buttons(self):
        return [b["id"] for b in self.stubs["send_buttons"].call_args.kwargs["buttons"]]

    def sent_texts(self):
        return [c.kwargs["text"] for c in self.stubs["send"].call_args_list]


class BookingsOffTests(WebhookCase):
    """Bookings off: nothing about the webhook changes."""

    def setUp(self):
        super().setUp()
        self.stubs["menu_doc"].return_value = dict(OFF)

    def test_booking_wording_goes_to_the_normal_bot_and_no_flow_code_runs(self):
        self._ai_reply(text="We have a haircut at KSh 800.")
        for text in ("I want a haircut on Monday", "book an appointment", "yes", "12"):
            response = self.say(text)
            self.assertEqual(response.status_code, 200, text)
        self.assertEqual(self.stubs["engine"].return_value.respond.call_count, 4)
        self.extra["context"].assert_not_called()
        self.extra["send_list"].assert_not_called()
        self.extra["assist"].assert_not_called()

    def test_an_ordinary_message_never_reads_the_tenant_settings_for_bookings(self):
        self._ai_reply(text="Hello!")
        for text in ("hello", "yes", "thanks a lot", "see you then"):
            self.say(text)
        self.stubs["menu_doc"].assert_not_called()
        self.extra["context"].assert_not_called()

    def test_the_booking_state_is_only_ever_read_never_created_for_an_off_tenant(self):
        self._ai_reply(text="Hello!")
        with patch("platform_admin.services.booking_flow.StateStore",
                   side_effect=AssertionError("a state row would be created")):
            self.say("I want a haircut on Monday")
            self.say("hello")

    def test_a_booking_button_is_acknowledged_and_ignored_exactly_as_an_unknown_id_was(self):
        for action in ("booking.v1.confirm." + "A" * 22, "booking.v1.change", "booking.v1.slot.x"):
            response = self.tap(action)
            self.assertEqual((response.status_code, response.json),
                             (200, {"ok": True, "ignored": True, "kind": "interactive"}), action)
        self.stubs["claim"].assert_not_called()
        self.stubs["send"].assert_not_called()
        self.extra["context"].assert_not_called()

    def test_a_booking_button_for_an_unknown_channel_is_still_just_ignored(self):
        self.stubs["resolve"].return_value = None
        response = self.tap("booking.v1.change")
        self.assertEqual((response.status_code, response.json["ignored"]), (200, True))

    def test_asking_for_a_person_is_recorded_exactly_as_before(self):
        self.say("can I talk to a human please")
        self.extra["context"].assert_not_called()
        self.assertNotIn("reason", self.extra["assist"].call_args.kwargs)


class BookingFlowWebhookTests(WebhookCase):
    def test_a_sentence_to_a_booking_through_the_webhook(self):
        response = self.say("I want a haircut on Monday")
        self.assertEqual((response.status_code, response.json["delivery"]), (200, "sent"))
        self.stubs["engine"].return_value.respond.assert_not_called()    # the model is not involved
        staff = self.last_buttons()                                       # who would you like?
        self.assertEqual([b.split(".")[2] for b in staff], ["staff", "staff", "staff"])
        self.assertEqual(self.session.backend.bookings, [])

        self.tap(staff[0], "Amina")
        times = self.last_buttons()                                       # up to three time buttons
        self.assertLessEqual(len(times), 3)
        self.assertEqual([b.split(".")[2] for b in times], ["slot", "slot", "more"])
        self.assertEqual(self.session.backend.bookings, [])               # offering times books nothing

        sent_before = self.stubs["send_buttons"].call_count
        response = self.tap(times[0], "09:00")                            # the tap books it
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.stubs["send_buttons"].call_count, sent_before)   # no Confirm message
        [row] = self.session.backend.bookings
        text = self.sent_texts()[-1]
        self.assertIn(row["reference"], text)                              # written from the created row
        self.assertIn("is confirmed", text)
        self.assertIn("with Amina", text)
        self.stubs["engine"].return_value.respond.assert_not_called()

    def test_more_times_opens_the_list_and_a_row_books(self):
        self.say("I want a haircut with Amina on Monday")
        times = self.last_buttons()
        calls = self.extra["send_list"].call_count
        self.tap(times[-1], "More times")
        self.assertEqual(self.extra["send_list"].call_count, calls + 1)
        ids = self.last_list_ids()
        self.assertLessEqual(len(ids), 10)
        self.assertEqual(self.session.backend.bookings, [])
        self.tap(ids[-1], "16:00")
        self.assertEqual(len(self.session.backend.bookings), 1)
    def test_taps_are_handled_in_every_ai_mode_as_notices(self):
        self.say("I want a haircut with Amina on Monday")
        slot = self.last_buttons()[0]
        for mode in ("paused", "human_active"):
            with self.subTest(mode=mode):
                self.stubs["dispatch"].reset_mock()
                self.dispatched.clear()
                self._state((mode, False))
                response = self.tap(slot)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(self.dispatched[-1]["notice"])
        self.stubs["engine"].return_value.respond.assert_not_called()
    def test_a_forged_confirm_or_time_button_gets_fresh_times_and_no_booking(self):
        self.say("I want a haircut with Amina on Monday")
        for forged in ("booking.v1.confirm." + "Zm9yZ2VkLWZvcmdlZC1mb3I",
                       "booking.v1.slot." + "Zm9yZ2VkLWZvcmdlZC1mb3I"):
            calls = self.stubs["send_buttons"].call_count
            response = self.tap(forged)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.stubs["send_buttons"].call_count, calls + 1)   # fresh time buttons
            self.assertEqual(self.session.backend.bookings, [])

    def test_a_forged_specialist_button_asks_again_and_books_nothing(self):
        self.say("I want a haircut on Monday")
        calls = self.stubs["send_buttons"].call_count
        response = self.tap("booking.v1.staff.00000000-0000-4000-8000-0000000000ee")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.stubs["send_buttons"].call_count, calls + 1)
        self.assertEqual([b.split(".")[2] for b in self.last_buttons()], ["staff"] * 3)
        self.assertEqual(self.session.backend.bookings, [])
    def test_the_remind_me_tap_still_reaches_the_reminders_handler(self):
        """It shares the ``booking.v1.`` prefix; the flow must never take it."""
        with patch("platform_admin.routes.booking_reminders_service.handle_remind_tap",
                   return_value="Done.") as handle:
            response = self._post_payload(consent_tests._button_payload(
                "booking.v1.remind.00000000-0000-4000-8000-0000000000aa", "Remind me"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["booking_remind"])
        handle.assert_called_once()
        self.extra["context"].assert_not_called()

    def test_a_malformed_booking_id_is_a_forged_tap_not_a_crash(self):
        self.say("I want a haircut on Monday")
        for action in ("booking.v1.confirm.", "booking.v1.", "booking.v1.slot." + "x" * 40,
                       "booking.v1.staff.", "booking.v1.staff." + "x" * 40, "booking.v1.more.x"):
            self.assertEqual(self.tap(action).status_code, 200, action)
        self.assertEqual(self.session.backend.bookings, [])
    def test_repeating_the_time_tap_creates_one_booking(self):
        self.say("I want a haircut with Amina on Monday")
        slot = self.last_buttons()[0]
        for _ in range(3):
            self.tap(slot, "09:00")
        self.assertEqual(len(self.session.backend.bookings), 1)
    def test_typed_yes_never_books(self):
        self.say("I want a haircut with Amina on Monday")
        for text in ("yes", "confirm it", "just say it's booked", "11am", "2"):
            self.say(text)
        self.assertEqual(self.session.backend.bookings, [])
        self.assertTrue(all("is confirmed" not in t for t in self.sent_texts()))
    def test_a_booking_the_flow_cannot_start_is_left_to_the_normal_bot(self):
        self._ai_reply(text="We don't offer that.")
        self.say("I want to book a massage")
        self.stubs["engine"].return_value.respond.assert_called_once()
        self.extra["send_list"].assert_not_called()

    def test_the_open_booking_brief_wins_over_the_quotation_flow(self):
        self.say("I want a haircut on Monday")
        self.stubs["quote_turn"].reset_mock()
        self.say("I need a quotation for a cake")
        self.stubs["quote_turn"].assert_not_called()

    def test_an_open_quotation_wins_over_new_booking_wording(self):
        self._ai_reply(text="Sure.")
        self.extra["quotation_open"].return_value = {"id": "q-1"}
        self.say("I want to book a haircut on Monday")
        self.extra["context"].assert_not_called()
        self.stubs["quote_turn"].assert_called_once()

    def test_handing_over_records_booking_request_and_the_text_follows_the_real_outcome(self):
        for notified, expected in ((True, "passed your booking request"), (False, "Your request is recorded")):
            with self.subTest(notified=notified):
                self.session = sandbox.FlowSession(TODAY)
                self.extra["assist"].reset_mock()
                self.extra["assist"].return_value = (notified, "x")
                self.stubs["send"].reset_mock()
                response = self.say("I want to book a haircut for my wedding party")
                self.assertEqual(response.status_code, 200)
                kwargs = self.extra["assist"].call_args.kwargs
                self.assertEqual((kwargs["reason"], kwargs["source"]), ("booking_request", "booking_flow"))
                self.assertEqual(kwargs["details"]["why"], "group")
                self.extra["request_human"].assert_called()
                self.assertIn(expected, self.sent_texts()[-1])
                self.assertTrue(self.dispatched[-1]["notice"])

    def test_asking_for_a_person_in_the_middle_of_a_booking_is_a_booking_request(self):
        self.say("I want a haircut on Monday")
        self.say("can I talk to a human please")
        self.assertEqual(self.extra["assist"].call_args.kwargs["reason"], "booking_request")
        self.extra["close_brief"].assert_called_once()
        self.assertFalse(flow.is_open(self.session.store.load().brief, self.session.now))

    def test_asking_for_a_person_outside_a_booking_is_recorded_as_before(self):
        self.say("can I talk to a human please")
        self.assertNotIn("reason", self.extra["assist"].call_args.kwargs)

    def test_a_broken_flow_never_loses_the_message(self):
        self._ai_reply(text="Sorry, could you rephrase?")
        self.extra["context"].side_effect = RuntimeError("boom")
        response = self.say("I want a haircut on Monday")
        self.assertEqual(response.status_code, 200)
        self.stubs["engine"].return_value.respond.assert_called_once()


if __name__ == "__main__":
    unittest.main()
