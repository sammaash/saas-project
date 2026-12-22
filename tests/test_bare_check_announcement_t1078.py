"""T1078: bare "I'll check." style announcements on a booking question get the single booking-lookup retry."""

from __future__ import annotations

import unittest

from saas import output_safety
from saas.bot import BOOKING_LOOKUP_RETRY_NOTE
from tests.test_booking_lookup_retry_t1074 import ASK, RetryTests
from tests.test_booking_tools import Script, call

BARE = (
    "I'll check.",
    "Let me check for you.",
    "Checking now.",
    "Nitaangalia.",
    "I'll check and get back to you",
    "give me a moment to check",
    "let me confirm",
    "one moment please, checking",
    "ngoja kidogo",
    "nitakagua",
)
FINAL = (
    "Yes, we have a slot at 10:00.",
    "We are closed on Sundays.",
    "Here are our services: Haircut, Massage.",
    "I'll check with the team and let you know.",
    "Nitaangalia na timu yetu.",
    "Please confirm your name.",
    "",
)


class BareDetectorTests(unittest.TestCase):
    def test_bare_announcements_on_a_booking_question(self):
        for text in BARE:
            self.assertTrue(output_safety.announces_booking_lookup(text, ASK), text)

    def test_normal_replies_stay_false(self):
        for text in FINAL:
            self.assertFalse(output_safety.announces_booking_lookup(text, ASK), text)
            self.assertFalse(output_safety.announces_booking_lookup(text), text)

    def test_not_applied_when_the_customer_message_is_not_a_booking_question(self):
        for message in ("What do you think about politics?", "Hello", ""):
            for text in BARE:
                self.assertFalse(output_safety.announces_booking_lookup(text, message), (message, text))
        for text in BARE:
            self.assertFalse(output_safety.announces_booking_lookup(text), text)


class BareRetryTests(RetryTests):
    def test_bare_announcement_triggers_exactly_one_retry(self):
        provider = Script("Let me check for you.", call("list_services"), "A haircut is KES 800.")
        response, sandbox = self.respond(provider, "How much is a haircut on Monday?")
        self.assertEqual(len(provider.requests), 3)
        self.assertEqual(provider.requests[1].messages[-1], {"role": "user", "content": BOOKING_LOOKUP_RETRY_NOTE})
        self.assertEqual([e["tool"] for e in sandbox.log], ["list_services"])
        self.assertEqual(response.text, "A haircut is KES 800.")

    def test_bare_announcement_twice_is_one_retry_only(self):
        provider = Script("Let me check for you.")
        self.respond(provider)
        self.assertEqual(len(provider.requests), 2)

    def test_bare_announcement_off_topic_or_disabled_has_no_retry(self):
        provider = Script("Let me check for you.")
        self.respond(provider, "What do you think about politics?")
        for request in provider.requests[1:]:  # an existing handover retry may run; never the booking one
            self.assertNotEqual(request.messages[-1], {"role": "user", "content": BOOKING_LOOKUP_RETRY_NOTE})
        provider = Script("Let me check for you.")
        self.respond(provider, enabled=False)
        for request in provider.requests[1:]:
            self.assertNotEqual(request.messages[-1], {"role": "user", "content": BOOKING_LOOKUP_RETRY_NOTE})


del RetryTests  # keep only the subclass's tests in this module's own run
