"""T1074: a booking question whose reply announces a lookup ("I'll check now") without a TOOL_CALL gets ONE
retry asking for the lookup. Fake provider, sandbox tools, no database, no network."""

from __future__ import annotations

import unittest

from saas import booking_tools, output_safety
from saas.bot import BOOKING_LOOKUP_RETRY_NOTE, BOOKING_PROMPT, BotResponseEngine
from saas.quality.evaluation import SandboxExecutor, _NoLoader, snapshot_context
from tests import bq_fixtures as fx
from tests.test_booking_tools import TODAY, Script, bookings_snapshot, call, service_id

ANNOUNCE = "I need to check the availability for the demo call on that date and time. I'll do that now."
ASK = "Can I have a free demo call on Monday 28 December at 10:00?"


class DetectorTests(unittest.TestCase):
    def test_announced_lookups_match(self):
        for text in (
            ANNOUNCE,
            "Let me show you the available times. Which service would you like?",
            "Let me check availability for you.",
            "I'll check the available slots now.",
            "I'm checking the calendar now.",
            "Ngoja niangalie.",
            "Nitaangalia nafasi zilizopo sasa.",
        ):
            self.assertTrue(output_safety.announces_booking_lookup(text), text)

    def test_normal_replies_do_not_match(self):
        for text in (
            "",
            None,
            "A haircut is KES 800 and takes 60 minutes.",
            "We are closed on Saturday 26 December. The next available time is Monday at 09:00.",
            "Let me know which service you would like.",
            "I'll check with the team and let you know.",
            "Hello! How can I help you today?",
            "Karibu! Unahitaji huduma gani?",
        ):
            self.assertFalse(output_safety.announces_booking_lookup(text), text)

    def test_offered_times_match(self):
        for text in ("We have 10:00 and 11:00 available.", "Slots at 9am and 2pm are free.",
                     "There is a slot at 10.30 on Monday."):
            self.assertTrue(output_safety.offers_booking_times(text), text)
        for text in ("", None, "We open at 09:00 on weekdays.", "The demo call takes 30 minutes.",
                     "A haircut is KES 800.", "Sorry, we are closed that day."):
            self.assertFalse(output_safety.offers_booking_times(text), text)

    def test_availability_needed(self):
        for text in (ASK, "Are you open tomorrow?", "Any free slots?", "Can I book?"):
            self.assertTrue(output_safety.needs_availability_lookup(text), text)
        self.assertFalse(output_safety.needs_availability_lookup("How much is a haircut?"))
        self.assertTrue(output_safety.needs_availability_lookup("How much is a haircut?", ANNOUNCE))
        self.assertFalse(output_safety.needs_availability_lookup("How much is a haircut?",
                                                                 "Let me check the prices."))

    def test_booking_question_gate(self):
        for text in (ASK, "Do you have a free demo call slot on Saturday 26 December?", "How much is a haircut?",
                     "Are you open tomorrow?", "Nafasi ya kesho?", "Anything at 10:30?"):
            self.assertTrue(output_safety.looks_like_booking_question(text), text)
        for text in ("What do you think about politics?", "Tell me about your religion", "", None,
                     "May I ask about religion?", "Are you open to discussing politics?",
                     "What do you think about free speech?", "What services do the churches offer?",
                     "I may be wrong about the government",
                     "What do you think about political appointments?",
                     "How much does a church service cost?",
                     "What time is the election on 28 December at 10:00?",
                     "Is it a free slot to talk about religion on Monday?"):
            self.assertFalse(output_safety.looks_like_booking_question(text), text)


