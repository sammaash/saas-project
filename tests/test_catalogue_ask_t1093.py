"""T1093: ask with a tap-to-choose list when a product request is missing a detail.

Three layers:

* ``MatcherTests`` / ``PlanTests`` -- database-free: the deterministic reading of the customer's
  words against a catalogue, and what is asked (or not) for each case;
* ``ToolGateTests`` -- the handover tool asks the host before it records a product handover;
* ``CatalogueAskWebhookDbTests`` -- the real webhook, the real bot engine (a scripted model that
  records a handover, as the live model did), the real catalogue and database (skipped without
  ``SAAS_TEST_DATABASE_URL``): list -> tap -> quantity -> Get quotation, handover rows and staff alerts,
  repeats, paused chats, tenant isolation.

Every phone number is a made-up digit string and every WhatsApp send is patched: nothing is sent.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import unittest
import uuid
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

from platform_admin.app import create_app
from platform_admin.config import Settings
from platform_admin.services import catalogue_ask as ask
from platform_admin.services import catalogue_match as match
from platform_admin.services import menu

try:
    from .saas_test_support import (
        TENANT_ONE_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
        _connect,
        app_backend_test_url,
    )
except ImportError:  # discovery inside the tests directory
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_ID,
        TENANT_TWO_ID,
        SaasDatabaseTestCase,
        _connect,
        app_backend_test_url,
    )

LR = ["2006 to 2011 Left", "2006 to 2011 Right", "2012 to 2018 Left", "2012 to 2018 Right"]


def _id(kind: int, n: int) -> str:
    return f"{kind:08d}-0000-4000-8000-{n:012d}"


def _product(n, name, options, category="Car parts", *, active=True):
    return {
        "id": _id(1, n), "name": name, "category": category, "is_active": active,
        "variants": [
            {"id": _id(2, n * 100 + j), "name": option, "price": 4500 + j * 100,
             "availability": "IN_STOCK", "is_active": True}
            for j, option in enumerate(options)
        ],
    }


CATALOGUE = [
    _product(1, "Toyota Axio headlamp", LR),
    _product(2, "Toyota Axio side mirror", ["2006-2011 Left", "2006-2011 Right"]),
    _product(3, "Toyota Axio grille", ["2012 to 2018"]),
    _product(4, "Toyota Premio headlamp", LR),
    _product(5, "Chocolate cake", ["1 kg", "2 kg"], "Cakes"),
    _product(6, "Black Forest", ["1 kg", "2 kg"], "Cakes"),
    _product(7, "Hidden headlamp", LR, active=False),
]


class MatcherTests(unittest.TestCase):
    def kind(self, text, catalogue=CATALOGUE):
        return match.decide(text, catalogue)

    def names(self, decision):
        return [o["name"] for o in decision.options]

    def test_the_reported_message_lists_exactly_the_options_covering_the_year(self):
        decision = self.kind("Headlamp toyota axio 2013")
        self.assertEqual(decision.kind, "options")
        self.assertEqual(decision.products[0]["name"], "Toyota Axio headlamp")
        self.assertEqual(self.names(decision), ["2012 to 2018 Left", "2012 to 2018 Right"])

    def test_a_complete_request_is_left_to_the_ai(self):
        for text in ("Toyota Axio headlamp 2013 left", "toyota axio headlamp 2013 RIGHT please",
                     "axio headlight 2013 lh", "chocolate cake 2kg", "Chocolate cake 2 kg",
                     "toyota axio grille 2014"):
            self.assertEqual(self.kind(text).kind, "single", text)

    def test_a_part_without_a_car_lists_the_fitting_products(self):
        decision = self.kind("headlamp")
        self.assertEqual(decision.kind, "products")
        self.assertEqual([p["name"] for p in decision.products],
                         ["Toyota Axio headlamp", "Toyota Premio headlamp"])  # not the hidden one

    def test_a_car_without_a_part_lists_that_cars_parts(self):
        decision = self.kind("Axio 2013")
        self.assertEqual(decision.kind, "products")
        self.assertEqual([p["name"] for p in decision.products],
                         ["Toyota Axio headlamp", "Toyota Axio grille"])  # the mirror ends 2011

    def test_more_than_nine_products_ask_one_short_question(self):
        many = [_product(n, f"Toyota Model{n} headlamp", LR) for n in range(10, 22)]
        decision = self.kind("headlamp", many)
        self.assertEqual(decision.kind, "ask_detail")
        self.assertEqual(len(decision.examples), 3)
        self.assertTrue(all("headlamp" not in e.lower() for e in decision.examples))

    def test_a_year_nothing_covers_names_the_ranges_that_exist(self):
        decision = self.kind("Headlamp Axio 2021")
        self.assertEqual(decision.kind, "year_gap")
        self.assertEqual(decision.ranges, ("2006 to 2011", "2012 to 2018"))
        self.assertEqual(decision.years, (2021,))

    def test_year_ranges_are_read_in_every_common_spelling(self):
        for name, low, high in (("2012 to 2018 Left", 2012, 2018), ("2012-2018", 2012, 2018),
                                ("2012 – 2018 R", 2012, 2018), ("2012/2018", 2012, 2018),
                                ("2018 to 2012", 2012, 2018)):
            (found,) = match.year_ranges(name)
            self.assertEqual((found.low, found.high), (low, high), name)
        (open_range,) = match.year_ranges("2015 onwards")
        self.assertTrue(open_range.covers(2030))
        self.assertEqual(match.year_ranges("1 kg"), ())

    def test_a_year_never_selects_an_option_outside_its_range(self):
        for year in range(2006, 2012):
            decision = self.kind(f"axio headlamp {year}")
            self.assertTrue(all("2006 to 2011" in n for n in self.names(decision)), year)
        for year in (2012, 2018):
            decision = self.kind(f"axio headlamp {year}")
            self.assertTrue(all("2012 to 2018" in n for n in self.names(decision)), year)

    def test_nothing_in_the_catalogue_is_handed_over_as_before(self):
        for text in ("Side mirror for Honda Fit 2015", "2 Black Forest and a unicorn cake",
                     "unicorn cake", "hello there", "what time do you open", "left", "2013",
                     "Premio side mirror", "hidden headlamp"):
            self.assertEqual(self.kind(text).kind, "none", text)

    def test_two_products_in_one_message_are_not_ours(self):
        self.assertEqual(self.kind("2 Black Forest and 1 chocolate cake").kind, "none")

    def test_sizes_are_options_but_a_plain_number_is_a_quantity(self):
        self.assertEqual(self.kind("chocolate cake").kind, "options")
        self.assertEqual(self.kind("I want 2 chocolate cakes").kind, "options")
        self.assertEqual(self.names(self.kind("2 chocolate cakes")), ["1 kg", "2 kg"])
        self.assertEqual(self.names(self.kind("chocolate cake 2kg")), ["2 kg"])

    def test_plural_and_filler_words_do_not_matter(self):
        self.assertEqual(self.kind("Hi, do you have axio headlamps? How much?").kind, "options")
        self.assertEqual(self.kind("naomba headlamp ya axio 2013").kind, "options")

    def test_messages_that_are_not_product_requests_are_excluded(self):
        for text in ("I want a refund for my axio headlamp", "my order has not arrived",
                     "payment for the axio headlamp, I paid by mpesa", "I want to complain",
                     "where is my order CB-12345", "book an appointment for axio headlamp",
                     "let me speak to the manager", "I want a human", "cancel the headlamp"):
            self.assertTrue(match.is_excluded(text), text)
        for text in ("Headlamp toyota axio 2013", "I want to order an axio headlamp",
                     "how much is a chocolate cake"):
            self.assertFalse(match.is_excluded(text), text)

    def test_inactive_products_and_options_are_never_offered(self):
        catalogue = [_product(1, "Axio headlamp", LR)]
        catalogue[0]["variants"][0]["is_active"] = False
        decision = match.decide("axio headlamp", catalogue)
        self.assertNotIn("2006 to 2011 Left", self.names(decision))
        self.assertEqual(match.decide("axio headlamp", [dict(catalogue[0], is_active=False)]).kind,
                         "none")


def _ctx(document=None):
    return menu.MenuContext(
        settings=Settings(secret_key="s" * 40), tenant_id="tenant-1", wa_id="254700000001",
        document=document if document is not None else {}, channel={"channel_id": "c"},
        phone_number_id="p", customer={"id": "customer-1"}, conversation={"id": "conversation-1"},
        message_id="wamid.in-2")


class PlanTests(unittest.TestCase):
    """What is sent, with the catalogue and the open question faked."""

    def plan(self, text, *, pending=None, menu_on=True, catalogue=CATALOGUE, message_id="wamid.in-2",
             followup_only=False):
        document = {"configuration": {"menu": {"enabled": menu_on}}}
        with patch.object(menu, "_catalogue", return_value=catalogue), \
                patch.object(ask, "read_pending", return_value=pending):
            return ask.plan(_ctx(), text, message_id=message_id, conversation_id="conversation-1",
                            load_document=lambda: document, followup_only=followup_only)

    def test_pre_model_follow_up_hands_over_without_the_model(self):
        pending = self.pending("Headlamp toyota axio 2013")
        for text in ("not sure", "any", "dunno"):
            result = self.plan(text, pending=pending, followup_only=True)
            self.assertEqual(result.action, "handover", text)
            self.assertIn(text, result.handover["details"]["customer_said"])

    def test_pre_model_follow_up_leaves_everything_else_to_the_ai(self):
        pending = self.pending("Headlamp toyota axio 2013")
        # no open question: nothing is touched, even a request the gate would act on later
        self.assertEqual(self.plan("Headlamp toyota axio 2013", followup_only=True).action, "pass")
        self.assertEqual(self.plan("not sure", followup_only=True).action, "pass")
        # settles it (the AI answers), a new request, an unrelated question, a complaint
        self.assertEqual(self.plan("left", pending=pending, followup_only=True).action, "answer")
        for text in ("chocolate cake", "Honda Fit side mirror", "what time do you open?",
                     "I want a refund for my axio headlamp"):
            self.assertEqual(self.plan(text, pending=pending, followup_only=True).action, "pass", text)

    @staticmethod
    def pending(words, kind="options", n=1, choices=(), reply_to="wamid.in-1"):
        return ask.Pending(words, kind, n, tuple(choices), reply_to)

    def test_option_list_for_one_product(self):
        result = self.plan("Headlamp toyota axio 2013")
        self.assertEqual(result.action, "reply")
        reply = result.reply
        self.assertEqual(reply.kind, "list")
        self.assertEqual(reply.body, "Which one do you need?")
        rows = reply.sections[0]["rows"]
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["title"] for r in rows], ["2012 to 2018 Left", "2012 to 2018 Right"])
        for row in rows:
            step = menu.parse_action(row["id"]).selection
            self.assertEqual(step.step, "opt")  # a tap continues through the existing option step
        self.assertEqual(result.marker["catalogue_ask"]["n"], 1)
        self.assertEqual(len(result.marker["catalogue_ask"]["choices"]), 2)

    def test_a_product_list_with_a_year_carries_the_year_into_the_tap(self):
        result = self.plan("Axio 2013")
        rows = result.reply.sections[0]["rows"]
        self.assertEqual(result.reply.body, "Which part do you need?")
        self.assertEqual([r["title"] for r in rows], ["Toyota Axio headlamp", "Toyota Axio grille"])
        parsed = menu.parse_action(rows[0]["id"]).selection
        self.assertEqual(menu.split_product_arg(parsed.arg), (_id(1, 1), (2013,)))

    def test_rows_stay_inside_the_whatsapp_limits(self):
        long = [_product(n, f"Toyota Corolla Fielder extra long headlamp assembly {n}",
                         [f"2012 to 2018 Left with a very long descriptive option name number {j}"
                          for j in range(4)]) for n in range(1, 8)]
        for text in ("headlamp", "corolla fielder headlamp assembly 1"):
            result = self.plan(text, catalogue=long)
            self.assertEqual(result.action, "reply")
            rows = result.reply.sections[0]["rows"]
            self.assertLessEqual(len(rows), 10)
            for row in rows:
                self.assertLessEqual(len(row["title"]), 24)
                self.assertLessEqual(len(row["description"]), 72)
                self.assertLessEqual(len(row["id"]), 200)

    def test_menu_off_sends_numbered_text_and_a_number_picks_one(self):
        result = self.plan("Headlamp toyota axio 2013", menu_on=False)
        self.assertEqual(result.reply.kind, "text")
        self.assertIn("1. 2012 to 2018 Left", result.reply.text)
        self.assertIn("2. 2012 to 2018 Right", result.reply.text)
        self.assertNotIn("2006", result.reply.text)
        choices = result.marker["catalogue_ask"]["choices"]
        picked = self.plan("2", pending=self.pending("Headlamp toyota axio 2013", choices=choices),
                           menu_on=False)
        self.assertEqual((picked.action, picked.step, picked.arg),
                         ("choose", "opt", choices[1]["id"]))

    def test_a_number_without_an_open_question_is_an_ordinary_message(self):
        self.assertEqual(self.plan("2").action, "pass")
        pending = self.pending("headlamp", choices=[{"k": "opt", "id": "x"}])
        self.assertEqual(self.plan("5", pending=pending).action, "pass")  # out of range

    def test_the_year_that_was_said_is_remembered_for_a_numbered_product_pick(self):
        result = self.plan("Axio 2013", menu_on=False)
        choices = result.marker["catalogue_ask"]["choices"]
        self.assertEqual(choices[0], {"k": "prod", "id": _id(1, 1), "y": 2013})
        picked = self.plan("1", pending=self.pending("Axio 2013", "products", choices=choices),
                           menu_on=False)
        self.assertEqual((picked.action, picked.product_id, picked.years),
                         ("choose", _id(1, 1), (2013,)))

    def test_year_gap_says_so_and_offers_the_team(self):
        result = self.plan("Headlamp Axio 2021")
        self.assertEqual(result.action, "reply")
        self.assertIsNone(result.marker)  # a plain answer, not a question
        text = result.reply.text
        self.assertIn("2006 to 2011 and 2012 to 2018", text)
        self.assertIn("2021", text)
        self.assertIn("Talk to staff", [b["title"] for b in result.reply.buttons])
        self.assertEqual(result.reply.sections, ())
        off = self.plan("Headlamp Axio 2021", menu_on=False).reply
        self.assertEqual((off.kind, off.buttons), ("text", ()))
        self.assertIn("STAFF", off.text)

    def test_a_follow_up_remembers_what_was_said_and_never_asks_twice(self):
        # "left" completes "Headlamp toyota axio 2013": one option, the AI answers.
        pending = self.pending("Headlamp toyota axio 2013")
        self.assertEqual(self.plan("left", pending=pending).action, "answer")
        # "ok" does not: one handover with everything known, not a second list.
        result = self.plan("not sure", pending=pending)
        self.assertEqual(result.action, "handover")
        handover = result.handover
        self.assertEqual(handover["reason"], "unavailable_variant")
        self.assertEqual(handover["request"], "Toyota Axio headlamp")
        self.assertIn("Headlamp toyota axio 2013", handover["details"]["customer_said"])
        self.assertIn("not sure", handover["details"]["customer_said"])
        self.assertIn("side", handover["details"]["notes"])
        self.assertEqual(handover["details"]["year"], "2013")

    def test_a_second_unsettled_message_after_the_detail_question_is_a_handover(self):
        many = [_product(n, f"Toyota Model{n} headlamp", LR) for n in range(10, 22)]
        first = self.plan("headlamp", catalogue=many)
        self.assertEqual(first.reply.kind, "text")
        self.assertEqual(first.marker["catalogue_ask"]["kind"], "ask_detail")
        pending = self.pending("headlamp", "ask_detail", 1)
        # Narrowed, but still several options: we already asked once, so staff get everything known.
        second = self.plan("model10", pending=pending, catalogue=many)
        self.assertEqual(second.action, "handover")
        self.assertIn("model10", second.handover["details"]["customer_said"])
        again = self.plan("not sure", pending=self.pending("headlamp model10", "options", 2),
                          catalogue=many)
        self.assertEqual(again.action, "handover")

    def test_a_short_answer_that_names_nothing_is_still_unclear(self):
        pending = self.pending("Headlamp toyota axio 2013")
        for text in ("dunno", "idk", "any", "whichever one", "the usual"):
            self.assertEqual(self.plan(text, pending=pending).action, "handover", text)
        # ... but an unrelated question is the customer moving on, not an unclear answer.
        for text in ("what time do you open?", "do you deliver to Westlands tomorrow morning"):
            self.assertEqual(self.plan(text, pending=pending).action, "pass", text)

    def test_a_follow_up_that_names_something_else_is_a_new_request(self):
        pending = self.pending("Headlamp toyota axio 2013")
        result = self.plan("chocolate cake", pending=pending)
        self.assertEqual(result.action, "reply")
        self.assertEqual(result.marker["catalogue_ask"]["n"], 1)
        self.assertEqual(self.plan("Honda Fit side mirror", pending=pending).action, "pass")

    def test_a_redelivery_of_the_asked_message_is_not_a_second_message(self):
        pending = self.pending("Headlamp toyota axio 2013", reply_to="wamid.in-2")
        self.assertEqual(self.plan("Headlamp toyota axio 2013", pending=pending).action,
                         "duplicate")

    def test_what_is_not_ours_passes_untouched(self):
        for text in ("Side mirror for Honda Fit 2015", "2 Black Forest and a unicorn cake",
                     "I want a refund for my axio headlamp", "hello", "x" * 300):
            self.assertEqual(self.plan(text).action, "pass", text)

    def test_one_product_and_one_option_is_answered_not_handed_over(self):
        result = self.plan("Toyota Axio headlamp 2013 left")
        self.assertEqual(result.action, "answer")
        self.assertIn("Toyota Axio headlamp - 2012 to 2018 Left", result.answer)
        self.assertIn("4700", result.answer.replace(",", "").replace(".00", ""))
        self.assertIsNone(result.reply)
        # No price in the catalogue: nothing to answer with, so the handover goes ahead as before.
        unpriced = [dict(CATALOGUE[0], variants=[dict(v, price=None) for v in CATALOGUE[0]["variants"]])]
        self.assertEqual(self.plan("Toyota Axio headlamp 2013 left", catalogue=unpriced).action, "pass")

    def test_ordinary_chat_never_loads_the_settings(self):
        loaded = []
        with patch.object(menu, "_catalogue", return_value=CATALOGUE), \
                patch.object(ask, "read_pending", return_value=None):
            result = ask.plan(_ctx(), "what time do you open", message_id="m",
                              conversation_id="c", load_document=lambda: loaded.append(1) or {})
        self.assertEqual(result.action, "pass")
        self.assertEqual(loaded, [])

    def test_an_unreadable_catalogue_changes_nothing(self):
        self.assertEqual(self.plan("headlamp", catalogue=None).action, "pass")


class MenuYearNarrowingTests(unittest.TestCase):
    """The existing product step only lists the options covering a year the customer gave."""

    def test_prod_step_with_a_year(self):
        ctx = _ctx({"configuration": {"menu": {"enabled": True}}})
        with patch.object(menu, "_catalogue", return_value=CATALOGUE):
            narrowed = menu.handle_action(ctx, menu.make_action("prod", f"{_id(1, 1)}_2013"))
            full = menu.handle_action(ctx, menu.make_action("prod", _id(1, 1)))
        titles = [r["title"] for r in narrowed.sections[0]["rows"]]
        self.assertEqual(titles, ["2012 to 2018 Left", "2012 to 2018 Right"])
        self.assertNotIn("2006", narrowed.text)
        self.assertEqual(len(full.sections[0]["rows"]), 4)  # unchanged without a year

    def test_split_product_arg(self):
        self.assertEqual(menu.split_product_arg(None), (None, ()))
        self.assertEqual(menu.split_product_arg("abc"), ("abc", ()))
        self.assertEqual(menu.split_product_arg("abc_2013"), ("abc", (2013,)))
        self.assertEqual(menu.split_product_arg("abc_13"), ("abc_13", ()))


# --------------------------------------------------------------------------- database

SECRET = "dummy-app-secret"
PHONE_NUMBER_ID = "dev-phone-id-cindy-001"
MARK = "T1093"


def _run(sql: str, params: tuple = ()):
    conn = _connect()
    try:
        with conn, conn.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall() if cursor.description else None
    finally:
        conn.close()


class ToolGateTests(unittest.TestCase):
    """``request_staff_handover`` asks the host before recording a product handover (T1093)."""

    def run_tool(self, arguments, gate, *, safe=False):
        from saas import tools

        context = tools.ToolContext(
            tenant_id="11111111-1111-4111-8111-111111111111", customer_key="254700000001",
            message_id="wamid.in-1", safe_test_mode=safe, catalogue_gate=gate)
        with patch("saas.tools._handover.create_request",
                   return_value=({"id": "h-1", "requested_product": "x", "status": "pending"},
                                 True)) as create:
            result = tools.RequestStaffHandoverTool().execute(context, arguments)
        return result, create

    def test_an_intercepted_handover_is_not_recorded(self):
        gate = MagicMock(return_value=True)
        for reason in ("unavailable_variant", "unlisted_product"):
            result, create = self.run_tool({"product": "headlamp", "reason": reason}, gate)
            self.assertTrue(result.ok)
            self.assertEqual(result.data, {"recorded": False, "catalogue_ask": True})
            create.assert_not_called()

    def test_a_single_matching_option_is_answered_not_recorded(self):
        gate = MagicMock(return_value={"answer": "The catalogue lists X at KES 1.00."})
        result, create = self.run_tool({"product": "x", "reason": "unavailable_variant"}, gate)
        self.assertTrue(result.ok)
        self.assertEqual(result.data["recorded"], False)
        self.assertIn("KES 1.00", result.data["catalogue_match"])
        self.assertNotIn("catalogue_ask", result.data)
        create.assert_not_called()

    def test_everything_else_is_recorded_as_before(self):
        gate = MagicMock(return_value=False)
        result, create = self.run_tool({"product": "headlamp", "reason": "unavailable_variant"}, gate)
        self.assertEqual(result.data["handover_id"], "h-1")
        create.assert_called_once()
        gate.assert_called_once()
        for reason in ("customer_request", "custom_order"):
            gate.reset_mock()
            _result, create = self.run_tool({"product": "a person", "reason": reason}, gate)
            gate.assert_not_called()  # people, complaints and bespoke orders are never asked about
            create.assert_called_once()
        _result, create = self.run_tool({"product": "x", "reason": "unlisted_product"}, None)
        create.assert_called_once()

    def test_a_failing_check_never_stops_the_handover(self):
        _result, create = self.run_tool({"product": "x", "reason": "unlisted_product"},
                                        MagicMock(side_effect=RuntimeError("boom")))
        create.assert_called_once()

    def test_the_playground_never_asks_or_records(self):
        gate = MagicMock(return_value=True)
        result, create = self.run_tool({"product": "x", "reason": "unlisted_product"}, gate,
                                       safe=True)
        self.assertFalse(result.ok)
        gate.assert_not_called()
        create.assert_not_called()


# --------------------------------------------------------------------------- database

SECRET = "dummy-app-secret"
PHONE_NUMBER_ID = "dev-phone-id-cindy-001"
MARK = "T1093"


def _handover_call(product, reason="unavailable_variant", **details):
    return ("TOOL_CALL: " + json.dumps({"name": "request_staff_handover", "arguments": {
        "product": product, "reason": reason, **details}}))


class _Provider:
    """A scripted model: the next reply per call, then a plain answer. Records every request."""

    def __init__(self):
        self.replies: list[str] = []
        self.requests: list = []

    def generate(self, request):
        self.requests.append(request)
        return self.replies.pop(0) if self.replies else "AI reply"


def _run(sql: str, params: tuple = ()):
    conn = _connect()
    try:
        with conn, conn.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall() if cursor.description else None
    finally:
        conn.close()


class CatalogueAskWebhookDbTests(SaasDatabaseTestCase):
    """The real webhook, bot engine, catalogue and database. Only the WhatsApp sends are patched."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.original = _run("select configuration from public.tenant_settings where tenant_id = %s",
                            (TENANT_ONE_ID,))
        if not cls.original:
            raise unittest.SkipTest("seed tenant settings are not present")
        cls.original_configuration = cls.original[0][0] or {}
        cls.started = _run("select now()")[0][0]  # database time: what the tests wrote is after it
        cls._seed()

    @classmethod
    def tearDownClass(cls):
        try:
            cls._unseed()
            _run("update public.tenant_settings set configuration = %s::jsonb where tenant_id = %s",
                 (json.dumps(cls.original_configuration), TENANT_ONE_ID))
            # What the real webhook wrote on the way: the quotation's audit row and the AI-reply
            # usage counts (other suites count the rows of these tables).
            _run("delete from public.audit_log where tenant_id = %s and created_at >= %s "
                 "and action = 'quotation.issued'", (TENANT_ONE_ID, cls.started))
            _run("delete from public.tenant_usage_events where tenant_id = %s and occurred_at >= %s",
                 (TENANT_ONE_ID, cls.started))
        finally:
            super().tearDownClass()

    @classmethod
    def _seed(cls):
        cls._unseed()
        for tenant, products in (
            (TENANT_ONE_ID, [
                ("Toyota Axio headlamp", LR),
                ("Toyota Axio side mirror", ["2006-2011 Left", "2006-2011 Right"]),
                ("Toyota Axio grille", ["2012 to 2018"]), ("Toyota Premio headlamp", LR)]),
            (TENANT_TWO_ID, [("Subaru Forester headlamp", LR)]),
        ):
            for position, (name, options) in enumerate(products):
                rows = _run("insert into public.products (tenant_id, name, category, sort_order) "
                            "values (%s, %s, 'Car parts', %s) returning id",
                            (tenant, name, 9000 + position))
                for j, option in enumerate(options):
                    _run("insert into public.product_variants "
                         "(tenant_id, product_id, code, name, price, attributes, sort_order, sku) "
                         "values (%s, %s, %s, %s, %s, '{}'::jsonb, %s, %s)",
                         (tenant, rows[0][0], f"opt{j}", option, 4500 + j * 100, j * 10,
                          f"{MARK}-{rows[0][0]}-{j}"))

    @classmethod
    def _unseed(cls):
        for tenant in (TENANT_ONE_ID, TENANT_TWO_ID):
            _run("delete from public.product_variants where tenant_id = %s and sku like %s",
                 (tenant, f"{MARK}-%"))
            _run("delete from public.products where tenant_id = %s and sort_order >= 9000 "
                 "and id not in (select product_id from public.product_variants "
                 "where tenant_id = %s)", (tenant, tenant))

    def setUp(self):
        self.url = app_backend_test_url()
        self.assertTrue(self.url, "the test database must be configured")
        self.settings = Settings(
            secret_key="s" * 40, cookie_secure=False, app_database_url=self.url,
            whatsapp_verify_token="verify-me", whatsapp_app_secret=SECRET,
            whatsapp_send_enabled=True)
        self.set_configuration(menu=True)
        self.sender = "2547" + str(uuid.uuid4().int)[:9]
        self.message_ids: list[str] = []
        self.provider = _Provider()
        self.stack = ExitStack()

        def unique(prefix):  # Meta returns a new message id for every send
            return lambda *_args, **_kwargs: f"wamid.t1093-out-{prefix}-{uuid.uuid4().hex[:12]}"

        self.send_list = self.stack.enter_context(patch(
            "platform_admin.routes.whatsapp_service.send_list", side_effect=unique("list")))
        self.send_buttons = self.stack.enter_context(patch(
            "platform_admin.routes.whatsapp_service.send_buttons", side_effect=unique("btn")))
        self.send_text = self.stack.enter_context(patch(
            "platform_admin.routes.whatsapp_service.send_text", side_effect=unique("text")))
        self.deliver = self.stack.enter_context(patch(
            "platform_admin.services.handover.deliver", return_value=True))
        self.stack.enter_context(patch(
            "platform_admin.routes._deliver_quotation_pdf", return_value={"outcome": "sent"}))
        self.stack.enter_context(patch("platform_admin.routes._schedule_followups"))
        self.stack.enter_context(patch("platform_admin.routes._maybe_ask_consent"))
        self.client = create_app(self.settings, bot_provider=self.provider).test_client()

    def tearDown(self):
        self.stack.close()
        wa = self.sender
        _run("delete from public.handover_requests where wa_id = %s", (wa,))
        # The quotation the end-to-end test asks for, and everything hanging off it.
        for table in ("quotation_lines", "quotation_deliveries", "quotation_documents"):
            _run(f"delete from public.{table} where tenant_id = %s and quotation_id in "
                 "(select id from public.quotations where tenant_id = %s and customer_wa_id = %s)",
                 (TENANT_ONE_ID, TENANT_ONE_ID, wa))
        _run("delete from public.quotations where tenant_id = %s and customer_wa_id = %s",
             (TENANT_ONE_ID, wa))
        _run("delete from public.quotation_briefs where tenant_id = %s and conversation_id in "
             "(select c.id from public.conversations c join public.customers u on u.id = c.customer_id "
             "where u.tenant_id = %s and u.wa_id = %s)", (TENANT_ONE_ID, TENANT_ONE_ID, wa))
        for message_id in self.message_ids:
            _run("delete from public.messages where tenant_id = %s and "
                 "(provider_message_id = %s or reply_to_provider_message_id like %s)",
                 (TENANT_ONE_ID, message_id, f"{message_id}%"))
            _run("delete from public.whatsapp_webhook_events where tenant_id = %s "
                 "and message_id = %s", (TENANT_ONE_ID, message_id))
        _run("delete from public.whatsapp_conversations where tenant_id = %s and customer_key = %s",
             (TENANT_ONE_ID, wa))
        _run("delete from public.conversations where tenant_id = %s and customer_id in "
             "(select id from public.customers where tenant_id = %s and wa_id = %s)",
             (TENANT_ONE_ID, TENANT_ONE_ID, wa))
        _run("delete from public.customers where tenant_id = %s and wa_id = %s",
             (TENANT_ONE_ID, wa))

    def set_configuration(self, *, menu: bool, quotations: bool = True):
        configuration = dict(self.original_configuration)
        configuration["menu"] = {"enabled": menu}
        configuration["quotations"] = {"enabled": quotations}
        _run("update public.tenant_settings set configuration = %s::jsonb where tenant_id = %s",
             (json.dumps(configuration), TENANT_ONE_ID))

    # ----- webhook helpers
    def _post(self, message: dict):
        payload = {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
            "metadata": {"phone_number_id": PHONE_NUMBER_ID},
            "contacts": [{"profile": {"name": "Test Customer"}, "wa_id": self.sender}],
            "messages": [{"from": self.sender, "timestamp": "1792210000", **message}],
        }}]}]}
        body = json.dumps(payload).encode()
        signature = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        response = self.client.post("/webhooks/whatsapp", data=body, headers={
            "Content-Type": "application/json", "X-Hub-Signature-256": f"sha256={signature}"})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response

    def say(self, text: str, *model_replies: str, message_id: str | None = None):
        """One customer message; ``model_replies`` is what the scripted model says, in order."""
        message_id = message_id or f"wamid.t1093-{uuid.uuid4().hex[:12]}"
        self.message_ids.append(message_id)
        self.provider.replies = list(model_replies)
        return self._post({"id": message_id, "type": "text", "text": {"body": text}})

    def tap(self, row_id: str, kind: str = "list_reply"):
        message_id = f"wamid.t1093-tap-{uuid.uuid4().hex[:10]}"
        self.message_ids.append(message_id)
        return self._post({"id": message_id, "type": "interactive", "interactive": {
            "type": kind, kind: {"id": row_id, "title": "Chosen"}}})

    def handovers(self):
        return _run("select reason, requested_product, details from public.handover_requests "
                    "where wa_id = %s", (self.sender,))

    def last_list(self):
        return self.send_list.call_args.kwargs

    def model_calls(self):
        return len(self.provider.requests)

    def assert_list_limits(self, kwargs):
        rows = [row for section in kwargs["sections"] for row in section["rows"]]
        self.assertLessEqual(len(rows), 10)
        self.assertLessEqual(len(kwargs["body"]), 1024)
        for row in rows:
            self.assertLessEqual(len(row["title"]), 24)
            self.assertLessEqual(len(row["description"]), 72)

    INCIDENT = _handover_call("Headlamp toyota axio 2013", notes="side is required")

    # ----- the reported case, end to end
    def test_reported_message_gets_a_list_then_a_quotation_in_two_taps(self):
        response = self.say("Headlamp toyota axio 2013", self.INCIDENT)
        self.assertTrue(response.json.get("menu"))
        self.send_list.assert_called_once()
        kwargs = self.last_list()
        self.assertEqual(kwargs["body"], "Which one do you need?")
        self.assert_list_limits(kwargs)
        rows = kwargs["sections"][0]["rows"]
        self.assertEqual([r["title"] for r in rows], ["2012 to 2018 Left", "2012 to 2018 Right"])
        self.assertEqual(self.model_calls(), 1)  # the model's handover was held back, not answered
        self.assertEqual(self.handovers(), [])  # no handover row
        self.deliver.assert_not_called()  # no staff alert
        self.send_text.assert_not_called()  # and no "confirm whether we can make it"

        # Tap "left": the existing option step asks how many.
        self.tap(rows[0]["id"])
        asked = str(self.last_list())
        self.assertIn("2012 to 2018 Left", asked)
        self.assertIn("How many", asked)

        # "2": the list so far (T1094), 2 x that exact option (4,700.00 each); nothing is quoted yet.
        self.send_text.reset_mock()
        self.send_buttons.reset_mock()
        self.say("2")
        self.send_text.assert_not_called()
        summary = self.send_buttons.call_args.kwargs
        self.assertIn("2 x Toyota Axio headlamp", summary["body"])
        self.assertIn("9,400.00", summary["body"])
        get_quotation = next(b for b in summary["buttons"] if b["title"] == "Get quotation")
        self.tap(get_quotation["id"], "button_reply")
        quotation_text = self.send_text.call_args.kwargs["text"]
        self.assertIn("2 x Toyota Axio headlamp - 2012 to 2018 Left", quotation_text)
        self.assertIn("9400.00", quotation_text)
        self.assertEqual(self.model_calls(), 1)
        self.assertEqual(self.handovers(), [])
        self.deliver.assert_not_called()

    def test_a_message_the_ai_can_answer_is_never_intercepted(self):
        # No handover is about to be recorded, so the AI's own question or answer goes out.
        self.say("I want a vanilla cake", "Which size would you like: 1 kg, 2 kg or 3 kg?")
        self.say("Toyota Axio headlamp 2013 left", "The 2012 to 2018 Left is KES 4,700.")
        self.say("headlamp", "Which car is it for?")
        self.send_list.assert_not_called()
        self.assertEqual([c.kwargs["text"] for c in self.send_text.call_args_list],
                         ["Which size would you like: 1 kg, 2 kg or 3 kg?",
                          "The 2012 to 2018 Left is KES 4,700.", "Which car is it for?"])

    def test_a_complete_request_the_model_hands_over_is_answered_with_the_option(self):
        """One product and one option fit: no handover row, no alert; the model gets the option."""
        self.say("Toyota Axio headlamp 2013 left",
                 _handover_call("Toyota Axio headlamp 2013 left"),
                 "The Toyota Axio headlamp 2012 to 2018 Left is KES 4,700.00.")
        self.send_list.assert_not_called()
        self.assertEqual(self.handovers(), [])
        self.deliver.assert_not_called()
        self.assertEqual(self.model_calls(), 2)  # the handover call, then the answer
        told = str(self.provider.requests[1].messages[-1])
        self.assertIn("2012 to 2018 Left", told)
        self.assertIn("4700", told.replace(",", "").replace(".00", ""))
        self.assertEqual(self.send_text.call_args.kwargs["text"],
                         "The Toyota Axio headlamp 2012 to 2018 Left is KES 4,700.00.")

    def test_a_car_without_a_part_lists_the_products(self):
        self.say("Axio 2013", _handover_call("Axio 2013"))
        kwargs = self.last_list()
        self.assertEqual(kwargs["body"], "Which part do you need?")
        self.assertEqual([r["title"] for r in kwargs["sections"][0]["rows"]],
                         ["Toyota Axio headlamp", "Toyota Axio grille"])
        self.assert_list_limits(kwargs)
        self.assertEqual(self.handovers(), [])
        # Tapping the product shows only the options covering the year.
        self.send_list.reset_mock()
        self.tap(kwargs["sections"][0]["rows"][0]["id"])
        titles = [r["title"] for s in self.last_list()["sections"] for r in s["rows"]]
        self.assertEqual(titles[:2], ["2012 to 2018 Left", "2012 to 2018 Right"])
        self.assertFalse(any("2006" in t for t in titles))

    def test_a_part_without_a_car_lists_the_fitting_products(self):
        self.say("headlamp", _handover_call("headlamp", reason="unlisted_product"))
        rows = self.last_list()["sections"][0]["rows"]
        self.assertEqual({r["title"] for r in rows},
                         {"Toyota Axio headlamp", "Toyota Premio headlamp"})
        self.assertEqual(self.handovers(), [])

    def test_a_year_nothing_covers_offers_the_team_and_no_wrong_range(self):
        self.say("Headlamp Axio 2021", _handover_call("Headlamp Axio 2021"))
        self.send_list.assert_not_called()
        sent = str(self.send_buttons.call_args or self.send_text.call_args)
        self.assertIn("2006 to 2011", sent)
        self.assertIn("2012 to 2018", sent)
        self.assertIn("Talk to staff", sent)
        self.assertNotIn("confirm whether we can make it", sent)
        self.assertEqual(self.handovers(), [])
        self.deliver.assert_not_called()

    def test_cake_sizes_are_an_option_list(self):
        self.say("chocolate cake", _handover_call("chocolate cake"))
        rows = self.last_list()["sections"][0]["rows"]
        self.assertEqual([r["title"] for r in rows], ["1 kg", "2 kg", "3 kg"])
        self.assertEqual(self.handovers(), [])

    def test_what_is_not_in_the_catalogue_is_handed_over_as_before(self):
        for text, product in (("Side mirror for Honda Fit 2015", "Side mirror for Honda Fit 2015"),
                              ("2 Black Forest and a unicorn cake", "unicorn cake")):
            self.say(text, _handover_call(product, reason="unlisted_product"), "Our team will reply.")
            self.send_list.assert_not_called()
        self.assertEqual(len(self.handovers()), 2)
        self.assertEqual(self.deliver.call_count, 2)

    def test_another_tenants_catalogue_is_never_offered(self):
        self.say("Subaru Forester headlamp", _handover_call("Subaru Forester headlamp"),
                 "Our team will reply.")
        self.send_list.assert_not_called()
        self.assertEqual(len(self.handovers()), 1)

    def test_the_second_unclear_message_is_one_handover_with_everything_known(self):
        self.say("Headlamp toyota axio", _handover_call("Headlamp toyota axio"))
        self.send_list.assert_called_once()
        self.send_text.reset_mock()
        self.say("not sure", _handover_call("Headlamp toyota axio not sure"))
        self.send_list.assert_called_once()  # not asked again
        rows = self.handovers()
        self.assertEqual(len(rows), 1)
        reason, requested, details = rows[0]
        self.assertEqual(reason, "unavailable_variant")
        self.assertEqual(requested, "Toyota Axio headlamp")
        self.assertIn("Headlamp toyota axio", details["customer_said"])
        self.assertIn("not sure", details["customer_said"])
        self.assertIn("side", details["notes"])
        self.deliver.assert_called_once()
        reply = self.send_text.call_args.kwargs["text"]
        self.assertNotIn("confirm whether we can make it", reply)
        self.assertIn("Toyota Axio headlamp", reply)

    def test_the_second_unclear_message_is_handed_over_even_if_the_model_would_not(self):
        self.say("Headlamp toyota axio", _handover_call("Headlamp toyota axio"))
        self.send_list.assert_called_once()
        self.provider.requests.clear()
        self.say("not sure", "Sure, which side would you like?")  # the model never calls the tool
        self.assertEqual(self.provider.requests, [])  # decided before the model
        self.send_list.assert_called_once()  # not asked twice
        rows = self.handovers()
        self.assertEqual(len(rows), 1)
        self.assertIn("not sure", rows[0][2]["customer_said"])
        self.assertNotIn("confirm whether we can make it", self.send_text.call_args.kwargs["text"])

    def test_an_answer_that_settles_it_is_not_a_handover(self):
        self.say("Headlamp toyota axio 2013", self.INCIDENT)
        self.say("right", "The 2012 to 2018 Right is KES 4,800.")
        self.assertEqual(self.send_text.call_args.kwargs["text"],
                         "The 2012 to 2018 Right is KES 4,800.")
        self.assertEqual(self.handovers(), [])

    def test_a_repeated_webhook_sends_one_list(self):
        message_id = f"wamid.t1093-dup-{uuid.uuid4().hex[:8]}"
        self.say("Headlamp toyota axio 2013", self.INCIDENT, message_id=message_id)
        self.say("Headlamp toyota axio 2013", self.INCIDENT, message_id=message_id)
        self.send_list.assert_called_once()
        self.assertEqual(self.handovers(), [])

    def test_menu_off_sends_numbered_text_and_a_number_continues(self):
        self.set_configuration(menu=False)
        self.say("Headlamp toyota axio 2013", self.INCIDENT)
        self.send_list.assert_not_called()
        text = self.send_text.call_args.kwargs["text"]
        self.assertIn("1. 2012 to 2018 Left", text)
        self.assertIn("2. 2012 to 2018 Right", text)
        self.assertNotIn("2006", text)
        self.send_text.reset_mock()
        self.say("2")
        self.send_list.assert_not_called()
        self.send_buttons.assert_not_called()
        self.assertEqual(self.model_calls(), 1)  # the number is a choice, not a question for the AI
        self.assertIn("2012 to 2018 Right", self.send_text.call_args.kwargs["text"])
        self.assertEqual(self.handovers(), [])

    def test_menu_off_a_product_pick_shows_numbered_options_for_the_year(self):
        self.set_configuration(menu=False)
        self.say("Axio 2013", _handover_call("Axio 2013"))
        self.assertIn("1. Toyota Axio headlamp", self.send_text.call_args.kwargs["text"])
        self.say("1")
        text = self.send_text.call_args.kwargs["text"]
        self.assertIn("1. 2012 to 2018 Left", text)
        self.assertNotIn("2006", text)
        self.send_list.assert_not_called()

    def test_a_person_request_is_handled_as_before(self):
        self.say("I want to talk to a person about my axio headlamp")
        self.send_list.assert_not_called()
        self.assertEqual([row[0] for row in self.handovers()], ["customer_request"])

    def test_complaints_and_order_problems_are_handed_over_as_before(self):
        # Even when the words name a product, the model's handover for these is never held back.
        for text in ("I want a refund for the axio headlamp",
                     "my axio headlamp is damaged and I want to complain"):
            self.say(text, _handover_call(text, reason="unavailable_variant"), "Our team will reply.")
        self.send_list.assert_not_called()
        self.assertEqual(len(self.handovers()), 2)

    def test_a_paused_chat_gets_nothing(self):
        self.say("hello")  # creates the conversation
        _run("update public.conversations set ai_mode = 'paused' where tenant_id = %s and "
             "customer_id in (select id from public.customers where tenant_id = %s and wa_id = %s)",
             (TENANT_ONE_ID, TENANT_ONE_ID, self.sender))
        self.send_list.reset_mock()
        self.send_text.reset_mock()
        before = self.model_calls()
        self.say("Headlamp toyota axio 2013", self.INCIDENT)
        self.send_list.assert_not_called()
        self.send_text.assert_not_called()
        self.assertEqual(self.model_calls(), before)
        self.assertEqual(self.handovers(), [])

    def test_the_question_is_recorded_for_the_next_message(self):
        self.say("Headlamp toyota axio 2013", self.INCIDENT)
        rows = _run(
            "select payload->'catalogue_ask'->>'words', payload->'catalogue_ask'->>'kind', "
            "jsonb_array_length(payload->'catalogue_ask'->'choices') "
            "from public.messages where tenant_id = %s and direction = 'outbound' "
            "and payload ? 'catalogue_ask' and conversation_id in (select c.id from "
            "public.conversations c join public.customers u on u.id = c.customer_id "
            "where u.tenant_id = %s and u.wa_id = %s)", (TENANT_ONE_ID, TENANT_ONE_ID, self.sender))
        self.assertEqual(rows, [("Headlamp toyota axio 2013", "options", 2)])

    def test_open_question_is_per_conversation_and_tenant(self):
        self.say("Headlamp toyota axio 2013", self.INCIDENT)
        conversation = _run(
            "select c.id from public.conversations c join public.customers u on u.id = c.customer_id "
            "where u.tenant_id = %s and u.wa_id = %s", (TENANT_ONE_ID, self.sender))[0][0]
        found = ask.read_pending(self.settings, TENANT_ONE_ID, str(conversation))
        self.assertIsNotNone(found)
        self.assertEqual(found.kind, "options")
        self.assertIsNone(ask.read_pending(self.settings, TENANT_TWO_ID, str(conversation)))
        self.assertIsNone(ask.read_pending(self.settings, TENANT_ONE_ID, str(uuid.uuid4())))


if __name__ == "__main__":
    unittest.main()
