"""T1094: build a quotation with taps only (quantity list, add another, change list).

Database-free: the quotation request store, the catalogue and quotation creation are small
in-memory fakes, so the real menu / menu_quote / quotation_flow code runs end to end. No test
sends a WhatsApp message; customer data is fake.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from platform_admin.services import menu, menu_quote, quotation_flow
from saas import quotations as saas_quotations

TENANT = "tenant-t1094"
OTHER_TENANT = "tenant-other"
CONVERSATION = "20000000-0000-4000-8000-000000000094"
NOW = 1_000_000.0

HEADLAMP = "30000000-0000-4000-8000-000000000001"
BULB_SINGLE = "30000000-0000-4000-8000-000000000002"
BULB_PAIR = "30000000-0000-4000-8000-000000000003"
OIL_FILTER = "30000000-0000-4000-8000-000000000004"
P_HEADLAMP = "40000000-0000-4000-8000-000000000001"
P_BULB = "40000000-0000-4000-8000-000000000002"
P_FILTER = "40000000-0000-4000-8000-000000000003"
P_WIPER = "40000000-0000-4000-8000-000000000004"
WIPER = "30000000-0000-4000-8000-000000000005"


def _variant(vid, name, price, **extra):
    return {"id": vid, "name": name, "price": price, "code": f"c-{vid[-3:]}",
            "sku": f"s-{vid[-3:]}", "attributes": {}, "is_active": True,
            "availability": "IN_STOCK", **extra}


def _catalogue():
    return [
        {"id": P_HEADLAMP, "name": "Toyota Axio headlamp, 2012 to 2018", "category": "Lights",
         "is_active": True, "variants": [_variant(HEADLAMP, "Left", "12000.00")]},
        {"id": P_BULB, "name": "H4 headlamp bulb", "category": "Lights", "is_active": True,
         "variants": [_variant(BULB_SINGLE, "Single", "800.00"),
                      _variant(BULB_PAIR, "Pair", "1500.00")]},
        {"id": P_FILTER, "name": "Oil filter", "category": "Filters", "is_active": True,
         "variants": [_variant(OIL_FILTER, "Standard", "650.00")]},
        {"id": P_WIPER, "name": "Wiper blade", "category": "Wipers", "is_active": True,
         "variants": [_variant(WIPER, "Standard", "300.00")]},
    ]


class World:
    """The catalogue, the quotation request store and the issued quotations."""

    def __init__(self):
        self.products = _catalogue()
        self.briefs: dict[tuple[str, str], dict] = {}
        self.quotations: list[dict] = []
        self.by_key: dict[str, dict] = {}
        self.tenant_calls: list[str] = []

    # catalogue ----------------------------------------------------------------
    def active(self):
        out = []
        for product in self.products:
            if product.get("is_active") is False:
                continue
            copy_ = dict(product)
            copy_["variants"] = [v for v in product["variants"] if v.get("is_active") is not False]
            out.append(copy_)
        return out

    def variant(self, vid):
        for product in self.products:
            for variant in product["variants"]:
                if variant["id"] == vid:
                    return product, variant
        raise KeyError(vid)

    # store --------------------------------------------------------------------
    def _row(self, tenant, conversation):
        self.tenant_calls.append(tenant)
        return self.briefs.get((tenant, str(conversation)))

    def active_brief(self, settings, tenant, conversation):
        row = self._row(tenant, conversation)
        return copy.deepcopy(row) if row and row["status"] in ("collecting", "ready") else None

    def load_brief(self, settings, tenant, conversation):
        return copy.deepcopy(self._row(tenant, conversation))

    def save_brief(self, settings, tenant, conversation, wa, brief, *, status, missing):
        self.tenant_calls.append(tenant)
        row = {"brief": copy.deepcopy(dict(brief)), "status": status,
               "missing_fields": list(missing), "customer_wa_id": wa}
        self.briefs[(tenant, str(conversation))] = row
        return copy.deepcopy(row)

    def start_brief(self, settings, tenant, conversation, wa):
        row = self._row(tenant, conversation)
        if row and row["status"] in ("collecting", "ready") and (row["brief"] or {}).get("items"):
            return {**copy.deepcopy(row), "resumed": True}
        self.save_brief(settings, tenant, conversation, wa, {"items": []},
                        status="collecting", missing=["items"])
        return {**copy.deepcopy(self.briefs[(tenant, str(conversation))]), "resumed": False}

    def clear_brief(self, settings, tenant, conversation, *, status="quoted"):
        self.briefs[(tenant, str(conversation))]["status"] = status

    def create_quotation(self, settings, tenant_id, *, customer_name, valid_days, selections,
                         terms, source, customer_wa_id, idempotency_key):
        if idempotency_key in self.by_key:
            return self.by_key[idempotency_key]
        lines, total = [], Decimal("0")
        for vid, quantity in selections:
            product, variant = self.variant(vid)
            subtotal = Decimal(variant["price"]) * quantity  # the LIVE price, read now
            total += subtotal
            lines.append({"quantity": quantity, "description": f"{product['name']} – {variant['name']}",
                          "subtotal": str(subtotal)})
        quotation = {"id": f"q-{len(self.quotations) + 1}",
                     "quotation_number": f"Q-{len(self.quotations) + 1}", "currency": "KES",
                     "lines": lines, "subtotal": str(total), "total": str(total)}
        self.quotations.append(quotation)
        self.by_key[idempotency_key] = quotation
        return quotation


def _ctx(world, **overrides):
    values = dict(
        settings=SimpleNamespace(whatsapp_send_enabled=True, app_database_url="unused"),
        tenant_id=TENANT, wa_id="254700000094",
        document={"currency": "KES",
                  "configuration": {"quotations": {"enabled": True}, "menu": {"enabled": True}}},
        conversation={"id": CONVERSATION}, customer={"id": "c1", "name": "Test Customer"})
    values.update(overrides)
    return menu.MenuContext(**values)


class Base(unittest.TestCase):
    def setUp(self):
        self.world = World()
        world = self.world

        class Catalogue:
            def __init__(self, tenant_id, *_a, **_k):
                world.tenant_calls.append(tenant_id)

            def list_active_products(self):
                return world.active()

        patches = [
            mock.patch.object(menu, "_catalogue", side_effect=lambda ctx: world.active()),
            mock.patch("saas.catalogue.CatalogueService", Catalogue),
            mock.patch.object(quotation_flow, "CatalogueService", Catalogue),
            mock.patch.object(saas_quotations, "active_brief", world.active_brief),
            mock.patch.object(saas_quotations, "load_brief", world.load_brief),
            mock.patch.object(saas_quotations, "save_brief", world.save_brief),
            mock.patch.object(saas_quotations, "start_brief", world.start_brief),
            mock.patch.object(saas_quotations, "clear_brief", world.clear_brief),
            mock.patch.object(saas_quotations, "create_quotation", world.create_quotation),
            mock.patch.object(quotation_flow.quotation_service, "store_pdf",
                              return_value=b"%PDF-fake"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.ctx = _ctx(world)
        self.counter = 0

    # helpers ------------------------------------------------------------------
    def tap(self, action_id, ctx=None):
        return menu.handle_action(ctx or self.ctx, action_id, now=NOW)

    def option(self, variant_id):
        return self.tap(menu.make_action("opt", variant_id, now=NOW))

    def qty(self, variant_id, n):
        return self.tap(menu.make_action("qty", f"{n}-{variant_id}", now=NOW))

    def step(self, name, arg=None):
        return self.tap(menu.make_action(name, arg, now=NOW))

    def say(self, text):
        self.counter += 1
        return quotation_flow.run(
            self.ctx.settings, tenant_id=TENANT, conversation_id=CONVERSATION,
            customer_key="254700000094", customer_name="Test Customer",
            message_id=f"wamid.t1094-{self.counter}", text=text,
            brief=saas_quotations.active_brief(None, TENANT, CONVERSATION))

    def items(self):
        row = self.world.briefs.get((TENANT, CONVERSATION)) or {}
        return list((row.get("brief") or {}).get("items") or [])

    def button_titles(self, reply):
        return [b["title"] for b in reply.buttons]

    def rows(self, reply):
        return [r for s in reply.sections for r in s["rows"]]

    def assert_limits(self, reply):
        """WhatsApp limits: 10 rows, 3 buttons, 20/24/72 characters, 1024 body, 60 header."""
        self.assertLessEqual(len(reply.buttons), 3)
        for button in reply.buttons:
            self.assertLessEqual(len(button["title"]), 20, button["title"])
            self.assertLessEqual(len(button["id"]), 256)
        self.assertLessEqual(len(self.rows(reply)), 10)
        for row in self.rows(reply):
            self.assertLessEqual(len(row["title"]), 24, row["title"])
            self.assertLessEqual(len(row.get("description") or ""), 72)
            self.assertLessEqual(len(row["id"]), 200)
        self.assertLessEqual(len(reply.body or ""), 1024)
        self.assertLessEqual(len(reply.header or ""), 60)
        self.assertLessEqual(len(reply.text), 4096)
        if reply.kind == "list":
            self.assertLessEqual(len(reply.button_text), 20)
            for section in reply.sections:
                self.assertLessEqual(len(section["title"]), 24)

    def issue(self, text="Please send my quotation"):
        step = self.say(text)
        self.assertEqual(step.kind, "quotation", getattr(step, "text", step))
        return step


class QuantityListTests(Base):
    def test_option_tap_asks_how_many_with_the_ten_quantity_rows(self):
        reply = self.option(HEADLAMP)
        self.assertEqual(reply.kind, "list")
        titles = [r["title"] for r in self.rows(reply)]
        self.assertEqual(titles, ["1", "2", "3", "4", "5", "6", "10", "Another number",
                                  "Other options", "Talk to staff"])
        self.assertIn("How many would you like?", reply.body)
        self.assert_limits(reply)
        self.assertEqual(len(self.items()), 1)
        self.assertTrue(self.items()[0]["asked"])
        self.assertIsNone(self.items()[0].get("quantity"))

    def test_each_quantity_row_carries_the_exact_option(self):
        reply = self.option(BULB_PAIR)
        parsed = [menu.parse_action(r["id"], now=NOW).selection for r in self.rows(reply)[:7]]
        self.assertTrue(all(p.step == "qty" for p in parsed))
        self.assertTrue(all(p.arg.endswith(BULB_PAIR) for p in parsed))
        self.assertEqual([p.arg.split("-")[0] for p in parsed],
                         ["1", "2", "3", "4", "5", "6", "10"])

    def test_tapped_quantity_changes_only_its_own_item(self):
        self.option(HEADLAMP)
        self.option(BULB_SINGLE)
        self.qty(HEADLAMP, 3)  # an OLD list tapped later still names the headlamp
        by_name = {i["product_name"]: i.get("quantity") for i in self.items()}
        self.assertEqual(by_name["Toyota Axio headlamp, 2012 to 2018"], 3)
        self.assertIsNone(by_name["H4 headlamp bulb"])

    def test_quantity_sets_not_adds(self):
        self.option(HEADLAMP)
        self.qty(HEADLAMP, 2)
        self.qty(HEADLAMP, 2)  # repeated tap / webhook replay
        self.assertEqual(self.items()[0]["quantity"], 2)

    def test_another_number_asks_to_type_and_marks_the_item(self):
        self.option(HEADLAMP)
        reply = self.step("qmore", HEADLAMP)
        self.assertIn("Type how many", reply.text)
        self.assertTrue(self.items()[0]["asked"])


class TypedNumberTests(Base):
    def test_bug_headlamp_then_bulb_then_two_goes_to_the_bulb(self):
        self.option(HEADLAMP)
        self.option(BULB_SINGLE)  # no number typed for the headlamp
        step = self.say("2")
        by_name = {i["product_name"]: i.get("quantity") for i in self.items()}
        self.assertEqual(by_name["H4 headlamp bulb"], 2)
        self.assertIsNone(by_name["Toyota Axio headlamp, 2012 to 2018"])
        # Nothing is quoted, and the headlamp is still asked about (by name, quantity list).
        self.assertEqual((step.kind, step.details["screen"]), ("menu", "qty"))
        self.assertIn("Toyota Axio headlamp", step.text)
        self.assertEqual(self.world.quotations, [])
        again = self.say("Please send my quotation")
        self.assertEqual(again.kind, "menu")
        self.assertEqual(again.details["screen"], "qty")
        self.assertIn("Toyota Axio headlamp", again.text)

    def test_number_after_another_number_tap_lands_on_that_item(self):
        self.option(HEADLAMP)
        self.qty(HEADLAMP, 1)
        self.option(BULB_SINGLE)
        self.step("qmore", BULB_SINGLE)
        step = self.say("12")
        self.assertEqual(step.kind, "menu")
        self.assertEqual({i["product_name"]: i["quantity"] for i in self.items()},
                         {"Toyota Axio headlamp, 2012 to 2018": 1, "H4 headlamp bulb": 12})
        self.assertFalse(any(i.get("asked") for i in self.items()))

    def test_typed_number_never_issues_a_quotation(self):
        self.option(BULB_SINGLE)
        step = self.say("4")
        self.assertEqual((step.kind, step.details["screen"]), ("menu", "summary"))
        self.assertEqual(self.world.quotations, [])


class ListAndFlowTests(Base):
    def test_summary_after_quantity_has_lines_total_and_three_buttons(self):
        self.option(HEADLAMP)
        self.qty(HEADLAMP, 1)
        self.option(BULB_SINGLE)
        reply = self.qty(BULB_SINGLE, 2)
        self.assertEqual(self.button_titles(reply),
                         ["Add another item", "Get quotation", "Change list"])
        self.assertIn("1 x Toyota Axio headlamp, 2012 to 2018 – Left: KES 12,000.00", reply.text)
        self.assertIn("2 x H4 headlamp bulb – Single: KES 1,600.00", reply.text)
        self.assertIn("Total: KES 13,600.00", reply.text)
        self.assertIn("Total: KES 13,600.00", reply.body)
        self.assert_limits(reply)
        self.assertEqual(self.world.quotations, [])  # nothing issued yet

    def test_taps_only_gives_one_quotation_with_both_lines_and_the_right_total(self):
        self.option(HEADLAMP)
        self.qty(HEADLAMP, 1)
        add = self.step("qadd")  # reopens the category: Lights
        self.assertEqual(add.kind, "list")
        self.assertEqual(add.header, "Lights")
        self.option(BULB_SINGLE)
        self.qty(BULB_SINGLE, 2)
        step = self.issue()
        self.assertEqual(len(self.world.quotations), 1)
        quotation = self.world.quotations[0]
        self.assertEqual([l["quantity"] for l in quotation["lines"]], [1, 2])
        self.assertEqual(Decimal(quotation["total"]), Decimal("13600.00"))
        self.assertEqual(step.pdf, b"%PDF-fake")
        self.assertIn("Total: KES 13600.00", step.text)

    def test_same_option_tapped_twice_does_not_duplicate_the_line(self):
        self.option(HEADLAMP)
        self.qty(HEADLAMP, 2)
        self.option(HEADLAMP)
        self.qty(HEADLAMP, 2)
        self.assertEqual(len(self.items()), 1)

    def test_two_options_of_one_product_are_two_lines(self):
        self.option(BULB_SINGLE)
        self.qty(BULB_SINGLE, 1)
        self.option(BULB_PAIR)
        self.qty(BULB_PAIR, 1)
        self.assertEqual([i["variant"] for i in self.items()], ["Single", "Pair"])
        self.issue()
        self.assertEqual(Decimal(self.world.quotations[0]["total"]), Decimal("2300.00"))

    def test_get_quotation_with_a_missing_quantity_asks_for_that_item_by_name(self):
        self.option(HEADLAMP)
        self.qty(HEADLAMP, 1)
        self.option(BULB_SINGLE)  # no quantity chosen
        step = self.say("Please send my quotation")
        self.assertEqual((step.kind, step.details["screen"]), ("menu", "qty"))
        self.assertIn("H4 headlamp bulb", step.text)
        reply = menu_quote.render_for_flow(self.ctx, step.details, now=NOW)
        self.assertEqual(reply.kind, "list")
        self.assertIn("How many H4 headlamp bulb would you like?", reply.body)
        self.assertEqual([r["title"] for r in self.rows(reply)][:7],
                         ["1", "2", "3", "4", "5", "6", "10"])
        self.assertEqual(self.world.quotations, [])

    def test_prices_come_from_the_live_catalogue_at_each_step(self):
        self.option(HEADLAMP)
        summary = self.qty(HEADLAMP, 1)
        self.assertIn("KES 12,000.00", summary.text)
        self.world.variant(HEADLAMP)[1]["price"] = "13500.00"  # price changed between taps
        again = self.step("qchg")
        self.assertIn("Remove", self.rows(again)[0]["title"])
        refreshed = self.option(HEADLAMP)
        self.assertIn("KES 13,500.00", refreshed.body)
        summary = self.qty(HEADLAMP, 1)
        self.assertIn("KES 13,500.00", summary.text)
        self.assertNotIn("12,000", summary.text)
        self.issue()
        self.assertEqual(Decimal(self.world.quotations[0]["total"]), Decimal("13500.00"))

    def test_option_disabled_between_taps_is_dropped_not_priced(self):
        self.option(HEADLAMP)
        self.option(OIL_FILTER)
        self.world.variant(OIL_FILTER)[1]["is_active"] = False
        reply = self.qty(OIL_FILTER, 2)
        self.assertIn("no longer available", reply.text)
        self.assertEqual([i["product_name"] for i in self.items()],
                         ["Toyota Axio headlamp, 2012 to 2018"])

    def test_out_of_stock_option_is_refused_at_option_and_quantity_taps(self):
        self.world.variant(OIL_FILTER)[1]["availability"] = "OUT_OF_STOCK"
        reply = self.option(OIL_FILTER)
        self.assertIn("out of stock", reply.text)
        self.assertEqual(self.items(), [])
        self.option(HEADLAMP)
        self.world.variant(HEADLAMP)[1]["availability"] = "OUT_OF_STOCK"
        reply = self.qty(HEADLAMP, 1)
        self.assertIn("out of stock", reply.text)
        self.assertEqual(self.items(), [])

    def test_another_number_rechecks_stock_and_availability(self):
        self.option(HEADLAMP)
        self.world.variant(HEADLAMP)[1]["availability"] = "OUT_OF_STOCK"
        reply = self.step("qmore", HEADLAMP)
        self.assertIn("out of stock", reply.text)
        self.assertNotIn("Type how many", reply.text)
        self.assertEqual(self.items(), [])
        self.option(OIL_FILTER)
        self.world.variant(OIL_FILTER)[1]["is_active"] = False
        reply = self.step("qmore", OIL_FILTER)
        self.assertIn("no longer available", reply.text)
        self.assertEqual(self.items(), [])

    def test_request_a_quotation_with_an_open_request_shows_the_same_list(self):
        self.option(HEADLAMP)
        self.qty(HEADLAMP, 2)
        reply = menu.handle_action(self.ctx, menu.make_action("quote", now=NOW), now=NOW)
        self.assertEqual(self.button_titles(reply),
                         ["Add another item", "Get quotation", "Change list"])
        self.assertIn("2 x Toyota Axio headlamp", reply.text)

    def test_typed_request_in_words_works_as_before_without_an_extra_step(self):
        step = self.say("Quotation for 1 Oil filter and 2 Wiper blade")
        self.assertEqual(step.kind, "quotation")
        self.assertEqual(len(self.world.quotations), 1)
        self.assertEqual(Decimal(self.world.quotations[0]["total"]), Decimal("1250.00"))

    def test_asking_in_words_after_taps_issues_the_quotation(self):
        self.option(OIL_FILTER)
        self.qty(OIL_FILTER, 2)
        step = self.say("quotation please")
        self.assertEqual(step.kind, "quotation")


class AddAnotherTests(Base):
    def test_add_another_reopens_the_category_with_a_way_back(self):
        self.option(OIL_FILTER)
        self.qty(OIL_FILTER, 1)
        reply = self.step("qadd")
        self.assertEqual(reply.header, "Filters")
        titles = [r["title"] for r in self.rows(reply)]
        self.assertEqual(titles, ["Oil filter", "All categories"])
        back = menu.parse_action(self.rows(reply)[-1]["id"], now=NOW).selection
        self.assertEqual(back.step, "browse")
        self.assert_limits(reply)

    def test_big_category_keeps_the_way_back_on_every_page(self):
        for n in range(14):
            self.world.products.append(
                {"id": f"50000000-0000-4000-8000-0000000000{n:02d}", "name": f"Lamp {n}",
                 "category": "Lights", "is_active": True,
                 "variants": [_variant(f"60000000-0000-4000-8000-0000000000{n:02d}", "Std", "10")]})
        self.option(HEADLAMP)
        self.qty(HEADLAMP, 1)
        seen: list[str] = []
        reply = self.step("qadd")
        for _page in range(5):
            self.assert_limits(reply)
            titles = [r["title"] for r in self.rows(reply)]
            self.assertEqual(titles[-1], "All categories")
            seen += [t for t in titles if t not in ("All categories", "More products")]
            more = [r for r in self.rows(reply) if r["title"] == "More products"]
            if not more:
                break
            sel = menu.parse_action(more[0]["id"], now=NOW).selection
            reply = menu._more(self.ctx, sel.arg, now=NOW)
        self.assertEqual(len(seen), 16)
        self.assertEqual(len(set(seen)), 16)  # no product skipped or repeated

    def test_plain_category_pages_are_unchanged(self):
        reply = menu._category(self.ctx, menu.index_token(0, "Filters"), now=NOW)
        self.assertEqual([r["title"] for r in self.rows(reply)], ["Oil filter"])


class ChangeListTests(Base):
    def setUp(self):
        super().setUp()
        for vid in (HEADLAMP, BULB_SINGLE, OIL_FILTER):
            self.option(vid)
            self.qty(vid, 1)

    def test_change_list_has_one_row_per_item_plus_start_again(self):
        reply = self.step("qchg")
        titles = [r["title"] for r in self.rows(reply)]
        self.assertEqual(titles[:3], ["Remove Toyota Axio head…", "Remove H4 headlamp bulb",
                                      "Remove Oil filter"])
        self.assertIn("Start again", titles)
        self.assert_limits(reply)

    def test_tapping_an_item_removes_it_and_shows_the_rest(self):
        rows = self.rows(self.step("qchg"))
        reply = self.tap(rows[1]["id"])
        self.assertEqual(self.button_titles(reply),
                         ["Add another item", "Get quotation", "Change list"])
        self.assertNotIn("H4 headlamp bulb", [i["product_name"] for i in self.items()])
        self.assertIn("Removed H4 headlamp bulb", reply.text)

    def test_stale_remove_tap_removes_nothing(self):
        rows = self.rows(self.step("qchg"))
        self.tap(rows[0]["id"])  # removes the headlamp: the others move up
        stale = self.tap(rows[1]["id"])  # this id pointed at the bulb at index 1, now the filter
        self.assertEqual(len(self.items()), 2)
        self.assertIn("changed", stale.text)

    def test_removing_the_last_item_goes_back_to_browsing(self):
        for _ in range(3):
            reply = self.tap(self.rows(self.step("qchg"))[0]["id"]) if self.items() else reply
        self.assertEqual(self.items(), [])
        self.assertIn("empty", reply.text)
        self.assertEqual(reply.header, "Browse Products")

    def test_start_again_clears_the_request(self):
        reply = self.step("qnew")
        self.assertEqual(self.items(), [])
        self.assertIn("cleared", reply.text)
        self.assertEqual(self.world.briefs[(TENANT, CONVERSATION)]["status"], "quoted")
        self.assertEqual(self.step("qchg").header, "Browse Products")

    def test_more_than_eight_items_still_fit_ten_rows(self):
        self.world.products.append(
            {"id": "50000000-0000-4000-8000-000000000999", "name": "Lamp", "category": "Lights",
             "is_active": True, "variants": [_variant(f"60000000-0000-4000-8000-0000000009{n:02d}",
                                                      f"Opt {n}", "5") for n in range(12)]})
        for n in range(12):
            vid = f"60000000-0000-4000-8000-0000000009{n:02d}"
            self.option(vid)
            self.qty(vid, 1)
        self.assertEqual(len(self.items()), 15)
        reply = self.step("qchg")
        self.assert_limits(reply)
        self.assertIn("first 8 of 15", reply.body)


class LimitsTests(Base):
    def test_more_than_twenty_items_are_refused_politely(self):
        self.world.products.append(
            {"id": "50000000-0000-4000-8000-000000000888", "name": "Bolt", "category": "Parts",
             "is_active": True, "variants": [_variant(f"60000000-0000-4000-8000-0000000008{n:02d}",
                                                      f"Size {n}", "5") for n in range(25)]})
        for n in range(20):
            self.option(f"60000000-0000-4000-8000-0000000008{n:02d}")
        self.assertEqual(len(self.items()), 20)
        reply = self.option("60000000-0000-4000-8000-000000000820")
        self.assertEqual(len(self.items()), 20)
        self.assertIn("20 items", reply.text)
        self.assertIn("Get quotation", self.button_titles(reply))
        self.assert_limits(reply)

    def test_a_twenty_line_list_still_fits_the_message_limits(self):
        self.world.products.append(
            {"id": "50000000-0000-4000-8000-000000000777",
             "name": "A very long product name to stress the width of every list line", "category": "X",
             "is_active": True, "variants": [_variant(f"60000000-0000-4000-8000-0000000007{n:02d}",
                                                      f"Option number {n} with a long name", "99999.99")
                                             for n in range(20)]})
        for n in range(20):
            vid = f"60000000-0000-4000-8000-0000000007{n:02d}"
            self.option(vid)
            reply = self.qty(vid, 10)
        self.assert_limits(reply)
        self.assertIn("more", reply.body)  # long lists say how many lines were left out

    def test_forged_or_malformed_quantity_ids_change_nothing(self):
        self.option(HEADLAMP)
        for arg in ("99-" + HEADLAMP, "0-" + HEADLAMP, "x-" + HEADLAMP, "2-not-a-uuid"):
            self.step("qty", arg)
        self.assertIsNone(self.items()[0].get("quantity"))

    def test_expired_tap_shows_the_menu_again(self):
        expired = menu.make_action("qty", f"2-{HEADLAMP}", now=NOW - 7200)
        reply = menu.handle_action(self.ctx, expired, now=NOW)
        self.assertIn("expired", reply.text)
        self.assertEqual(self.items(), [])

    def test_stale_quantity_tap_after_start_again_does_not_recreate_the_line(self):
        self.option(HEADLAMP)
        self.step("qnew")
        reply = self.qty(HEADLAMP, 3)
        self.assertEqual(self.items(), [])
        self.assertIn("changed", reply.text)


class SwitchesAndIsolationTests(Base):
    def test_quotations_off_keeps_the_old_order_text_and_stores_nothing(self):
        ctx = _ctx(self.world, document={"currency": "KES", "configuration": {}})
        reply = menu._option(ctx, HEADLAMP, now=NOW)
        self.assertIn("To order this", reply.text)
        self.assertEqual(self.world.briefs, {})
        blocked = menu.handle_action(ctx, menu.make_action("qadd", now=NOW), now=NOW)
        self.assertNotIn("Add another", " ".join(self.button_titles(blocked)))

    def test_sending_off_never_opens_a_request(self):
        ctx = _ctx(self.world, settings=SimpleNamespace(whatsapp_send_enabled=False,
                                                        app_database_url="x"))
        menu._option(ctx, HEADLAMP, now=NOW)
        self.assertEqual(self.world.briefs, {})

    def test_every_store_call_is_scoped_to_the_tenant(self):
        self.option(HEADLAMP)
        self.qty(HEADLAMP, 1)
        self.step("qchg")
        self.say("remove the left headlamp")
        self.assertEqual(set(self.world.tenant_calls), {TENANT})

    def test_another_tenants_request_is_untouched(self):
        self.world.briefs[(OTHER_TENANT, CONVERSATION)] = {
            "brief": {"items": [{"product_name": "Secret", "quantity": 1}]}, "status": "collecting",
            "missing_fields": []}
        self.option(HEADLAMP)
        self.step("qnew")
        self.assertEqual(self.world.briefs[(OTHER_TENANT, CONVERSATION)]["brief"]["items"][0]
                         ["product_name"], "Secret")


class TypedRemoveAndCancelTests(Base):
    def setUp(self):
        super().setUp()
        for vid in (HEADLAMP, OIL_FILTER):
            self.option(vid)
            self.qty(vid, 2)

    def test_remove_the_oil_filter(self):
        step = self.say("remove the oil filter")
        self.assertEqual((step.kind, step.details["screen"]), ("menu", "summary"))
        self.assertEqual([i["product_name"] for i in self.items()],
                         ["Toyota Axio headlamp, 2012 to 2018"])
        self.assertIn("Removed Oil filter", step.text)

    def test_remove_with_plural_please_and_swahili(self):
        self.say("Please remove the oil filters please")
        self.assertEqual(len(self.items()), 1)
        self.say("ondoa headlamp")
        self.assertEqual(self.items(), [])

    def test_remove_ambiguous_shows_the_change_list_and_removes_nothing(self):
        self.option(BULB_SINGLE)
        self.option(BULB_PAIR)
        step = self.say("remove the bulb")
        self.assertEqual(step.details["screen"], "change")
        self.assertEqual(len(self.items()), 4)

    def test_remove_something_not_on_the_list_is_left_to_the_assistant(self):
        step = self.say("remove the spark plug")
        self.assertIsNone(step)
        self.assertEqual(len(self.items()), 2)

    def test_cancel_the_quotation_clears_and_confirms_in_english(self):
        step = self.say("cancel the quotation")
        self.assertEqual(step.kind, "ask")
        self.assertIn("cancelled", step.text)
        self.assertEqual(self.items(), [])
        self.assertIsNone(saas_quotations.active_brief(None, TENANT, CONVERSATION))
        self.assertEqual(self.world.quotations, [])

    def test_futa_quotation_clears_and_confirms_in_swahili(self):
        step = self.say("futa quotation")
        self.assertIn("nimefuta", step.text)
        self.assertEqual(self.items(), [])

    def test_cancel_with_nothing_open_changes_nothing(self):
        self.step("qnew")
        step = self.say("cancel my quotation")
        self.assertIn("don't have an open quotation request", step.text)
        self.assertEqual(self.world.quotations, [])

    def test_booking_and_order_cancellations_are_not_taken(self):
        for text in ("cancel my booking", "Cancel my order", "cancel the appointment",
                     "please cancel booking quotation order"):
            self.assertFalse(quotation_flow.is_cancel_request(text), text)
        self.assertTrue(quotation_flow.is_cancel_request("Cancel the quotation please"))
        self.assertEqual(len(self.items()), 2)


class RemoveParsingTests(unittest.TestCase):
    ITEMS = [{"product_name": "Oil filter"}, {"product_name": "Wiper blade"}]

    def test_removal_wording_matches_only_named_items(self):
        self.assertEqual(quotation_flow.remove_matches("remove the oil filter", self.ITEMS),
                         ("oil filter", [0]))
        self.assertEqual(quotation_flow.remove_matches("Please delete my wiper blades", self.ITEMS),
                         ("wiper blades", [1]))
        self.assertEqual(quotation_flow.remove_matches("remove the spark plug", self.ITEMS),
                         ("spark plug", []))

    def test_ordinary_text_is_not_a_removal(self):
        for text in ("removal of stains", "how do I remove a stain? it is urgent and long "
                     + "x" * 120, "drop me a price", "oil filter"):
            self.assertIsNone(quotation_flow.remove_matches(text, self.ITEMS), text)


# ---------------------------------------------------------------------------
# The webhook: taps and typed numbers, with every send and the store patched
# ---------------------------------------------------------------------------
from platform_admin.services import whatsapp as _whatsapp  # noqa: E402,F401

try:
    from .test_whatsapp_menu import DOC_ENABLED, WebhookMenuRouteTests
    from .webhook_dispatch_support import fake_dispatch, fake_state
except ImportError:  # discovery inside the tests directory
    from test_whatsapp_menu import DOC_ENABLED, WebhookMenuRouteTests  # type: ignore[no-redef]
    from webhook_dispatch_support import fake_dispatch, fake_state  # type: ignore[no-redef]

ROUTE_DOC = {**DOC_ENABLED, "configuration": {**DOC_ENABLED["configuration"],
                                              "quotations": {"enabled": True}}}


@mock.patch("platform_admin.routes.outbound_dispatch.dispatch_reply", new=fake_dispatch)
@mock.patch("platform_admin.routes.conversation_control.get_state", new=fake_state)
class WebhookTests(Base):
    state = fake_state

    def setUp(self):
        super().setUp()
        self.route = WebhookMenuRouteTests("test_menu_command_sends_a_list_and_skips_the_ai")
        WebhookMenuRouteTests.setUp(self.route)
        self.addCleanup(self.route.tearDown)
        self.route.load.return_value = ROUTE_DOC
        for name, value in (
                ("_deliver_quotation_pdf", {"outcome": "sent"}),
                ("_schedule_followups", None), ("_maybe_ask_consent", None),
                ("_record_platform_turn", None)):
            patch = mock.patch(f"platform_admin.routes.{name}", return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        self.sent_text = mock.patch("platform_admin.routes._send_platform_text",
                                    return_value={"state": "sent"})
        self.platform_text = self.sent_text.start()
        self.addCleanup(self.sent_text.stop)
        named = mock.patch("platform_admin.routes.customer_service.get_or_create_customer",
                           return_value={"id": "customer-1", "name": "Test Customer"})
        named.start()
        self.addCleanup(named.stop)
        self.n = 0

    def post_tap(self, action_id, kind="list_reply"):
        self.n += 1
        return self.route._post(self.route._tap_payload(
            action_id, message_id=f"wamid.tap-{self.n}", kind=kind))

    def post_text(self, body):
        self.n += 1
        return self.route._post(self.route._text_payload(body, message_id=f"wamid.txt-{self.n}"))

    def test_option_tap_sends_the_quantity_list_and_never_the_ai(self):
        response = self.post_tap(menu.make_action("opt", HEADLAMP))
        self.assertEqual(response.status_code, 200)
        self.route.send_list.assert_called_once()
        self.route.engine.assert_not_called()
        titles = [r["title"] for s in self.route.send_list.call_args.kwargs["sections"]
                  for r in s["rows"]]
        self.assertEqual(titles[:7], ["1", "2", "3", "4", "5", "6", "10"])

    def test_quantity_tap_sends_the_list_with_three_buttons(self):
        self.post_tap(menu.make_action("opt", HEADLAMP))
        self.post_tap(menu.make_action("qty", f"2-{HEADLAMP}"))
        buttons = self.route.send_buttons.call_args.kwargs["buttons"]
        self.assertEqual([b["title"] for b in buttons],
                         ["Add another item", "Get quotation", "Change list"])
        self.assertEqual(self.world.quotations, [])

    def test_typed_number_after_two_taps_goes_to_the_asked_item_and_shows_the_list(self):
        self.post_tap(menu.make_action("opt", HEADLAMP))
        self.post_tap(menu.make_action("opt", BULB_SINGLE))
        response = self.post_text("2")
        self.assertEqual(response.status_code, 200, response.json)
        by_name = {i["product_name"]: i.get("quantity") for i in self.items_of("tenant-1")}
        self.assertEqual(by_name["H4 headlamp bulb"], 2)
        self.assertIsNone(by_name["Toyota Axio headlamp, 2012 to 2018"])
        self.assertEqual(self.world.quotations, [])
        # The headlamp is still asked about, by name, with the quantity list.
        last = self.route.send_list.call_args.kwargs
        self.assertIn("How many Toyota Axio headlamp", last["body"])
        self.assertEqual([r["title"] for s in last["sections"] for r in s["rows"]][:3],
                         ["1", "2", "3"])
        self.assertTrue(next(i for i in self.items_of("tenant-1")
                             if i["product_name"].startswith("Toyota")).get("asked"))

    def items_of(self, tenant):
        row = self.world.briefs.get((tenant, "conversation-1")) or {}
        return list((row.get("brief") or {}).get("items") or [])

    def test_get_quotation_tap_issues_one_quotation_and_a_replayed_tap_adds_none(self):
        self.post_tap(menu.make_action("opt", HEADLAMP))
        self.post_tap(menu.make_action("qty", f"1-{HEADLAMP}"))
        self.post_tap(menu.make_action("opt", BULB_SINGLE))
        self.post_tap(menu.make_action("qty", f"2-{BULB_SINGLE}"))
        response = self.post_tap(menu.make_action("qget"), kind="button_reply")
        self.assertEqual(response.json.get("quotation_step"), "quotation")
        self.assertEqual(len(self.world.quotations), 1)
        self.assertEqual(Decimal(self.world.quotations[0]["total"]), Decimal("13600.00"))
        # A second tap finds no open request: nothing more is issued.
        self.post_tap(menu.make_action("qget"), kind="button_reply")
        self.assertEqual(len(self.world.quotations), 1)

    def test_tap_with_menu_off_is_ignored(self):
        self.route.load.return_value = {}
        response = self.post_tap(menu.make_action("opt", HEADLAMP))
        self.assertTrue(response.json.get("ignored"))
        self.assertEqual(self.world.briefs, {})

    def test_paused_chat_gets_nothing_and_the_request_is_untouched(self):
        with mock.patch("platform_admin.routes.conversation_control.get_state",
                        new=lambda *a, **k: ("human_active", False)):
            self.post_tap(menu.make_action("opt", HEADLAMP))
            self.post_tap(menu.make_action("qty", f"2-{HEADLAMP}"))
            self.post_tap(menu.make_action("qget"), kind="button_reply")
        self.route.send_list.assert_not_called()
        self.route.send_buttons.assert_not_called()
        self.route.send_text.assert_not_called()
        self.assertEqual(self.world.briefs, {})
        self.assertEqual(self.world.quotations, [])


if __name__ == "__main__":
    unittest.main()