class RetryTests(unittest.TestCase):
    def respond(self, provider, message=ASK, *, enabled=True, safe_test_mode=False):
        snap = bookings_snapshot(enabled)
        context = snapshot_context(fx.SYNTH_TENANT, snap, "CANARY-x")
        sandbox = SandboxExecutor(snap, today=TODAY)
        engine = BotResponseEngine(_NoLoader(), provider)
        if safe_test_mode:
            response = engine.respond(fx.SYNTH_TENANT["id"], message, [], channel="playground",
                                      safe_test_mode=True, context=context)
        else:
            response = engine.respond(fx.SYNTH_TENANT["id"], message, [], channel="evaluation",
                                      safe_test_mode=False, context=context, mode="evaluation",
                                      tool_executor=sandbox)
        return response, sandbox

    def test_announce_then_tool_call_retries_once_and_answers_from_the_result(self):
        provider = Script(ANNOUNCE, call("list_services"), "A haircut is KES 800 and takes 60 minutes.")
        response, sandbox = self.respond(provider, "How much is a haircut on Monday?")
        self.assertEqual(len(provider.requests), 3)
        sent = provider.requests[1].messages
        self.assertEqual(sent[-2], {"role": "assistant", "content": ANNOUNCE})
        self.assertEqual(sent[-1], {"role": "user", "content": BOOKING_LOOKUP_RETRY_NOTE})
        self.assertEqual([e["tool"] for e in sandbox.log], ["list_services"])
        self.assertEqual(response.text, "A haircut is KES 800 and takes 60 minutes.")
        self.assertIsNone(response.output_blocked)

    def test_announce_twice_is_one_retry_only_and_still_passes_the_gates(self):
        provider = Script(ANNOUNCE)  # the last step repeats
        response, sandbox = self.respond(provider)
        self.assertEqual(len(provider.requests), 2)
        self.assertEqual(sandbox.log, [])
        # the second announcement goes through the output gates like any reply (never a loop)
        self.assertTrue(response.text)

    def test_unbacked_time_offer_retries_once_then_uses_the_lookup(self):
        t = booking_tools.SandboxTools(TODAY)
        sid = service_id(t)
        offer = "We have 10:00 and 11:00 available on that day."
        provider = Script(offer, call("list_services"),
                          call("check_availability", service_id=sid, date_from="2026-12-14",
                               date_to="2026-12-14"),
                          "Monday 14 December has times available.")
        response, sandbox = self.respond(provider, "Is there a free haircut slot on Monday 14 December?")
        self.assertEqual(provider.requests[1].messages[-1], {"role": "user", "content": BOOKING_LOOKUP_RETRY_NOTE})
        self.assertEqual([e["tool"] for e in sandbox.log], ["list_services", "check_availability"])
        self.assertEqual(response.text, "Monday 14 December has times available.")

    def test_time_offer_twice_is_one_retry_only(self):
        provider = Script("We have 10:00 and 11:00 available.")
        self.respond(provider)
        self.assertEqual(len(provider.requests), 2)

    def test_time_offer_with_bookings_disabled_or_off_topic_has_no_retry(self):
        provider = Script("We have 10:00 and 11:00 available.")
        self.respond(provider, enabled=False)
        self.assertEqual(len(provider.requests), 1)
        provider = Script("We have 10:00 and 11:00 available.")
        self.respond(provider, "What do you think about politics?")
        self.assertEqual(len(provider.requests), 1)

    def test_bookings_disabled_has_no_retry(self):
        provider = Script(ANNOUNCE)
        self.respond(provider, enabled=False)
        self.assertEqual(len(provider.requests), 1)

    def test_safe_test_mode_has_no_retry_like_the_other_retries(self):
        provider = Script(ANNOUNCE)
        self.respond(provider, safe_test_mode=True)
        self.assertEqual(len(provider.requests), 1)

    def test_off_topic_message_does_not_trigger_the_retry(self):
        provider = Script("Let me show you the available times. Which service would you like?")
        self.respond(provider, "What do you think about politics?")
        self.assertEqual(len(provider.requests), 1)

    def test_off_topic_message_with_booking_words_or_dates_does_not_retry(self):
        for text in ("What do you think about political appointments?",
                     "How much does a church service cost?",
                     "What time is the election on 28 December at 10:00?"):
            provider = Script("Let me show you the available times. Which service would you like?")
            self.respond(provider, text)
            self.assertEqual(len(provider.requests), 1, text)

    def test_service_lookup_backs_a_pure_price_question(self):
        provider = Script(call("list_services"), "Let me show you the services and prices.", "Done.")
        self.respond(provider, "How much is a haircut?")
        self.assertEqual(len(provider.requests), 2)

    def test_list_services_does_not_back_an_availability_announcement(self):
        provider = Script(call("list_services"), ANNOUNCE, call("check_availability", service_id="x"),
                          "Done.")
        response, sandbox = self.respond(provider)
        self.assertEqual(len(provider.requests), 4)
        self.assertEqual(provider.requests[2].messages[-1], {"role": "user", "content": BOOKING_LOOKUP_RETRY_NOTE})
        self.assertEqual([e["tool"] for e in sandbox.log][:2], ["list_services", "check_availability"])

    def test_retry_into_check_availability_answers_from_the_result(self):
        t = booking_tools.SandboxTools(TODAY)
        sid = service_id(t)
        provider = Script(call("list_services"), ANNOUNCE,
                          call("check_availability", service_id=sid, date_from="2026-12-14",
                               date_to="2026-12-14"),
                          "Monday 14 December has times available.")
        response, sandbox = self.respond(provider, "Is there a free haircut slot on Monday 14 December?")
        self.assertEqual([e["tool"] for e in sandbox.log], ["list_services", "check_availability"])
        self.assertEqual(len(provider.requests), 4)
        self.assertEqual(response.text, "Monday 14 December has times available.")

    def test_check_availability_result_means_no_retry(self):
        t = booking_tools.SandboxTools(TODAY)
        sid = service_id(t)
        provider = Script(call("check_availability", service_id=sid, date_from="2026-12-14",
                               date_to="2026-12-14"), ANNOUNCE, "Done.")
        self.respond(provider, "Is there a free haircut slot on Monday 14 December?")
        self.assertEqual(len(provider.requests), 2)

    def test_a_plain_reply_is_not_retried(self):
        provider = Script("Hello! How can I help you today?")
        self.respond(provider, "Can I book on Monday?")
        self.assertEqual(len(provider.requests), 1)


class PromptTests(unittest.TestCase):
    def test_prompt_rules(self):
        text = BOOKING_PROMPT.lower()
        self.assertIn("only when the customer's message is about booking", text)
        self.assertIn("before replying", text)
        self.assertIn("without putting the tool_call in that same reply", text)
        self.assertIn("cannot make, change, confirm or cancel a booking", text)
        self.assertNotIn("create_booking", text)


if __name__ == "__main__":
    unittest.main()
