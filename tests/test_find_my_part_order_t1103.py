"""T1103: "Find my part" ends in Place order (no PDF) and an old unfinished list is never merged
silently.

Database-free: the in-memory World of the T1094 tests, the T1099 alert/order fakes and an
in-memory ``update_brief``. Nothing is sent; all names, numbers and prices are fake.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import unittest
from decimal import Decimal
from unittest import mock

try:
    from .test_quote_order_t1099 import OrderBase, OTHER_WA
    from .test_menu_quote_t1094 import (
        BULB_PAIR, BULB_SINGLE, CONVERSATION, HEADLAMP, NOW, OIL_FILTER, TENANT, WIPER,
    )
except ImportError:  # discovery inside the tests directory
    from test_quote_order_t1099 import OrderBase, OTHER_WA  # type: ignore[no-redef]
    from test_menu_quote_t1094 import (  # type: ignore[no-redef]
        BULB_PAIR, BULB_SINGLE, CONVERSATION, HEADLAMP, NOW, OIL_FILTER, TENANT, WIPER,
    )

from platform_admin.services import menu, quotation_flow, quote_order, single_order
from saas import quotations as saas_quotations

FLOW = {"enabled": True, "flow_id": "1234567890", "cta": "Open form", "label": "Find my part",
        "first_screen": "START", "quote_screen": "QUOTE"}
HEADLAMP_NAME = "Toyota Axio headlamp, 2012 to 2018"
OLD_LIST = [{"product_name": HEADLAMP_NAME, "variant": "Left", "weight_kg": None, "quantity": 2}]


def flow_ctx(ctx, ends_in="order", place_order=True, flow=FLOW):
    configuration = dict(ctx.document["configuration"])
    configuration["quotations"] = {"enabled": True, "place_order": place_order}
    raw = dict(flow)
    if ends_in is not None:
        raw["single_part_ends_in"] = ends_in
    configuration["menu"] = {"enabled": True, "flow": raw}
    return dataclasses.replace(ctx, document={**ctx.document, "configuration": configuration})


def titles(reply):
    return [b["title"] for b in reply.buttons]


class Base(OrderBase):
    def setUp(self):
        super().setUp()
        world = self.world

        class Catalogue:
            def __init__(self, tenant_id, *_a, **_k):
                world.tenant_calls.append(tenant_id)

            def list_active_products(self):
                return world.active()

        def update_brief(settings, tenant_id, conversation_id, wa, patch):
            row = world.briefs.get((tenant_id, str(conversation_id)))
            merged = saas_quotations._merge_brief((row or {}).get("brief"), patch)  # noqa: SLF001
            evaluation = saas_quotations.evaluate_brief(settings, tenant_id, merged)
            status = ("handed_over" if evaluation["needs_staff"]
                      else "ready" if not evaluation["missing"] else "collecting")
            return world.save_brief(settings, tenant_id, conversation_id, wa, merged,
                                    status=status, missing=evaluation["missing"])

        for target in (mock.patch.object(menu, "CatalogueService", Catalogue),
                       mock.patch.object(menu.quotation_service, "update_brief", update_brief)):
            target.start()
            self.addCleanup(target.stop)
        self.world.products[3]["variants"][0].update(price="300.00", stock_quantity=10)
        self.ctx = flow_ctx(self.order_ctx())
        self.counter_ = 0

    # -- helpers ----------------------------------------------------------------------------
    def brief(self):
        return (self.world.briefs.get((TENANT, CONVERSATION)) or {}).get("brief") or {}

    def old_list(self, items=None):
        self.world.briefs[(TENANT, CONVERSATION)] = {
            "status": "collecting", "missing_fields": [], "customer_wa_id": self.ctx.wa_id,
            "brief": {"items": copy.deepcopy(items if items is not None else OLD_LIST)}}

    def find(self, item="Wiper blade", quantity="1", ctx=None, **extra):
        payload = {"choice": "quote_request", "item": item, "quantity": quantity, **extra}
        return menu.handle_flow_reply(
            ctx or self.ctx, menu.parse_flow_response(json.dumps(payload)))

    def button(self, reply, title):
        return next(b["id"] for b in reply.buttons if b["title"] == title)

    def press(self, reply, title, ctx=None):
        return menu.handle_action(ctx or self.ctx, self.button(reply, title))

    def items_on_list(self):
        return [(i.get("product_name"), i.get("quantity")) for i in self.brief().get("items") or []]

    def assert_no_quotation(self):
        self.assertEqual(self.world.quotations, [])

    def place_one(self, how="p"):
        reply = self.find()
        ask = self.press(reply, "Place order")
        self.assertEqual(titles(ask), ["Pick up", "Delivery"])
        return reply, ask, menu.handle_action(
            self.ctx, self.button(ask, "Pick up" if how == "p" else "Delivery"))


class SettingTests(unittest.TestCase):
    def test_only_the_exact_value_order_switches_it_on(self):
        for value, expected in (("order", "order"), ("quotation", "quotation"), (None, "quotation"),
                                ("Order", "quotation"), ("", "quotation"), (True, "quotation"),
                                ("orders", "quotation")):
            doc = {"configuration": {"menu": {"flow": {"single_part_ends_in": value}}}}
            self.assertEqual(single_order.setting_value(doc), expected, value)
        self.assertEqual(single_order.setting_value(None), "quotation")
        self.assertEqual(single_order.setting_value({"configuration": {"menu": {"flow": 3}}}),
                         "quotation")

    def test_bot_studio_saves_only_the_two_values_and_shows_the_field(self):
        from platform_admin.services import bot_config  # noqa: PLC0415

        def patch(**form):
            return bot_config._flow_patch(bot_config.SubmittedForm(form))  # noqa: SLF001

        self.assertEqual(patch(menu_flow_single_part_ends_in="order")["single_part_ends_in"], "order")
        self.assertEqual(patch(menu_flow_single_part_ends_in="quotation")["single_part_ends_in"],
                         "quotation")
        with self.assertRaises(Exception):
            patch(menu_flow_single_part_ends_in="pdf")
        self.assertNotIn("single_part_ends_in", patch(menu_flow_quote_screen="QUOTE"))
        self.assertEqual(bot_config._flow_field_values(  # noqa: SLF001
            {"menu": {"flow": {"single_part_ends_in": "order"}}})["menu_flow_single_part_ends_in"],
                         "order")
        self.assertEqual(bot_config._flow_field_values({})["menu_flow_single_part_ends_in"],  # noqa: SLF001
                         "quotation")
        text = open("platform_admin/templates/tenant_studio.html", encoding="utf-8").read()
        self.assertIn('name="menu_flow_single_part_ends_in"', text)


class OrderReplyTests(Base):
    def test_one_part_no_quotation_no_pdf_the_price_and_three_buttons(self):
        reply = self.find(quantity="2")
        self.assertFalse(reply.issue_quotation)
        self.assert_no_quotation()
        self.assertIn("2 x Wiper blade", reply.text)
        self.assertIn("Price each: KES 300.00", reply.text)
        self.assertIn("Total: KES 600.00", reply.text)
        self.assertIn("Our team will confirm the fit and how to pay.", reply.text)
        self.assertEqual(titles(reply), ["Place order", "Talk to staff", "Main menu"])
        self.assert_limits(reply)
        self.assertEqual(self.orders.created, 0)
        self.assertEqual(self.find(quantity="1").text.count("Total: KES 300.00"), 1)

    def test_the_price_is_the_live_catalogue_never_the_form(self):
        self.world.products[3]["variants"][0]["price"] = "350.00"
        reply = self.find(quantity="1", price="1.00", total="1.00")
        self.assertIn("Total: KES 350.00", reply.text)

    def test_missing_quantity_is_asked_then_ends_in_the_order_reply_not_a_pdf(self):
        reply = self.find(quantity="")
        self.assertTrue(reply.issue_quotation)  # the existing path asks, as today
        self.assertTrue(single_order.find_part_live(self.brief()))
        step = quotation_flow.run(
            self.ctx.settings, tenant_id=TENANT, conversation_id=CONVERSATION,
            customer_key=self.ctx.wa_id, customer_name="Test Customer", message_id="m1", text="",
            brief=saas_quotations.active_brief(self.ctx.settings, TENANT, CONVERSATION),
            flow_request=True)
        self.assertEqual(step.kind, "ask")
        step = quotation_flow.run(
            self.ctx.settings, tenant_id=TENANT, conversation_id=CONVERSATION,
            customer_key=self.ctx.wa_id, customer_name="Test Customer", message_id="m2",
            text="2", brief=saas_quotations.active_brief(self.ctx.settings, TENANT, CONVERSATION))
        self.assertEqual(step.kind, "single_order")
        self.assert_no_quotation()
        reply = single_order.list_reply(self.ctx, allow_ask=True)
        self.assertIn("Total: KES 600.00", reply.text)
        self.assertEqual(titles(reply), ["Place order", "Talk to staff", "Main menu"])

    def test_switch_turned_off_before_the_answer_finishes_as_a_quotation_today(self):
        for off in ("setting", "place_order"):
            with self.subTest(off=off):
                self.setUp()
                self.find(quantity="")
                brief = saas_quotations.active_brief(self.ctx.settings, TENANT, CONVERSATION)
                self.assertTrue(single_order.find_part_live(brief["brief"]))
                step = quotation_flow.run(
                    self.ctx.settings, tenant_id=TENANT, conversation_id=CONVERSATION,
                    customer_key=self.ctx.wa_id, customer_name="Test Customer",
                    message_id="m2", text="2", brief=brief, find_part_ok=False)
                self.assertNotEqual(step.kind, "single_order")
                self.assertNotIn("find_part", self.brief())

    def test_missing_option_is_asked_then_ends_in_the_order_reply(self):
        reply = self.find(item="H4 headlamp bulb", quantity="2")
        self.assertTrue(reply.issue_quotation)
        brief = saas_quotations.active_brief(self.ctx.settings, TENANT, CONVERSATION)
        step = quotation_flow.run(
            self.ctx.settings, tenant_id=TENANT, conversation_id=CONVERSATION,
            customer_key=self.ctx.wa_id, customer_name="Test Customer", message_id="m1",
            text="", brief=brief, flow_request=True)
        self.assertEqual(step.kind, "ask")
        self.assertIn("Which option", step.text)
        brief = saas_quotations.active_brief(self.ctx.settings, TENANT, CONVERSATION)
        step = quotation_flow.run(
            self.ctx.settings, tenant_id=TENANT, conversation_id=CONVERSATION,
            customer_key=self.ctx.wa_id, customer_name="Test Customer", message_id="m2",
            text="Pair", brief=brief)
        self.assertEqual(step.kind, "single_order")
        self.assert_no_quotation()

    def test_out_of_stock_keeps_the_team_alert_and_the_buttons(self):
        self.out_of(WIPER)
        reply = self.find()
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("out of stock", reply.text)
        self.assertEqual(titles(reply), ["Talk to staff", "Main menu"])
        self.assertFalse(reply.issue_quotation)
        self.assertEqual(self.orders.created, 0)

    def test_part_not_found_keeps_the_alert_and_the_find_button(self):
        reply = self.find(item="Axio fog lamp")
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(titles(reply), ["Find my part", "Talk to staff", "Main menu"])

    def test_typing_quotation_after_the_order_reply_gives_the_pdf_once(self):
        self.find(quantity="2")
        brief = saas_quotations.active_brief(self.ctx.settings, TENANT, CONVERSATION)
        self.assertNotIn("find_part", brief["brief"])
        step = quotation_flow.run(
            self.ctx.settings, tenant_id=TENANT, conversation_id=CONVERSATION,
            customer_key=self.ctx.wa_id, customer_name="Test Customer", message_id="m9",
            text="nitumie quotation", brief=brief)
        self.assertEqual(step.kind, "quotation")
        self.assertIsNotNone(step.pdf)
        self.assertEqual(len(self.world.quotations), 1)

    def test_asking_for_a_quotation_in_words_mid_request_still_gives_the_pdf(self):
        self.find(quantity="")
        brief = saas_quotations.active_brief(self.ctx.settings, TENANT, CONVERSATION)
        step = quotation_flow.run(
            self.ctx.settings, tenant_id=TENANT, conversation_id=CONVERSATION,
            customer_key=self.ctx.wa_id, customer_name="Test Customer", message_id="m3",
            text="quotation please 3", brief=brief)
        self.assertEqual(step.kind, "quotation")


class OffAndUnchangedTests(Base):
    def test_every_other_setting_is_exactly_today(self):
        for ctx in (flow_ctx(self.order_ctx(), ends_in=None), flow_ctx(self.order_ctx(), "quotation"),
                    flow_ctx(self.order_ctx(), "pdf"), flow_ctx(self.order_ctx(), "order", place_order=False),
                    flow_ctx(self.order_ctx(), "order", flow={**FLOW, "enabled": False}),
                    dataclasses.replace(flow_ctx(self.order_ctx()),
                                        settings=type(self.ctx.settings)(
                                            **{**vars(self.ctx.settings), "whatsapp_send_enabled": False}))):
            with self.subTest(flow=ctx.document["configuration"]["menu"]["flow"].get("single_part_ends_in"),
                              place=ctx.document["configuration"]["quotations"]["place_order"]):
                self.world.briefs.clear()
                self.old_list()
                before = copy.deepcopy(self.brief())
                reply = self.find(ctx=ctx)
                self.assertFalse(single_order.mode(ctx))
                # as today: the old list is kept and the part is added to it, then quoted
                self.assertNotIn("Only this part", titles(reply))
                self.assertNotIn("hold", self.brief())
                self.assertNotIn("find_part", self.brief())
                if ctx.settings.whatsapp_send_enabled:
                    self.assertEqual(len(self.brief()["items"]), len(before["items"]) + 1)
                else:
                    self.assertEqual(self.brief()["items"], before["items"])  # nothing sent: as today

    def test_quote_list_is_unchanged(self):
        reply = menu.handle_flow_reply(self.ctx, menu.parse_flow_response(json.dumps(
            {"choice": "quote_list", "parts": ["c-001"], "s1": "c-001", "q1": "1"})), now=NOW)
        self.assertEqual(titles(reply), ["Add another item", "Get quotation", "Change list"])
        self.assertNotIn("find_part", self.brief())

    def test_other_choices_are_unchanged(self):
        for choice in ("demo_request", "talk_to_team", "plan_pro"):
            reply = menu.handle_flow_reply(self.ctx, menu.parse_flow_response(
                json.dumps({"choice": choice})), now=NOW)
            self.assertNotIn("Place order", titles(reply))


class PlaceOrderTests(Base):
    def test_pick_up_creates_one_order_one_alert_and_clears_the_list(self):
        _reply, _ask, done = self.place_one("p")
        self.assertEqual(self.orders.created, 1)
        order = next(iter(self.orders.orders.values()))
        self.assertEqual(order["fulfilment"], "pickup")
        self.assertEqual(order["status"], "pending_payment")
        self.assertEqual(order["total"], Decimal("300.00"))
        self.assertEqual(order["whatsapp_wa_id"], self.ctx.wa_id)
        self.assertIn("Order ORD-0001 received: 1 x Wiper blade – Standard", done.text)
        self.assertIn("Our team will confirm the fit and how to pay.", done.text)
        self.assertTrue(done.consent_due)
        self.assertEqual(len(self.alerts), 1)
        self.assertNotIn("quotation", self.alerts[0]["text"].split("Total:")[1].split("\n")[0].replace(
            "no quotation", ""))
        self.assert_no_quotation()  # no quotation row, no quotation number used
        self.assertEqual(self.items_on_list(), [])  # the ordered items left the open list
        self.assert_not_silenced()

    def test_delivery_asks_for_the_place_and_stores_it_on_the_order(self):
        _r, _a, ask = self.place_one("d")
        self.assertIn("Where should we deliver?", ask.text)
        self.assertEqual(self.orders.created, 0)
        done = quote_order.handle_text(self.ctx, "Westlands, Nairobi")
        self.assertEqual(self.orders.created, 1)
        order = next(iter(self.orders.orders.values()))
        self.assertEqual((order["fulfilment"], order["delivery_location"]),
                         ("delivery", "Westlands, Nairobi"))
        self.assertIn("received", done.text)
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("Delivery to: Westlands, Nairobi", self.alerts[0]["text"])

    def test_the_chassis_note_reaches_the_staff_alert(self):
        reply = self.find(details="Chassis NZE141-0000000 (fake)")
        ask = self.press(reply, "Place order")
        menu.handle_action(self.ctx, self.button(ask, "Pick up"))
        self.assertIn("Chassis NZE141-0000000 (fake)", self.alerts[0]["text"])

    def test_a_double_tap_a_duplicate_webhook_and_an_old_button_make_one_order(self):
        reply = self.find()
        ask = self.press(reply, "Place order")
        pickup = self.button(ask, "Pick up")
        first = menu.handle_action(self.ctx, pickup)
        second = menu.handle_action(self.ctx, pickup)  # double tap / duplicate webhook
        old = self.press(reply, "Place order")  # the old Place order button
        again = menu.handle_action(self.ctx, self.button(ask, "Delivery"))
        self.assertEqual(self.orders.created, 1)
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("received", first.text)
        for later in (second, old, again):
            self.assertIn("already received", later.text)
            self.assertIn("ORD-0001", later.text)
        self.assertEqual(self.items_on_list(), [])

    def test_a_new_find_my_part_after_the_order_does_not_ask_about_ordered_items(self):
        self.find()
        self.press(self.press(self.find(), "Place order") and self.find(), "Place order")
        # place the first order properly
        self.world.briefs.clear()
        reply = self.find()
        ask = self.press(reply, "Place order")
        menu.handle_action(self.ctx, self.button(ask, "Pick up"))
        nxt = self.find(item="Oil filter")
        self.assertEqual(titles(nxt), ["Place order", "Talk to staff", "Main menu"])
        self.assertIn("1 x Oil filter", nxt.text)
        self.assertNotIn("Wiper", nxt.text)

    def test_typed_place_order_places_the_latest_find_my_part_request(self):
        self.find()
        ask = quote_order.handle_text(self.ctx, "place order")
        self.assertEqual(titles(ask), ["Pick up", "Delivery"])

    def test_price_change_out_of_stock_or_a_removed_option_create_nothing(self):
        cases = {
            "price": lambda: self.world.products[3]["variants"][0].update(price="320.00"),
            "stock": lambda: self.out_of(WIPER),
            "more": lambda: self.world.products[3]["variants"][0].update(stock_quantity=0,
                                                                          availability="IN_STOCK"),
            "removed": lambda: self.world.products[3]["variants"][0].update(is_active=False),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.world.products[3]["variants"][0].update(
                    price="300.00", availability="IN_STOCK", is_active=True, stock_quantity=10)
                self.world.briefs.clear()
                reply = self.find()
                ask = self.press(reply, "Place order")
                change()
                for tap in (self.button(ask, "Pick up"), self.button(reply, "Place order")):
                    told = menu.handle_action(self.ctx, tap)
                    self.assertIn("I haven't placed an order", told.text)
                self.assertEqual(self.orders.created, 0)
                self.assertEqual(self.alerts, [])

    def test_the_price_check_names_the_change(self):
        reply = self.find()
        self.world.products[3]["variants"][0]["price"] = "320.00"
        told = self.press(reply, "Place order")
        self.assertIn("the price of Wiper blade – Standard changed from KES 300.00 to KES 320.00", told.text)

    def test_another_customer_or_tenant_gets_nothing_and_sees_nothing(self):
        reply = self.find()
        ask = self.press(reply, "Place order")
        pickup = self.button(ask, "Pick up")
        other_conversation = "20000000-0000-4000-8000-0000000000ff"
        other = dataclasses.replace(self.ctx, wa_id=OTHER_WA,
                                    conversation={"id": other_conversation})
        stranger = menu.handle_action(other, pickup)
        self.assertIn("no longer open", stranger.text)
        other_tenant = dataclasses.replace(self.ctx, tenant_id="tenant-other")
        told = menu.handle_action(other_tenant, pickup)
        self.assertNotIn("ORD-", told.text)
        self.assertEqual(self.orders.created, 0)
        # after the real order, another customer's old button still shows nothing about it
        menu.handle_action(self.ctx, pickup)
        peek = menu.handle_action(other, pickup)
        self.assertNotIn("ORD-", peek.text)
        self.assertNotIn("Wiper", peek.text)
        self.assertEqual(self.orders.created, 1)

    def test_another_customer_key_on_the_same_conversation_cannot_order(self):
        reply = self.find()
        ask = self.press(reply, "Place order")
        pickup, place_btn = self.button(ask, "Pick up"), self.button(reply, "Place order")
        # same tenant and SAME conversation, different customer key
        other = dataclasses.replace(self.ctx, wa_id=OTHER_WA)
        for button in (place_btn, pickup, self.button(ask, "Delivery")):
            told = menu.handle_action(other, button)
            self.assertNotIn("Wiper", told.text)
            self.assertNotIn("ORD-", told.text)
        self.assertEqual(self.orders.created, 0)
        self.assertIsNotNone(single_order.live_direct(self.ctx))
        self.assertIsNone(single_order.live_direct(other))
        menu.handle_action(self.ctx, pickup)
        self.assertEqual(self.orders.created, 1)

    def test_a_listed_quotation_after_find_my_part_is_not_orderable_twice(self):
        reply = self.find(quantity="2")
        brief = saas_quotations.active_brief(self.ctx.settings, TENANT, CONVERSATION)
        quotation_flow.run(
            self.ctx.settings, tenant_id=TENANT, conversation_id=CONVERSATION,
            customer_key=self.ctx.wa_id, customer_name="Test Customer", message_id="m9",
            text="quotation", brief=brief)
        self.world.clear_brief(self.ctx.settings, TENANT, CONVERSATION)
        told = self.press(reply, "Place order")
        self.assertIn("no longer open", told.text)
        self.assertEqual(self.orders.created, 0)

    def test_switching_the_setting_off_makes_old_buttons_unavailable(self):
        reply = self.find()
        off = flow_ctx(self.order_ctx(), "quotation")
        told = menu.handle_action(off, self.button(reply, "Place order"))
        self.assertIn("isn't available right now", told.text)
        self.assertEqual(self.orders.created, 0)

    def test_the_quotation_place_order_path_is_exactly_as_today(self):
        ask = menu.handle_action(self.ctx, menu.make_action("qop", "50000000-0000-4000-8000-000000000001",
                                                            now=NOW), now=NOW)
        self.assertEqual(titles(ask), ["Pick up", "Delivery"])
        done = menu.handle_action(self.ctx, menu.make_action(
            "qof", "p-50000000-0000-4000-8000-000000000001", now=NOW), now=NOW)
        self.assertEqual(self.orders.created, 1)
        self.assertEqual(next(iter(self.orders.orders.values()))["idempotency_key"],
                         "quotation:50000000-0000-4000-8000-000000000001")
        self.assertIn("(quotation Q-1)", self.alerts[0]["text"])
        self.assertIn("received", done.text)


class OldListTests(Base):
    def test_an_old_list_is_named_and_nothing_is_merged(self):
        self.old_list()
        reply = self.find()
        self.assertEqual(titles(reply), ["Only this part", "Add to my list", "Main menu"])
        self.assertIn("2 x Toyota Axio headlamp, 2012 to 2018 – Left", reply.text)
        self.assertIn("Wiper blade", reply.text)
        self.assertEqual(self.items_on_list(), [(HEADLAMP_NAME, 2)])  # the new part is NOT on it
        self.assertIn("hold", self.brief())
        self.assertEqual(self.orders.created, 0)
        self.assert_no_quotation()
        self.assert_limits(reply)

    def test_only_this_part_clears_the_old_items_and_orders_the_new_one(self):
        self.old_list()
        question = self.find()
        reply = self.press(question, "Only this part")
        self.assertEqual(self.items_on_list(), [("Wiper blade", 1)])
        self.assertIn("1 x Wiper blade", reply.text)
        self.assertNotIn("headlamp", reply.text)
        ask = self.press(reply, "Place order")
        menu.handle_action(self.ctx, self.button(ask, "Pick up"))
        order = next(iter(self.orders.orders.values()))
        self.assertEqual([i["name"] for i in self.orders.items[order["id"]]], ["Wiper blade – Standard"])
        self.assertNotIn("hold", self.brief())

    def test_add_to_my_list_orders_both_with_the_right_total(self):
        self.old_list()
        reply = self.press(self.find(quantity="3"), "Add to my list")
        self.assertIn("2 x Toyota Axio headlamp, 2012 to 2018: KES 16,000.00", reply.text)
        self.assertIn("3 x Wiper blade: KES 900.00", reply.text)
        self.assertIn("Total: KES 16,900.00", reply.text)
        self.assertEqual(titles(reply), ["Place order", "Talk to staff", "Main menu"])
        ask = self.press(reply, "Place order")
        menu.handle_action(self.ctx, self.button(ask, "Pick up"))
        order = next(iter(self.orders.orders.values()))
        self.assertEqual(order["total"], Decimal("16900.00"))
        self.assertEqual(self.items_on_list(), [])

    def test_main_menu_keeps_the_old_list_and_drops_the_new_part(self):
        self.old_list()
        reply = self.press(self.find(), "Main menu")
        self.assertIn("kept your list as it was", reply.text)
        self.assertEqual(self.items_on_list(), [(HEADLAMP_NAME, 2)])
        self.assertNotIn("hold", self.brief())

    def test_an_expired_question_gives_a_clear_answer_and_merges_nothing(self):
        self.old_list()
        question = self.find()
        later = single_order._now() + single_order.STATE_TTL_SECONDS + 5  # noqa: SLF001
        for title in ("Only this part", "Add to my list", "Main menu"):
            with mock.patch.object(single_order, "_now", return_value=later):
                reply = self.press(question, title)
            self.assertIn("That question has expired", reply.text)
            self.assertEqual(self.items_on_list(), [(HEADLAMP_NAME, 2)])
        self.assertEqual(self.orders.created, 0)

    def test_an_answered_or_unknown_question_changes_nothing(self):
        self.old_list()
        question = self.find()
        self.press(question, "Main menu")
        again = self.press(question, "Add to my list")  # an old button after the answer
        self.assertIn("expired", again.text)
        self.assertEqual(self.items_on_list(), [(HEADLAMP_NAME, 2)])
        bogus = menu.handle_action(self.ctx, menu.make_action("fsa", "not-a-hold"))
        self.assertIn("expired", bogus.text)

    def test_another_customers_question_button_does_nothing(self):
        self.old_list()
        question = self.find()
        other = dataclasses.replace(self.ctx, wa_id=OTHER_WA,
                                    conversation={"id": "20000000-0000-4000-8000-0000000000ff"})
        told = menu.handle_action(other, self.button(question, "Add to my list"))
        self.assertIn("expired", told.text)
        self.assertEqual(self.items_on_list(), [(HEADLAMP_NAME, 2)])
        self.assertIn("hold", self.brief())

    def test_another_customer_key_on_the_same_conversation_cannot_answer_the_question(self):
        self.old_list()
        question = self.find()
        other = dataclasses.replace(self.ctx, wa_id=OTHER_WA)
        for title in ("Only this part", "Add to my list", "Main menu"):
            told = menu.handle_action(other, self.button(question, title))
            self.assertNotIn("Wiper", told.text)
            self.assertNotIn(HEADLAMP_NAME, told.text)
        self.assertEqual(self.items_on_list(), [(HEADLAMP_NAME, 2)])
        self.assertIn("hold", self.brief())
        self.assertEqual(self.orders.created, 0)

    def test_the_same_part_as_the_only_item_replaces_the_quantity_without_a_question(self):
        self.old_list([{"product_name": "Wiper blade", "variant": "Standard", "weight_kg": None,
                        "quantity": 2}])
        reply = self.find(quantity="5")
        self.assertEqual(titles(reply), ["Place order", "Talk to staff", "Main menu"])
        self.assertIn("5 x Wiper blade", reply.text)
        self.assertEqual(self.items_on_list(), [("Wiper blade", 5)])

    def test_old_list_then_a_part_missing_its_quantity_or_option_is_held_not_lost(self):
        for label, kwargs in (("quantity", {"quantity": ""}),
                              ("option", {"item": "H4 headlamp bulb", "quantity": "2"}),
                              ("unmatched option", {"item": "H4 headlamp bulb", "quantity": "2",
                                                    "size": "Nonexistent"})):
            with self.subTest(label=label):
                self.setUp()
                self.old_list()
                question = self.find(**kwargs)
                self.assertEqual(titles(question), ["Only this part", "Add to my list", "Main menu"])
                self.assertEqual(self.items_on_list(), [(HEADLAMP_NAME, 2)])
                self.assertIn("hold", self.brief())
                self.assert_no_quotation()
                self.assertEqual(self.orders.created, 0)
                asked = self.press(question, "Only this part")
                self.assertEqual(titles(asked), ["Talk to staff", "Main menu"])
                self.assertNotIn(HEADLAMP_NAME, self.items_on_list()[0][0])
                self.assertNotIn("hold", self.brief())
                self.assertTrue(single_order.find_part_live(self.brief()))

    def test_same_product_without_a_matching_option_is_not_the_same_part(self):
        # Review finding: a multi-option product already on the old list, then the same product
        # with no option or an unmatched option, must be held and asked about, not merged.
        for label, kwargs in (("no option", {}), ("unmatched option", {"size": "Nonexistent"})):
            with self.subTest(label=label):
                self.setUp()
                self.old_list([{"product_name": "H4 headlamp bulb", "variant": "12V", "quantity": 1}])
                question = self.find(item="H4 headlamp bulb", quantity="2", **kwargs)
                self.assertEqual(titles(question), ["Only this part", "Add to my list", "Main menu"])
                self.assertEqual(self.items_on_list(), [("H4 headlamp bulb", 1)])
                self.assertIn("hold", self.brief())
                self.assertEqual(self.orders.created, 0)
                self.assert_no_quotation()

    def test_a_part_that_cannot_be_ordered_never_joins_an_old_list(self):
        self.old_list()
        self.out_of(WIPER)
        reply = self.find()
        self.assertEqual(titles(reply), ["Talk to staff", "Main menu"])
        self.assertEqual(self.items_on_list(), [(HEADLAMP_NAME, 2)])
        self.assertNotIn("hold", self.brief())

    def test_the_twenty_item_limit_is_kept(self):
        self.old_list([{"product_name": f"Old part {k}", "variant": "x", "quantity": 1}
                       for k in range(20)])
        question = self.find()
        reply = self.press(question, "Add to my list")
        self.assertIn("list is full", reply.text)
        self.assertEqual(len(self.brief()["items"]), 20)
        self.assertEqual(self.orders.created, 0)

    def test_lines_that_cannot_be_used_are_left_out_with_a_reason(self):
        self.old_list()
        question = self.find()
        self.out_of(HEADLAMP)
        reply = self.press(question, "Add to my list")
        self.assertIn("out of stock", reply.text)
        self.assertIn("1 x Wiper blade", reply.text)
        self.assertIn("left those out", reply.text)
        self.assertNotIn("Toyota Axio headlamp, 2012 to 2018: KES", reply.text)

    # -- the message always keeps every amount, the total and the closing sentence -------------
    def long_list(self, count=20):
        """``count`` orderable parts with very long names, differing only at the very end."""
        template = copy.deepcopy(self.world.products[3])
        items, products = [], []
        for k in range(count):
            product = copy.deepcopy(template)
            name = f"Toyota Land Cruiser Prado front suspension upper control arm {'x' * 90} no {k:02d}"
            product.update(id=f"00000000-0000-4000-8000-{k:012d}", name=name)
            product["variants"] = [{**product["variants"][0], "price": f"{1000 + k}.00",
                                    "id": f"00000000-0000-4000-9000-{k:012d}", "sku": f"LONG-{k}",
                                    "code": f"LONG-{k}", "availability": "IN_STOCK",
                                    "stock_quantity": 50}]
            products.append(product)
            items.append({"product_name": name, "variant": product["variants"][0]["name"],
                          "quantity": 2})
        self.world.products.extend(products)
        return products, items

    def test_a_long_list_shows_every_line_total_the_total_and_the_closing_sentence(self):
        _products, items = self.long_list(19)
        self.old_list(items)
        reply = self.press(self.find(), "Add to my list")
        self.assertEqual(titles(reply), ["Place order", "Talk to staff", "Main menu"])
        self.assertLessEqual(len(reply.body), 1024)
        self.assertLessEqual(len(reply.text), 4096)
        total = sum(2 * (1000 + k) for k in range(19)) + 300
        for text in (reply.body, reply.text):
            for k in range(19):
                self.assertIn(f"no {k:02d}: KES {2 * (1000 + k):,}.00", text)
            self.assertIn("Wiper blade: KES 300.00", text)
            self.assertIn(f"Total: KES {total:,}.00", text)
            self.assertTrue(text.endswith(single_order.READY_LINE))

    def test_a_long_list_with_unusable_parts_still_shows_the_total(self):
        products, items = self.long_list(19)
        for product in products[:5]:
            product["variants"][0]["availability"] = "OUT_OF_STOCK"
        self.old_list(items)
        reply = self.press(self.find(), "Add to my list")
        total = sum(2 * (1000 + k) for k in range(5, 19)) + 300
        self.assertLessEqual(len(reply.body), 1024)
        self.assertIn(f"Total: KES {total:,}.00", reply.body)
        self.assertIn("5 parts on your list can't be ordered right now", reply.body)
        self.assertIn("2 more on your list can't be ordered", reply.text)
        self.assertTrue(reply.body.endswith(single_order.READY_LINE))

    def test_long_names_never_cut_the_question_or_the_change_notice(self):
        products, items = self.long_list(19)
        self.old_list(items)
        question = self.find()
        self.assertLessEqual(len(question.body), 1024)
        self.assertTrue(question.body.endswith("or add it to that list?"))
        self.assertIn("and 16 more", question.body)
        offer = self.press(question, "Add to my list")
        for product in products:
            product["variants"][0]["price"] = "9999.00"
        changed = self.press(offer, "Place order")
        self.assertLessEqual(len(changed.body), 1024)
        self.assertIn("I haven't placed an order.", changed.body)
        self.assertIn("to KES 9,999.00", changed.body)
        self.assertIn("and 14 more changes", changed.body)
        self.assertEqual(self.orders.created, 0)

    def test_the_total_includes_the_tax_a_quotation_would_add(self):
        configuration = {**self.ctx.document["configuration"], "tax_rate": "16"}
        ctx = dataclasses.replace(
            self.ctx, document={**self.ctx.document, "configuration": configuration})
        reply = self.find(quantity="2", ctx=ctx)
        self.assertIn("Tax: KES 96.00", reply.body)
        self.assertIn("Total: KES 696.00", reply.body)
        ask = self.press(reply, "Place order", ctx=ctx)
        self.assertIn("Total KES 696.00", ask.text)
        done = menu.handle_action(ctx, self.button(ask, "Pick up"))
        self.assertIn("total KES 696.00", done.text)
        self.assertEqual(self.orders.created, 1)
        self.assert_no_quotation()

    def test_the_question_needs_the_setting(self):
        self.old_list()
        reply = self.find(ctx=flow_ctx(self.order_ctx(), "quotation"))
        self.assertNotIn("Only this part", titles(reply))


if __name__ == "__main__":
    unittest.main()
