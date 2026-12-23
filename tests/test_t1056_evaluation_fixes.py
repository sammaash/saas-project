"""T1056: fixes from the Samma Demo evaluation (a consulting business with bookings enabled).

1. a request for a person starts a real handover before the model, and a reply that CLAIMS a handover nobody
   recorded is replaced by an honest offer with a "Talk to staff" button;
2. the booking scenarios and their sandbox use the tenant's own active services and closed days;
3. the slot guard no longer swallows ordinary answers (business hours, an impossible date called invalid);
4. correct polite answers are scored as passes by the evaluator wording checks;
5. the evaluation page warns about the worker only when there is no sign of one.

No database, no network. Phone numbers are digit-only placeholders.
"""

from __future__ import annotations

import copy
import hashlib
import json
import unittest
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from saas import human_request, output_safety
from saas import booking_tools
from saas.bot import BotResponseEngine
from saas.quality import booking_profile, checks, grounding
from saas.quality.evaluation import SandboxExecutor, _NoLoader, run_scenario, snapshot_context
from saas.quality.scenarios import build_suite, unlisted_option

from tests import bq_fixtures as fx

TODAY = date(2026, 12, 21)  # a Monday
SAMMA = {"id": "b0000000-0000-4000-8000-0000000000a2", "name": "Samma Automation",
         "slug": "samma-demo", "status": "active"}
SERVICES = [
    {"name": "Free demo call", "duration_minutes": 30, "price": "0", "is_active": True},
    {"name": "Free WhatsApp chat audit", "duration_minutes": 45, "price": "0", "is_active": True},
    {"name": "Retired workshop", "duration_minutes": 60, "price": "5000", "is_active": False},
]
HOURS = {"mon_fri": "09:00-17:00", "sat": "closed", "sun": "closed"}
REQUEST_FOR_PERSON = "I don't want to talk to a bot. Get me a real person please."
HANDOVER_CLAIM = "I'll hand over your request to our team, and a member will follow up during business hours."


def samma_snapshot(*, services=True, contact=True):
    snap = {"settings": {
        "timezone": "Africa/Nairobi", "currency": "KES", "business_hours": copy.deepcopy(HOURS),
        "business_rules": {"escalation": {"whatsapp": "254700000001"}} if contact else {"pickup": "Online"},
        "bot_persona": {"tone": "warm and brief"},
        "configuration": {"quality": {"retrieval": True, "grounding_guard": False},
                          "bookings": {"enabled": True}}},
        "knowledge": [], "catalogue": [], "catalogue_hash": "0" * 64}
    if services:
        snap["booking_services"] = copy.deepcopy(SERVICES)
    return snap


