"""T1033 (D, E): the handover wording and route, and the webhook behaviour for "Move again".

Database-free: the consent webhook harness (every service call stubbed) with the booking flow running
for real over the sandbox salon. Everything is fictional; nothing is sent.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from platform_admin.services import booking_flow as flow
from platform_admin.services import handover as handover_service
from tests.test_booking_flow_webhook import ON, TODAY, WebhookCase

CONTACT = "+254700000090"
NO_CONTACT = {"business_name": "Cindy Bakes", "configuration": {}, "business_rules": {}}
WITH_CONTACT = {"business_name": "Cindy Bakes", "configuration": {"config": {
    "human_handover_number": CONTACT}}, "business_rules": {}}


def request(document, *, reason=None, requested=None, details=None, source="customer_message"):
    extra = {} if reason is None else {"reason": reason, "details": details}
    return handover_service.request_staff_assistance(
        MagicMock(app_database_url="postgresql://unused"), tenant_id="t-1", channel={"credentials_ref": "x"},
        phone_number_id="123", customer_key="254700000123", customer=None, conversation=None,
        message_id="wamid.1", settings_document=document, source=source,
        requested_product=requested, **extra)


class OneNotificationRouteTests(unittest.TestCase):
    """The booking handover and the generic "talk to a person" use the same recording and the same
    notification route (``request_staff_assistance`` -> ``deliver`` -> ``staff_target``)."""

    def run_both(self, document, delivered):
        calls = []

        def create(tenant_id, **kwargs):
            calls.append(("create", kwargs))
            return {"id": "h-" + str(len(calls)), "status": "pending", "details": kwargs["details"],
                    "reason": kwargs["reason"], "requested_product": kwargs["requested_product"]}, True

        with patch("platform_admin.services.handover.handover_store.create_request", side_effect=create), \
                patch("platform_admin.services.handover.deliver", return_value=delivered) as deliver:
            generic = request(document)
            booking = request(document, reason="booking_request", requested="Booking request (Haircut)",
                              details={"why": "human", "flow": "booking_flow"}, source="booking_flow")
        return calls, deliver, generic, booking

    def test_both_paths_record_first_and_then_deliver_through_the_same_function(self):
        for delivered in (True, False):
            calls, deliver, generic, booking = self.run_both(NO_CONTACT, delivered)
            self.assertEqual([c[0] for c in calls], ["create", "create"])
            self.assertEqual(deliver.call_count, 2)
            first, second = (c.kwargs for c in deliver.call_args_list)
            self.assertEqual(first["settings_document"], second["settings_document"])
            self.assertEqual((first["channel"], first["phone_number_id"]),
                             (second["channel"], second["phone_number_id"]))
            self.assertEqual((generic[0], booking[0]), (delivered, delivered))
            reasons = [c[1]["reason"] for c in calls]
            self.assertEqual(reasons, ["customer_request", "booking_request"])

    def test_with_no_contact_the_request_is_still_recorded_and_marked_failed_for_both(self):
        for kwargs in ({}, {"reason": "booking_request", "requested": "Booking request (Haircut)",
                                "details": {"why": "human", "customer_message": "talk to a person"}}):
            with patch("platform_admin.services.handover.handover_store.create_request",
                       return_value=({"id": "h-1", "status": "pending", "details": {}}, True)) as create, \
                    patch("platform_admin.services.handover.handover_store.mark_failed") as failed, \
                    patch("platform_admin.services.handover.whatsapp_service.send_text") as sent:
                notified, _text = request(NO_CONTACT, **kwargs)
            self.assertFalse(notified)
            create.assert_called_once()
            failed.assert_called_once()
            self.assertIn("No staff contact", failed.call_args.args[2])
            sent.assert_not_called()

    def test_a_configured_contact_is_notified_the_same_way_for_both(self):
        with patch("platform_admin.services.handover.handover_store.create_request",
                   return_value=({"id": "h-1", "status": "pending", "details": {}, "wa_id": "x"}, True)), \
                patch("platform_admin.services.handover.handover_store.mark_notified") as notified, \
                patch("platform_admin.services.handover.whatsapp_service.send_text") as sent:
            request(WITH_CONTACT)
            request(WITH_CONTACT, reason="booking_request", requested="Booking request",
                    details={"why": "human"}, source="booking_flow")
        self.assertEqual([c.kwargs["recipient"] for c in sent.call_args_list], [CONTACT, CONTACT])
        self.assertEqual(notified.call_count, 2)

    def test_the_failed_notification_text_is_honest_and_never_asks_to_try_again(self):
        for text in (flow.STAFF_FAILED_TAIL,):
            self.assertNotIn("try again", text.lower())
            self.assertIn("recorded", text)
            self.assertIn("reply in this chat", text)
        # the ai-path wording for a failed notification already says it is logged and staff will reply
        failed = handover_service.confirmation_text("Cindy Bakes", None, notified=False,
                                                    reason="customer_request")
        self.assertNotIn("try again", failed.lower())
        self.assertIn("will reply to you here", failed)


class PausedChatAlwaysGetsAnHonestReplyTests(unittest.TestCase):
    """A message the booking flow does not take, answered by the model with a handover: the chat is
    paused, and the customer is told so in platform wording whether or not anyone was alerted."""

    def turn(self, notified):
        bot_response = SimpleNamespace(
            handover={"handover_id": "h-1"}, handover_failed=False, text="model text must not be used",
            context=SimpleNamespace(settings={"configuration": {}, "business_rules": {}},
                                    tenant={"name": "Cindy Bakes"}))
        record = {"id": "h-1", "status": "pending", "reason": "customer_request",
                  "requested_product": "Booking question"}
        outcome = {}
        with patch("platform_admin.services.handover.handover_store.get_request", return_value=record), \
                patch("platform_admin.services.handover.deliver", return_value=notified):
            reply = handover_service.handle_turn(
                MagicMock(app_database_url="postgresql://unused"), tenant_id="t-1", channel={},
                phone_number_id="123", customer_key="254700000123", customer=None, conversation=None,
                message_id="wamid.2", customer_message="Move again", bot_response=bot_response,
                outcome=outcome)
        return reply, outcome

    def test_the_reply_is_platform_text_and_says_staff_will_reply(self):
        for notified in (True, False):
            reply, outcome = self.turn(notified)
            self.assertTrue(reply)
            self.assertNotIn("model text", reply)
            self.assertNotIn("try again", reply.lower())
            self.assertIn("staff will reply to you here", reply)
            self.assertEqual(outcome["reason"], "customer_request")  # the route pauses the chat with it
            if not notified:
                self.assertIn("logged", reply)


class MoveAgainWebhookTests(WebhookCase):
    """The live-test message: after a completed move, "Move again" is answered by the booking flow
    (no model call, no handover, the chat is not paused)."""

    def setUp(self):
        super().setUp()
        self.stubs["menu_doc"].return_value = dict(ON)
        self.session.run("event:seed")

    def test_move_again_is_answered_by_the_flow_and_never_pauses_the_chat(self):
        self.extra["context"].reset_mock()
        for text in ("I want to reschedule my appointment on Monday",):
            self.say(text)
        self.tap(self.last_list_ids()[0])
        self.tap(self.last_buttons()[0])
        self.assertEqual(self.session.backend.changes, 1)
        self.stubs["engine"].return_value.respond.reset_mock()
        self.stubs["send"].reset_mock()
        response = self.say("Move again")
        self.assertEqual(response.status_code, 200)
        self.stubs["engine"].return_value.respond.assert_not_called()   # not the general AI
        self.extra["assist"].assert_not_called()                        # no handover
        self.extra["request_human"].assert_not_called()                 # the chat is not paused
        self.assertIn("When would you like to move your Haircut appointment to?",
                      self.sent_texts()[-1])
        self.assertEqual(self.session.backend.changes, 1)               # nothing moved by the text

    def test_a_follow_up_with_no_booking_gets_an_honest_answer_from_the_flow(self):
        self.session = type(self.session)(TODAY)       # a customer with no upcoming booking
        self.stubs["send"].reset_mock()
        self.say("Move again")
        self.stubs["engine"].return_value.respond.assert_not_called()
        self.extra["request_human"].assert_not_called()
        self.assertIn("can't see any upcoming bookings", self.sent_texts()[-1])

    def test_the_handover_text_for_an_unreachable_team_never_asks_to_try_again(self):
        self.extra["assist"].return_value = (False, "x")
        self.stubs["send"].reset_mock()
        self.say("I want to book a haircut for my wedding party")
        kwargs = self.extra["assist"].call_args.kwargs
        self.assertEqual(kwargs["reason"], "booking_request")
        self.assertIn("wedding party", kwargs["details"]["customer_message"])
        self.assertTrue(kwargs["requested_product"].startswith("Booking request"))
        text = self.sent_texts()[-1]
        self.assertNotIn("try again", text.lower())
        self.assertIn("will reply in this chat as soon as they can", text)


if __name__ == "__main__":
    unittest.main()
