"""Customers pick an exact option (owner report: "Carrot Cake" options could not be chosen).

Two parts:
* the WhatsApp menu shows each option as a row the customer can tap, and a tap puts that
  exact option on the quotation request;
* the quotation flow resolves several options of the same size ("1 kg – Fondant",
  "1 kg – Whipping Cream") instead of asking for the size again forever.
No test sends a real WhatsApp message: every send function is stubbed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

from platform_admin.services import menu
from platform_admin.services import quotation_flow
from saas import quotations as saas_quotations

try:
    from .test_cindy_defects_d1_d13 import CindyCatalogueBase, TENANT
    from .test_stage3_quotations import PHONE_ID
except ImportError:  # discovery inside the tests directory
    from test_cindy_defects_d1_d13 import CindyCatalogueBase, TENANT  # type: ignore[no-redef]
    from test_stage3_quotations import PHONE_ID  # type: ignore[no-redef]

CARROT_OPTIONS = (
    ("1 kg – Fondant", "4000.00"), ("1 kg – Whipping Cream", "2500.00"),
    ("2 kg – Fondant", "6200.00"), ("2 kg – Whipping Cream", "4200.00"),
    ("3 kg – Fondant", "8100.00"), ("3 kg – Whipping Cream", "5600.00"),
)


def _carrot(extra=()):
    variants = [{"id": f"00000000-0000-4000-8000-00000000000{n}", "name": name, "price": price,
                 "code": f"c{n}", "sku": f"carrot-{n}", "attributes": {}, "is_active": True,
                 "availability": "MADE_TO_ORDER"}
                for n, (name, price) in enumerate(CARROT_OPTIONS + tuple(extra))]
    return {"id": "10000000-0000-4000-8000-000000000001", "name": "Carrot Cake",
            "description": "Standard cake", "is_active": True, "variants": variants}


class ResolverTests(unittest.TestCase):
    def test_size_with_two_finishes_asks_which_option_not_the_size_again(self):
        variant, options, field = saas_quotations._resolve_variant({"weight_kg": 1}, _carrot())
        self.assertIsNone(variant)
        self.assertEqual(field, "variant")
        self.assertEqual(options, ["1 kg – Fondant", "1 kg – Whipping Cream"])

    def test_size_plus_finish_resolves(self):
        variant, _, _ = saas_quotations._resolve_variant(
            {"weight_kg": 1, "variant": "whipping cream"}, _carrot())
        self.assertEqual(variant["name"], "1 kg – Whipping Cream")

    def test_exact_option_name_resolves_without_a_size(self):
        variant, _, _ = saas_quotations._resolve_variant(
            {"variant": "2 kg – Fondant"}, _carrot())
        self.assertEqual(variant["name"], "2 kg – Fondant")

    def test_finish_without_size_asks_each_size_once(self):
        variant, options, field = saas_quotations._resolve_variant({"variant": "fondant"}, _carrot())
        self.assertIsNone(variant)
        self.assertEqual((field, options), ("weight_kg", ["1", "2", "3"]))

    def test_nothing_given_lists_sizes_once(self):
        _, options, field = saas_quotations._resolve_variant({}, _carrot())
        self.assertEqual((field, options), ("weight_kg", ["1", "2", "3"]))

    def test_unknown_size_lists_sizes_once(self):
        _, options, field = saas_quotations._resolve_variant({"weight_kg": 9}, _carrot())
        self.assertEqual((field, options), ("weight_kg", ["1", "2", "3"]))

    def test_decimal_size_is_not_truncated(self):
        product = _carrot(extra=(("1.5 kg – Fondant", "5000.00"),))
        variant, _, _ = saas_quotations._resolve_variant({"weight_kg": "1.5"}, product)
        self.assertEqual(variant["name"], "1.5 kg – Fondant")
        variant, options, _ = saas_quotations._resolve_variant({"weight_kg": 1}, product)
        self.assertIsNone(variant)
        self.assertNotIn("1.5 kg – Fondant", options)

    def test_single_option_per_size_still_resolves_by_size(self):
        product = {"variants": [{"name": "1 kg", "id": "a"}, {"name": "2 kg", "id": "b"}]}
        variant, _, _ = saas_quotations._resolve_variant({"weight_kg": 2}, product)
        self.assertEqual(variant["id"], "b")
        self.assertEqual(saas_quotations._match_variant({"weight_kg": 2}, product)[0]["id"], "b")


class PendingAnswerTests(unittest.TestCase):
    def _evaluation(self):
        return {"missing": ["items[1].variant", "items[1].quantity"],
                "items": [{"product": _carrot(), "variant": None, "quantity": None,
                           "options": ["1 kg – Fondant", "1 kg – Whipping Cream"],
                           "field": "variant"}]}

    def test_number_picks_offered_position_never_a_size(self):
        items = [{"product_name": "Carrot Cake", "weight_kg": 1}]
        self.assertTrue(quotation_flow._answer_pending_option(items, self._evaluation(), 2, "2"))
        self.assertEqual(items[0]["variant"], "1 kg – Whipping Cream")
        self.assertEqual(items[0]["weight_kg"], 1)

    def test_name_picks_the_matching_offered_option(self):
        items = [{"product_name": "Carrot Cake", "weight_kg": 1}]
        self.assertTrue(quotation_flow._answer_pending_option(
            items, self._evaluation(), None, "Whipping cream please"[:14]))
        self.assertEqual(items[0]["variant"], "1 kg – Whipping Cream")

    def test_ambiguous_or_unknown_text_is_not_taken(self):
        items = [{"product_name": "Carrot Cake", "weight_kg": 1}]
        self.assertFalse(quotation_flow._answer_pending_option(items, self._evaluation(), None, "kg"))
        self.assertFalse(quotation_flow._answer_pending_option(items, self._evaluation(), 5, "5"))

    def test_question_lists_only_the_offered_options_numbered(self):
        question = quotation_flow._question(self._evaluation(), [{"product_name": "Carrot Cake"}], [])
        self.assertIn("1) 1 kg – Fondant", question)
        self.assertIn("2) 1 kg – Whipping Cream", question)
        self.assertNotIn("3 kg", question)


def _ctx(**overrides):
    settings = SimpleNamespace(whatsapp_send_enabled=True, app_database_url="unused")
    values = dict(settings=settings, tenant_id=TENANT, wa_id="+254700000000",
                  document={"currency": "KES", "configuration": {"quotations": {"enabled": True}}},
                  conversation={"id": "20000000-0000-4000-8000-000000000001"})
    values.update(overrides)
    return menu.MenuContext(**values)


class MenuOptionListTests(unittest.TestCase):
    def setUp(self):
        stub = mock.patch.object(menu, "_catalogue", return_value=[_carrot()])
        stub.start()
        self.addCleanup(stub.stop)

    def test_product_reply_is_a_list_of_tappable_options(self):
        reply = menu._product(_ctx(), "10000000-0000-4000-8000-000000000001", now=1000)
        self.assertEqual(reply.kind, "list")
        rows = reply.sections[0]["rows"]
        self.assertEqual([r["title"] for r in rows][:2], ["1 kg – Fondant", "1 kg – Whipping Cream"])
        self.assertTrue(all(len(r["title"]) <= 24 and len(r["description"]) <= 72 for r in rows))
        self.assertIn("KES 4,000.00", rows[0]["description"])
        parsed = menu.parse_action(rows[0]["id"], now=1000)
        self.assertEqual((parsed.selection.step, parsed.selection.arg),
                         ("opt", "00000000-0000-4000-8000-000000000000"))
        total_rows = sum(len(s["rows"]) for s in reply.sections)
        self.assertLessEqual(total_rows, 10)
        self.assertIn("1 kg – Fondant: KES 4,000.00", reply.text)  # readable fallback

    def test_long_option_lists_page(self):
        many = _carrot(extra=tuple((f"{n} kg – Plain", "100") for n in range(4, 9)))
        with mock.patch.object(menu, "_catalogue", return_value=[many]):
            first = menu._product(_ctx(), many["id"], now=1000)
            rows = first.sections[0]["rows"]
            self.assertEqual(rows[-1]["title"], "More options")
            self.assertLessEqual(sum(len(s["rows"]) for s in first.sections), 10)
            more = menu.parse_action(rows[-1]["id"], now=1000).selection
            second = menu._more(_ctx(), more.arg, now=1000)
            self.assertEqual(second.kind, "list")
            self.assertNotIn("More options", [r["title"] for r in second.sections[0]["rows"]])

    def test_product_with_no_shown_options_gets_buttons_not_an_empty_list(self):
        empty = dict(_carrot(), variants=[dict(v, is_active=False) for v in _carrot()["variants"]])
        with mock.patch.object(menu, "_catalogue", return_value=[empty]):
            reply = menu._product(_ctx(), empty["id"], now=1000)
        self.assertEqual(reply.kind, "buttons")
        self.assertIn("No options are listed", reply.text)

    def test_tap_seeds_the_request_with_the_exact_option(self):
        # T1094: the exact option goes on the request (menu_quote) and the customer is asked how
        # many with a list of quantities that each carry that exact option.
        from platform_admin.services import menu_quote

        with mock.patch.object(menu_quote, "add_option", return_value="added") as add:
            reply = menu._option(_ctx(), "00000000-0000-4000-8000-000000000001", now=1000)
        product, variant = add.call_args.args[1:3]
        self.assertEqual((product["name"], variant["name"]),
                         ("Carrot Cake", "1 kg – Whipping Cream"))
        self.assertEqual(reply.kind, "list")
        self.assertIn("How many would you like?", reply.text)
        first = menu.parse_action(reply.sections[0]["rows"][0]["id"], now=1000).selection
        self.assertEqual((first.step, first.arg),
                         ("qty", "1-00000000-0000-4000-8000-000000000001"))

    def test_tap_without_quotations_explains_how_to_order(self):
        ctx = _ctx(document={"currency": "KES", "configuration": {}})
        with mock.patch.object(menu.quotation_service, "start_brief") as start:
            reply = menu._option(ctx, "00000000-0000-4000-8000-000000000001", now=1000)
        start.assert_not_called()
        self.assertIn("To order this", reply.text)

    def test_out_of_stock_and_removed_options_are_refused_politely(self):
        sold_out = _carrot()
        sold_out["variants"][0]["availability"] = "OUT_OF_STOCK"
        with mock.patch.object(menu, "_catalogue", return_value=[sold_out]), \
                mock.patch.object(menu.quotation_service, "start_brief") as start:
            reply = menu._option(_ctx(), "00000000-0000-4000-8000-000000000000", now=1000)
            start.assert_not_called()
            self.assertIn("out of stock", reply.text)
            gone = menu._option(_ctx(), "00000000-0000-4000-8000-0000000000ff", now=1000)
            self.assertIn("no longer available", gone.text)
            bad = menu._option(_ctx(), "not-a-uuid", now=1000)
            self.assertIn("no longer available", bad.text)

    def test_storage_failure_never_claims_success(self):
        with mock.patch.object(menu.quotation_service, "start_brief", side_effect=RuntimeError):
            reply = menu._option(_ctx(), "00000000-0000-4000-8000-000000000001", now=1000)
        self.assertIn("couldn't note your choice", reply.text)


class CarrotCakeFlow(CindyCatalogueBase):
    """End to end on the test database through the signed webhook (all sends stubbed)."""

    def setUp(self):
        super().setUp()
        tag = uuid.uuid4().hex[:6]
        # The seed's plain "Carrot" would make "Carrot Cake" ambiguous; hide it for this test
        # (the base class restores every product's previous state afterwards).
        self._sql("update public.products set is_active = false where tenant_id = %s "
                  "and name_normalized = 'carrot'", (TENANT,))
        self.product_name = "Carrot Cake"
        pid = self._sql("insert into public.products (tenant_id, name, category) values "
                        "(%s, %s, 'standard-cake') returning id::text",
                        (TENANT, self.product_name))[0][0]
        self.restore.append(("delete from public.products where id=%s", (pid,)))
        self.variant_ids = {}
        for n, (name, price) in enumerate(CARROT_OPTIONS):
            vid = self._sql(
                "insert into public.product_variants (tenant_id, product_id, code, name, price, sku, "
                "availability) values (%s,%s,%s,%s,%s,%s,'MADE_TO_ORDER') returning id::text",
                (TENANT, pid, f"cc{n}-{tag}", name, price, f"cc{n}-{tag}"))[0][0]
            self.variant_ids[name] = vid
        for target in ("platform_admin.services.whatsapp.send_buttons",
                       "platform_admin.services.whatsapp.send_list"):
            stub = mock.patch(target, side_effect=self._fake_send)
            stub.start()
            self.addCleanup(stub.stop)

    def _tap(self, action_id):
        message_id = f"wamid.tap-{uuid.uuid4().hex[:12]}"
        self.message_ids.append(message_id)
        payload = {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
            "metadata": {"phone_number_id": PHONE_ID},
            "contacts": [{"wa_id": self.wa, "profile": {"name": "Asha Test"}}],
            "messages": [{"id": message_id, "from": self.wa, "type": "interactive",
                          "interactive": {"type": "list_reply",
                                          "list_reply": {"id": action_id, "title": "Chosen"}}}],
        }}]}]}
        body = json.dumps(payload).encode()
        signature = hmac.new(b"app-secret", body, hashlib.sha256).hexdigest()
        return self.app.test_client().post(
            "/webhooks/whatsapp", data=body,
            headers={"Content-Type": "application/json",
                     "X-Hub-Signature-256": f"sha256={signature}"})

    def _quoted(self):
        quotations = self._quotations()
        self.assertEqual(len(quotations), 1, f"bot said {self._texts()}")
        return self._lines(quotations[0][0])

    def test_typed_size_then_number_picks_the_offered_option_no_loop(self):
        self._post(f"Please send me a quotation for 2 {self.product_name} 1 kg")
        self.assertIn("1) 1 kg – Fondant", self._last_text())
        self._post("2")
        lines = self._quoted()
        self.assertIn("Whipping Cream", lines[0][0])
        self.assertEqual(int(lines[0][1]), 2)

    def test_typed_finish_name_answers_the_option_question(self):
        self._post(f"Please send me a quotation for 2 {self.product_name} 1 kg")
        self._post("Fondant")
        lines = self._quoted()
        self.assertIn("1 kg – Fondant", lines[0][0])

    def test_menu_tap_then_quantity_issues_the_exact_option(self):
        self._enable_quotations(menu={"enabled": True})
        action = menu.make_action("opt", self.variant_ids["3 kg – Whipping Cream"])
        response = self._tap(action)
        self.assertEqual(response.status_code, 200)
        self.assertIn("How many would you like?", json.dumps(self.sends))
        self._post("2")
        # T1094: a quantity shows the list so far; nothing is quoted until "Get quotation".
        self.assertEqual(len(self._quotations()), 0)
        self.assertEqual(self._tap(menu.make_action("qget")).status_code, 200)
        lines = self._quoted()
        self.assertIn("3 kg – Whipping Cream", lines[0][0])
        self.assertEqual(int(lines[0][1]), 2)


class FallbackListsEveryOption(unittest.TestCase):
    def test_text_fallback_lists_options_beyond_the_first_page(self):
        many = _carrot(extra=tuple((f"{n} kg – Plain", "100") for n in range(4, 9)))
        with mock.patch.object(menu, "_catalogue", return_value=[many]):
            reply = menu._product(_ctx(), many["id"], now=1000)
        self.assertIn("8 kg – Plain", reply.text)
        self.assertNotIn("8 kg – Plain", [r["title"] for r in reply.sections[0]["rows"]])


class ConflictingSizeAndOption(unittest.TestCase):
    """Review catalogue-impl-backend r2: a size + option that do not exist together."""

    def _product(self):
        return {"variants": [{"id": "a", "name": "1 kg – Fondant"},
                             {"id": "b", "name": "2 kg – Whipping Cream"}]}

    def test_conflict_asks_instead_of_quoting_another_option(self):
        variant, options, field = saas_quotations._resolve_variant(
            {"weight_kg": 2, "variant": "Fondant"}, self._product())
        self.assertIsNone(variant)
        self.assertEqual((field, options), ("variant", ["2 kg – Whipping Cream"]))

    def test_label_naming_no_option_is_still_ignored(self):
        variant, _, _ = saas_quotations._resolve_variant(
            {"weight_kg": 2, "variant": "birthday"}, self._product())
        self.assertEqual(variant["id"], "b")

    def test_matching_combination_resolves(self):
        variant, _, _ = saas_quotations._resolve_variant(
            {"weight_kg": 1, "variant": "Fondant"}, self._product())
        self.assertEqual(variant["id"], "a")


class PendingSizeUsesOfferedSizes(unittest.TestCase):
    """Review catalogue-impl-backend r3: a size answer only counts against the offered sizes."""

    def _setup(self):
        product = {"variants": [
            {"id": "f1", "name": "1 kg – Fondant", "attributes": {}},
            {"id": "f3", "name": "3 kg – Fondant", "attributes": {}},
            {"id": "w2", "name": "2 kg – Whipping Cream", "attributes": {}}]}
        variant, options, field = saas_quotations._resolve_variant({"variant": "Fondant"}, product)
        self.assertIsNone(variant)
        self.assertEqual((field, options), ("weight_kg", ["1", "3"]))
        evaluation = {"missing": ["items[1].weight_kg"],
                      "items": [{"product": product, "options": options, "field": field}]}
        return product, evaluation

    def test_two_means_second_offered_size_and_keeps_fondant(self):
        product, evaluation = self._setup()
        items = [{"product_name": "Carrot Cake", "variant": "Fondant", "quantity": 1}]
        self.assertTrue(quotation_flow._answer_pending_option(items, evaluation, 2, "2"))
        self.assertEqual((items[0]["weight_kg"], items[0]["variant"]), (3, "Fondant"))
        variant, _, _ = saas_quotations._resolve_variant(items[0], product)
        self.assertEqual(variant["id"], "f3")

    def test_exact_offered_size_is_taken(self):
        _, evaluation = self._setup()
        items = [{"product_name": "Carrot Cake", "variant": "Fondant"}]
        self.assertTrue(quotation_flow._answer_pending_option(items, evaluation, 3, "3"))
        self.assertEqual(items[0]["weight_kg"], 3)

    def test_number_outside_the_offered_list_is_not_taken(self):
        _, evaluation = self._setup()
        items = [{"product_name": "Carrot Cake", "variant": "Fondant"}]
        self.assertFalse(quotation_flow._answer_pending_option(items, evaluation, 5, "5"))
        self.assertNotIn("weight_kg", items[0])