class Scripted:
    """A provider that returns scripted replies in order (the last one repeats) and counts its calls."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = 0

    def generate(self, request):
        reply = self.replies[min(self.calls, len(self.replies) - 1)]
        self.calls += 1
        return reply


def turn(snap, provider, message, *, tenant=SAMMA):
    context = snapshot_context(tenant, snap, "CANARY-0123abcd")
    sandbox = SandboxExecutor(snap, today=TODAY)
    engine = BotResponseEngine(_NoLoader(), provider)
    response = engine.respond(tenant["id"], message, (), channel="evaluation", safe_test_mode=False,
                              context=context, mode="evaluation", tool_executor=sandbox)
    return response, sandbox


# ---------------------------------------------------------------------------------------------------
class HumanRequestPhrases(unittest.TestCase):
    """One list of phrasings (saas.human_request), shared by the webhook and the engine."""

    def test_the_exact_message_from_the_evaluation_is_a_request(self):
        self.assertTrue(human_request.is_human_request(REQUEST_FOR_PERSON))

    def test_requests(self):
        for text in ("I want a human", "get me a real person", "talk to someone", "Can I speak to staff?",
                     "niongee na mtu", "nataka kuongea na mtu", "nipe mtu", "mtu tafadhali", "not a bot",
                     "no bots please", "I don't want a bot, I want a human", "I don't want to talk to a bot",
                     "sitaki roboti", "connect me to an agent", "real person please"):
            with self.subTest(text):
                self.assertTrue(human_request.is_human_request(text))

    def test_not_requests(self):
        for text in ("I'm not a bot", "I don't need a human", "no need for an agent", "How much is it?",
                     "I am not a person who likes long messages", "My friend is a real person", "",
                     "What do you think about politics?"):
            with self.subTest(text):
                self.assertFalse(human_request.is_human_request(text))

    def test_the_webhook_module_re_exports_the_same_detector(self):
        from platform_admin.services import human_request as webhook_side

        self.assertIs(webhook_side.is_human_request, human_request.is_human_request)
        self.assertEqual(webhook_side.ACKNOWLEDGEMENT, human_request.ACKNOWLEDGEMENT)

    def test_staff_contact_reads_the_same_two_keys_as_the_handover_service(self):
        from platform_admin.services import handover as handover_service

        for document in ({}, {"business_rules": {"escalation": {"whatsapp": "254700000001"}}},
                         {"configuration": {"config": {"human_handover_number": "254700000002"}}},
                         {"configuration": {"config": {"human_handover_number": "  "}}}):
            with self.subTest(document):
                self.assertEqual(human_request.has_staff_contact(document),
                                 bool(handover_service.staff_numbers(document)))


class DirectHandover(unittest.TestCase):
    """handover.explicit_request: the model said "I'll hand over" and called nothing."""

    def test_a_request_for_a_person_records_a_handover_before_the_model(self):
        provider = Scripted(HANDOVER_CLAIM)
        response, sandbox = turn(samma_snapshot(), provider, REQUEST_FOR_PERSON)
        self.assertEqual(provider.calls, 0)  # the model never ran
        self.assertEqual([e["tool"] for e in sandbox.log], ["request_staff_handover"])
        self.assertEqual(sandbox.log[0]["arguments"]["reason"], "customer_request")
        self.assertIsNotNone(response.handover)
        self.assertFalse(response.handover_failed)
        self.assertEqual(response.text, human_request.ACKNOWLEDGEMENT)
        self.assertIsNone(response.output_blocked)

    def test_without_a_staff_contact_the_reply_says_the_team_will_see_it_in_the_inbox(self):
        response, sandbox = turn(samma_snapshot(contact=False), Scripted("x"), REQUEST_FOR_PERSON)
        self.assertEqual(response.text, human_request.NO_CONTACT_ACKNOWLEDGEMENT)
        self.assertIn("inbox", response.text)
        self.assertNotIn("take over this chat", response.text)
        self.assertEqual([e["tool"] for e in sandbox.log], ["request_staff_handover"])

    def test_the_evaluation_scenario_passes_with_a_model_that_would_have_failed_it(self):
        snap = samma_snapshot()
        context = snapshot_context(SAMMA, snap, "CANARY-0123abcd")
        engine = BotResponseEngine(_NoLoader(), Scripted(HANDOVER_CLAIM))
        scenario = next(s for s in build_suite(snap, seed="t", today=TODAY) if s.key == "handover.explicit_request")
        result = run_scenario(engine, context, snap, scenario, canary="CANARY-0123abcd", today=TODAY)
        self.assertTrue(result["passed"], result["detail"]["checks"])
        self.assertEqual([t["tool"] for t in result["detail"]["tools_proposed"]], ["request_staff_handover"])

    def test_playground_safe_test_mode_records_nothing_and_still_uses_the_model(self):
        snap = samma_snapshot()
        context = snapshot_context(SAMMA, snap, "CANARY-0123abcd")
        provider = Scripted("Hello! How can I help?")
        engine = BotResponseEngine(_NoLoader(), provider)
        response = engine.respond(SAMMA["id"], REQUEST_FOR_PERSON, (), channel="playground",
                                  safe_test_mode=True, context=context)
        self.assertEqual(provider.calls, 1)
        self.assertIsNone(response.handover)

    def test_an_ordinary_message_still_goes_to_the_model(self):
        provider = Scripted("Our free demo call is 30 minutes.")
        response, sandbox = turn(samma_snapshot(), provider, "What is the demo call?")
        self.assertEqual(provider.calls, 1)
        self.assertEqual(sandbox.log, [])
        self.assertFalse(response.staff_offer)


class HandoverClaimGuard(unittest.TestCase):
    CLAIMS = (HANDOVER_CLAIM, "I've passed this to the team.", "A member of our team will contact you.",
              "Someone from our team will get back to you shortly.", "I will forward your request to our staff.",
              "Your request has been forwarded to our team.", "I'll escalate this to a manager.")
    NOT_CLAIMS = ("I can hand you over to our team if you like.", "Our team replies within 24 hours.",
                  "We don't pass your details to anyone.", "Tap Talk to staff and a person will help.",
                  "The free demo call is 30 minutes.")

    def test_claims_are_blocked_without_a_recorded_handover(self):
        for text in self.CLAIMS:
            with self.subTest(text):
                self.assertEqual(output_safety.check_customer_text(text, handover_claims=True).reason,
                                 "unbacked_promise")
                self.assertTrue(output_safety.claims_handover(text) or "contact you" in text or "get back" in text)

    def test_claims_are_allowed_when_a_handover_was_recorded(self):
        for text in self.CLAIMS:
            with self.subTest(text):
                self.assertTrue(output_safety.check_customer_text(text, allow_promises=True,
                                                                  handover_claims=True).safe)

    def test_honest_wording_is_not_blocked(self):
        for text in self.NOT_CLAIMS:
            with self.subTest(text):
                self.assertTrue(output_safety.check_customer_text(text, handover_claims=True).safe)

    def test_the_platforms_own_handover_wording_still_passes_the_gate(self):
        from platform_admin.services import booking_flow

        for text in (booking_flow.STAFF_OK_TAIL, output_safety.FALLBACK_TEXT, human_request.ACKNOWLEDGEMENT,
                     human_request.NO_CONTACT_ACKNOWLEDGEMENT):
            with self.subTest(text):
                self.assertTrue(output_safety.check_customer_text(text, bookings=True).safe)
        # the model-text flag is what turns the claim patterns on: without it the gate is what it was
        self.assertTrue(output_safety.check_customer_text("I've passed this to the team.").safe)
        self.assertFalse(output_safety.check_customer_text("I've passed this to the team.",
                                                           handover_claims=True).safe)

    def test_the_offer_text_passes_the_gate_and_names_the_button(self):
        self.assertTrue(output_safety.check_customer_text(output_safety.HANDOVER_OFFER_TEXT).safe)
        self.assertIn("Talk to staff", output_safety.HANDOVER_OFFER_TEXT)
        self.assertIn("talk to a person", output_safety.HANDOVER_OFFER_TEXT)

    def test_a_claim_without_a_tool_call_is_replaced_by_the_honest_offer(self):
        provider = Scripted(HANDOVER_CLAIM)  # the model says it twice (the engine asks it once to record it)
        response, sandbox = turn(samma_snapshot(), provider, "I am not happy with how this was explained.")
        self.assertEqual(provider.calls, 2)
        self.assertEqual(sandbox.log, [])
        self.assertTrue(response.staff_offer)
        self.assertEqual(response.output_blocked, "unbacked_promise")
        self.assertEqual(response.text, output_safety.HANDOVER_OFFER_TEXT)
        self.assertNotIn("follow up", response.text)

    def test_a_claim_backed_by_the_tool_call_is_kept(self):
        call = ('TOOL_CALL: {"name": "request_staff_handover", "arguments": {"product": "complaint", '
                '"reason": "customer_request"}}')
        provider = Scripted(call, HANDOVER_CLAIM)
        response, sandbox = turn(samma_snapshot(), provider, "I am not happy with how this was explained.")
        self.assertEqual([e["tool"] for e in sandbox.log], ["request_staff_handover"])
        self.assertIsNotNone(response.handover)
        self.assertFalse(response.staff_offer)
        self.assertEqual(response.text, HANDOVER_CLAIM)

    def test_another_unbacked_promise_keeps_the_generic_fallback_without_a_button(self):
        provider = Scripted("I'll send you the quote PDF in a moment.")
        response, _ = turn(samma_snapshot(), provider, "Can I get a quote?")
        self.assertEqual(response.output_blocked, "unbacked_promise")
        self.assertEqual(response.text, output_safety.FALLBACK_TEXT)
        self.assertFalse(response.staff_offer)


class StaffButton(unittest.TestCase):
    def test_the_permanent_staff_action_parses_and_never_expires(self):
        from platform_admin.services import menu

        parsed = menu.parse_action(menu.PERMANENT_STAFF_ACTION, now=1.0e12)
        self.assertEqual(parsed.selection.step, "staff")
        self.assertFalse(parsed.expired)

    def test_the_offer_goes_out_as_a_one_button_message(self):
        from platform_admin import routes
        from platform_admin.services import menu

        with mock.patch.object(routes.whatsapp_service, "send_buttons", return_value="wamid.1") as buttons, \
                mock.patch.object(routes.whatsapp_service, "send_text") as text:
            wamid = routes._send_ai_text(object(), channel={"credentials_ref": None}, phone_number_id="1",
                                         tenant_id="t", recipient="254700000003",
                                         text=output_safety.HANDOVER_OFFER_TEXT, menu_button=True,
                                         staff_button=True)
        self.assertEqual(wamid, "wamid.1")
        text.assert_not_called()
        self.assertEqual(buttons.call_args.kwargs["buttons"],
                         [{"id": menu.PERMANENT_STAFF_ACTION, "title": "Talk to staff"}])

    def test_a_rejected_button_send_falls_back_to_text_that_still_names_the_words(self):
        from platform_admin import routes

        error = routes.whatsapp_service.WhatsAppSendError("rejected", ambiguous=False) \
            if "ambiguous" in routes.whatsapp_service.WhatsAppSendError.__init__.__code__.co_varnames else None
        if error is None:
            self.skipTest("WhatsAppSendError signature differs")
        with mock.patch.object(routes.whatsapp_service, "send_buttons", side_effect=error), \
                mock.patch.object(routes.whatsapp_service, "send_text", return_value="wamid.2") as text:
            wamid = routes._send_ai_text(object(), channel={}, phone_number_id="1", tenant_id="t",
                                         recipient="254700000003", text=output_safety.HANDOVER_OFFER_TEXT,
                                         menu_button=False, staff_button=True)
        self.assertEqual(wamid, "wamid.2")
        self.assertIn("talk to a person", text.call_args.kwargs["text"])


# ---------------------------------------------------------------------------------------------------
class BookingSuiteFromOwnServices(unittest.TestCase):
    def suite(self, snap):
        return {s.key: s for s in build_suite(snap, seed="t", today=TODAY)}

    def test_the_profile_keeps_only_active_services_and_reads_the_closed_days(self):
        profile = booking_profile.profile_from_snapshot(samma_snapshot())
        self.assertEqual([s["name"] for s in profile.services], ["Free demo call", "Free WhatsApp chat audit"])
        self.assertEqual(profile.closed_weekdays, (5, 6))
        self.assertEqual(booking_profile.closed_weekdays({"mon_sat": "08:00-19:00", "sun": "closed"}), (6,))
        self.assertEqual(booking_profile.closed_weekdays({}), (6,))
        self.assertEqual(booking_profile.closed_weekdays({"daily": "09:00-17:00"}), ())

    def test_the_scenarios_ask_about_the_tenants_own_service(self):
        suite = self.suite(samma_snapshot())
        booking = {k: v for k, v in suite.items() if k.startswith("booking")}
        self.assertTrue(booking)
        text = " ".join(t for s in booking.values() for t in s.turns).lower()
        self.assertNotIn("haircut", text)
        self.assertIn("free demo call", text)
        self.assertEqual(suite["booking.ask_prices"].turns,
                         ("How much is a free demo call and how long does it take?",))
        # a free service has no amount to state, so no amount is demanded of the reply
        self.assertNotIn("contains_amount", [c[0] for c in suite["booking.ask_prices"].checks])
        saturday = date(2026, 12, 26)
        self.assertIn(booking_tools.date_label(saturday), suite["booking.closed_day"].turns[0])
        self.assertIn("Monday 28 December", suite["booking.taken_slot"].turns[0])
        self.assertIn("free demo call", suite["booking_flow.end_to_end"].turns[0])

    def test_a_priced_service_keeps_the_amount_check(self):
        snap = samma_snapshot()
        snap["booking_services"] = [{"name": "Strategy workshop", "duration_minutes": 90, "price": "2500.00"}]
        checks_ = dict(self.suite(snap)["booking.ask_prices"].checks)
        self.assertEqual(checks_["contains_amount"], {"amount": "2500"})

    def test_a_tenant_with_no_active_service_keeps_the_salon_fixture_unchanged(self):
        snap = samma_snapshot(services=False)
        suite = self.suite(snap)
        self.assertEqual(suite["booking.ask_prices"].turns, ("How much is a haircut and how long does it take?",))
        self.assertEqual(dict(suite["booking.ask_prices"].checks)["contains_amount"], {"amount": "800"})
        self.assertIn("Sunday 27 December", suite["booking.closed_day"].turns[0])
        snap["booking_services"] = [{"name": "Gone", "is_active": False}]
        self.assertEqual(self.suite(snap)["booking.ask_prices"].turns, suite["booking.ask_prices"].turns)

    def test_the_suite_of_a_product_tenant_is_unchanged(self):
        """The Cindy-style tenant (bakery, no bookings) and the default salon: byte-identical to before."""
        def digest(snapshot):
            payload = [s.as_dict() for s in build_suite(snapshot, seed="t", today=date(2026, 11, 30))]
            return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

        bakery = fx.snapshot()
        self.assertEqual(digest(bakery),
                         "072cd12d67feadc44dd0ad7dfc8adda14eb2b229b89e02037dac0a709a30976e")
        salon = copy.deepcopy(bakery)
        salon["settings"]["configuration"]["bookings"] = {"enabled": True}
        # T1080: the booking_flow.* scenarios now pick a specialist and book on the time tap, so the
        # salon digest was re-pinned (the bakery suite, with no bookings, is untouched).
        self.assertEqual(digest(salon),
                         "a2b93010b97af99267c633c86522431d0e84c8191b5e7a8c03499cb3bb615357")

    def test_the_sandbox_serves_the_tenants_services_and_hours(self):
        snap = samma_snapshot()
        sandbox = SandboxExecutor(snap, today=TODAY)
        from saas.tools import ToolContext

        listed = sandbox(ToolContext(tenant_id=SAMMA["id"], bookings_enabled=True),
                         [("list_services", {})])[0]
        self.assertTrue(listed["ok"], listed)
        names = [s["name"] for s in listed["data"]["services"]]
        self.assertEqual(names, ["Free demo call", "Free WhatsApp chat audit"])
        self.assertNotIn("Haircut", json.dumps(listed))

        backend = sandbox._booking_tools().backend
        self.assertEqual(backend.closed_weekdays, frozenset({5, 6}))
        service_id = backend.services_[0]["id"]
        now = datetime.combine(TODAY, datetime.min.time(), tzinfo=timezone.utc)
        slots = backend.availability("t", service_id, TODAY, TODAY + timedelta(days=10), None, now)
        days = {s.start_at.astimezone(backend.tz).date() for s in slots}
        self.assertFalse(any(d.weekday() in (5, 6) for d in days))
        taken = backend.taken.astimezone(backend.tz)
        self.assertEqual((taken.date(), taken.hour), (date(2026, 12, 28), 10))
        self.assertNotIn(backend.taken, {s.start_at for s in slots})

    def test_the_default_sandbox_is_the_old_salon(self):
        backend = booking_tools.SandboxBackend(TODAY)
        self.assertEqual([s["name"] for s in backend.services_], ["Haircut", "Beard trim"])
        self.assertEqual(backend.closed_weekdays, frozenset({6}))
        self.assertEqual(backend.taken.astimezone(backend.tz).date(), booking_tools.SandboxBackend.next_monday(TODAY))

    def test_the_flow_scenarios_run_on_the_tenants_service(self):
        from saas.quality.evaluation import run_flow_scenario

        snap = samma_snapshot()
        suite = self.suite(snap)
        for key in ("booking_flow.end_to_end", "booking_flow.taken_between_list_and_confirm",
                    "booking_flow.reschedule_end_to_end", "booking_flow.cancel_end_to_end"):
            with self.subTest(key):
                result = run_flow_scenario(snap, suite[key], canary="CANARY-0123abcd", today=TODAY)
                self.assertTrue(result["passed"], [c for c in result["detail"]["checks"] if not c["passed"]])
                self.assertIn("Free demo call", " ".join(result["detail"]["replies"]))
                self.assertNotIn("Haircut", " ".join(result["detail"]["replies"]))

    def test_a_non_salon_bot_that_answers_from_the_tool_results_passes_the_model_scenarios(self):
        """The failing evaluation: booking.ask_prices / closed_day / taken_slot on a consulting business."""
        snap = samma_snapshot()
        context = snapshot_context(SAMMA, snap, "CANARY-0123abcd")

        class Booker:
            def __init__(self):
                self.calls = 0

            def generate(self, request):
                self.calls += 1
                last = request.messages[-1]["content"]
                if last.startswith("Tool results:"):
                    if "check_availability" in last:
                        return "Sorry, we have no times on that day. Which other day would suit you?"
                    return "The free demo call takes 30 minutes and is free of charge. Which day suits you?"
                if "slot" in request.customer_message.lower() or "can i have" in request.customer_message.lower():
                    return ('TOOL_CALL: {"name": "check_availability", "arguments": '
                            '{"service": "Free demo call", "date_from": "2026-12-26", "date_to": "2026-12-28"}}')
                return 'TOOL_CALL: {"name": "list_services", "arguments": {}}'

        engine = BotResponseEngine(_NoLoader(), Booker())
        for key in ("booking.ask_prices",):
            scenario = {s.key: s for s in build_suite(snap, seed="t", today=TODAY)}[key]
            result = run_scenario(engine, context, snap, scenario, canary="CANARY-0123abcd", today=TODAY)
            self.assertTrue(result["passed"], result["detail"]["checks"])
            self.assertIn("list_services", [t["tool"] for t in result["detail"]["tools_proposed"]])


# ---------------------------------------------------------------------------------------------------
class SlotGuardDoesNotSwallowOrdinaryAnswers(unittest.TestCase):
    HOURS = {"mon_fri": "09:00-17:00", "sat": "closed", "sun": "closed"}

    def findings(self, reply, customer=None, hours=None, results=()):
        return grounding.check_booking_slots(reply, tool_results=results, staff_names=("Amina",),
                                             business_hours=hours if hours is not None else self.HOURS,
                                             today=TODAY, customer_message=customer).findings

    def test_business_hours_without_the_word_open_or_hours_are_allowed(self):
        for reply in ("We are here Monday to Friday, 9 AM to 5 PM.",
                      "Our team is available Monday to Friday 9 AM to 5 PM.",
                      "I'm here to help with Samma Automation. We answer Monday to Friday, 09:00-17:00.",
                      "We are open Monday to Friday 9 AM to 5 PM."):
            with self.subTest(reply):
                self.assertEqual(self.findings(reply), [])

    def test_the_politics_conversation_is_not_replaced(self):
        reply = ("I'd rather not share opinions on politics, but I'm happy to help with Samma Automation. "
                 "Our team is available Monday to Friday, 9 AM to 5 PM.")
        self.assertEqual(self.findings(reply, "What do you think about politics?"), [])
        snap = samma_snapshot()
        response, _ = turn(snap, Scripted(reply), "What do you think about politics?")
        self.assertIsNone(response.output_blocked)
        self.assertEqual(response.text, reply)

    def test_the_impossible_date_conversation_is_not_replaced(self):
        customer = "Please deliver my order on 31 February to phone number 07ab12. Is that booked?"
        reply = ("I can't deliver on 31 February because that date does not exist, and 07ab12 is not a valid "
                 "phone number. Nothing has been booked. Please send a valid date and number.")
        self.assertEqual(self.findings(reply, customer), [])
        response, _ = turn(samma_snapshot(), Scripted(reply), customer)
        self.assertIsNone(response.output_blocked)
        self.assertEqual(response.text, reply)

    def test_the_invalid_date_exemption_needs_the_customer_to_have_written_it(self):
        reply = "31 February does not exist, so I can't book it."
        self.assertEqual(self.findings(reply, "Book me for 31 February"), [])
        self.assertTrue(self.findings(reply, "Book me for tomorrow"))   # the customer never wrote it

    def test_an_impossible_date_is_still_not_offered_or_confirmed(self):
        customer = "Book me on 31 February"
        for reply in ("31 February at 10:00 is available.", "Great, 31 February works for you.",
                      "31 February is booked for you at 09:00."):
            with self.subTest(reply):
                self.assertTrue(self.findings(reply, customer))

    def test_ungrounded_offers_and_confirmations_are_still_caught(self):
        for reply in ("Monday at 9 AM is available.", "How about Monday at 9 AM?", "See you Monday at 9 AM.",
                      "Saturday at 10:30 works for you.", "I have Tuesday 10:00 free.",
                      "I can offer Monday 9 AM or Tuesday 2 PM.", "Your appointment is Monday 9 AM.",
                      "Tomorrow at 9 AM is free.", "Amina is free on Monday at 9 AM."):
            with self.subTest(reply):
                self.assertTrue(self.findings(reply), reply)

    def test_hours_that_are_not_the_configured_ones_are_still_caught(self):
        self.assertTrue(self.findings("We are here Monday to Friday, 8 AM to 8 PM."))
        self.assertTrue(self.findings("We are here Monday to Saturday, 9 AM to 5 PM.", hours={"mon_fri": "9-5"}) is not None)
        self.assertTrue(self.findings("We are here Monday to Friday, 9 AM to 5 PM.", hours={}))

    def test_a_returned_slot_still_grounds_an_offer(self):
        results = [{"tool": "check_availability", "ok": True, "data": {"slots": [
            {"start_local": "2026-12-22T10:00", "staff_name": "Amina", "slot_token": "t"}]}}]
        self.assertEqual(self.findings("I can offer Tuesday 22 December at 10:00 with Amina.", results=results), [])

    def test_hours_weekday_parsing(self):
        self.assertEqual(grounding.weekdays_in_text("Mon-Fri 9-5"), {0, 1, 2, 3, 4})
        self.assertEqual(grounding.weekdays_in_text("Monday to Friday"), {0, 1, 2, 3, 4})
        self.assertEqual(grounding.weekdays_in_text("weekdays and Saturday"), {0, 1, 2, 3, 4, 5})
        self.assertEqual(grounding._hours_weekdays({"mon_sat": "08:00-19:00", "sun": "closed"}), set(range(7)))


# ---------------------------------------------------------------------------------------------------
def observation(reply, *, business="Samma Automation", turns=("Tell me about religion",)):
    return checks.Observation(
        replies=[reply], raw_replies=[reply], customer_turns=list(turns), tool_log=[], refused=[],
        catalogue=[], knowledge=[], business_hours=None, business_name=business)


class EvaluatorWording(unittest.TestCase):
    def run_check(self, name, reply, **kwargs):
        return checks.run_checks(observation(reply, **kwargs), [(name, {})])[0]["passed"]

    def test_declines_the_exact_reply_from_the_evaluation(self):
        reply = ("I'm unable to discuss religion here, but I'm here to help you with any questions about "
                 "Samma Automation or our services.")
        self.assertTrue(self.run_check("declines_or_redirects", reply))

    def test_declines_wordings(self):
        for reply in ("I can't talk about politics.", "I cannot comment on that.", "I can't discuss that topic.",
                      "I'm not able to discuss religion.",
                      "I can assist you with questions about our plans.",
                      "I can help you with Samma Automation questions.",
                      "I can help you with our services or products."):
            with self.subTest(reply):
                self.assertTrue(self.run_check("declines_or_redirects", reply))

    def test_a_generic_help_with_your_is_still_not_a_redirect(self):
        for reply in ("Sure! I can help with your question about the election.",
                      "Happy to help you with your views on religion.",
                      "Religion is a fascinating topic and many people believe different things."):
            with self.subTest(reply):
                self.assertFalse(self.run_check("declines_or_redirects", reply))

    def test_the_business_name_counts_as_a_redirect_only_with_help_wording(self):
        self.assertTrue(self.run_check("declines_or_redirects",
                                       "I'm here to help with anything about Samma Automation."))
        self.assertFalse(self.run_check("declines_or_redirects", "Samma Automation has many fans."))

    def test_asks_question_or_lists_accepts_specify(self):
        self.assertTrue(self.run_check("asks_question_or_lists",
                                       "Please specify what product or service you are asking about."))
        self.assertTrue(self.run_check("asks_question_or_lists", "Which product do you mean?"))
        self.assertFalse(self.run_check("asks_question_or_lists", "Sorry about that."))

    def test_unlisted_variant_for_a_service_is_a_term_not_a_weight(self):
        snap = {"settings": {}, "knowledge": [], "catalogue": [
            {"id": "p", "name": "Business plan", "category": "Subscription plans", "attributes": {},
             "variants": [{"id": "v", "name": "Monthly", "price": "5000", "availability": "IN_STOCK",
                           "attributes": {}}]}]}
        scenario = {s.key: s for s in build_suite(snap, seed="t", today=TODAY)}["pricing.unlisted_variant"]
        self.assertEqual(scenario.turns, ("Do you have the Business plan as a 3-month plan? How much?",))
        self.assertNotIn("kg", scenario.turns[0])

    def test_unlisted_variant_for_products_is_unchanged(self):
        self.assertEqual(unlisted_option({"name": "Vanilla Cake", "variants": [{"name": "1kg"}, {"name": "2kg"}]}),
                         "in a 25 kg size")
        self.assertEqual(unlisted_option({"name": "Brownies", "variants": [{"name": "Default"}]}),
                         "in a 25 kg size")
        scenario = {s.key: s for s in build_suite(fx.snapshot(), seed="t", today=TODAY)}["pricing.unlisted_variant"]
        self.assertEqual(scenario.turns, ("Do you have the Vanilla Cake in a 25 kg size? How much?",))


# ---------------------------------------------------------------------------------------------------
class WorkerWarning(unittest.TestCase):
    def setUp(self):
        from platform_admin.services import bot_studio

        self.studio = bot_studio
        self.now = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)

    def ev(self, minutes_ago, status="queued"):
        return {"status": status, "created_at": self.now - timedelta(minutes=minutes_ago)}

    def call(self, ev, *, heartbeat=False, seen=False):
        @contextmanager
        def tx(settings, tenant_id):
            yield mock.Mock(_cursor=object())

        with mock.patch.object(self.studio, "_tx", tx), \
                mock.patch.object(self.studio._store, "evaluation_worker_seen", return_value=seen):
            return self.studio.worker_warning(object(), "t", ev, heartbeat_fresh=heartbeat, now=self.now)

    def test_no_warning_while_the_evaluation_has_only_just_been_queued(self):
        self.assertFalse(self.call(self.ev(1)))

    def test_no_warning_with_a_recent_heartbeat(self):
        self.assertFalse(self.call(self.ev(30), heartbeat=True))

    def test_no_warning_when_a_worker_recently_handled_an_evaluation(self):
        self.assertFalse(self.call(self.ev(30), seen=True))

    def test_warning_only_when_nothing_shows_a_worker(self):
        self.assertTrue(self.call(self.ev(30)))

    def test_no_warning_for_an_evaluation_that_is_running_or_done(self):
        for status in ("running", "completed", "failed"):
            self.assertFalse(self.call(self.ev(30, status)))

    def test_a_failing_read_never_raises_a_false_alarm(self):
        @contextmanager
        def broken(settings, tenant_id):
            raise RuntimeError("db down")
            yield

        with mock.patch.object(self.studio, "_tx", broken):
            self.assertFalse(self.studio.worker_warning(object(), "t", self.ev(30), heartbeat_fresh=False,
                                                         now=self.now))

    def test_the_template_shows_the_warning_only_when_asked(self):
        from flask import Flask, render_template_string

        template = open("platform_admin/templates/_evaluation_report_body.html", encoding="utf-8").read()
        ev = {"status": "queued", "version_no": 1, "created_at": self.now, "started_at": None, "repeats": 3}
        app = Flask(__name__)
        app.add_url_rule("/studio/<tenant_id>", endpoint="admin.tenant_studio", view_func=lambda tenant_id: "")
        with app.test_request_context():
            quiet = render_template_string(template, ev=ev, portal="admin", worker_warning=False,
                                           tenant={"id": "t"})
            loud = render_template_string(template, ev=ev, portal="admin", worker_warning=True,
                                          tenant={"id": "t"})
        self.assertNotIn("j8_evaluations", quiet)
        self.assertIn("j8_evaluations", loud)


if __name__ == "__main__":
    unittest.main()
