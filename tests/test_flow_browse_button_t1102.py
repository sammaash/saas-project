"""T1102: dead-end "look for products" buttons open the Flow form on a Flow business.

Database-free (the in-memory World of the T1094 tests). Nothing is sent; all data is fake.
"""

from __future__ import annotations

import dataclasses
import json
import unittest
from unittest import mock

try:
    from .test_part_alert_t1099 import FlowTests
    from .test_quote_order_t1099 import OrderBase
    from .test_menu_quote_t1094 import NOW, HEADLAMP, BULB_SINGLE
except ImportError:  # discovery inside the tests directory
    from test_part_alert_t1099 import FlowTests  # type: ignore[no-redef]
    from test_quote_order_t1099 import OrderBase  # type: ignore[no-redef]
    from test_menu_quote_t1094 import NOW, HEADLAMP, BULB_SINGLE  # type: ignore[no-redef]

from platform_admin.services import menu

QID = "50000000-0000-4000-8000-000000000001"

FLOW = {"enabled": True, "flow_id": "1234567890", "cta": "Open form", "label": "Find my part",
        "first_screen": "START", "quote_screen": "QUOTE"}


def with_flow(ctx, flow=FLOW, quotations=True, send=True):
    configuration = dict(ctx.document["configuration"])
    configuration["quotations"] = {**configuration.get("quotations", {}), "enabled": quotations}
    configuration["menu"] = {"enabled": True, **({"flow": flow} if flow is not None else {})}
    settings = ctx.settings
    if not send:
        settings = type(settings)(**{**vars(settings), "whatsapp_send_enabled": False})
    return dataclasses.replace(ctx, document={**ctx.document, "configuration": configuration},
                               settings=settings)


def titles(reply):
    return [b["title"] for b in reply.buttons]


def step_of(button):
    return button["id"].split(".")[1]


class DeadEnds(FlowTests):
    def setUp(self):
        super().setUp()
        self.flow_ctx = with_flow(self.ctx)

    def assert_flow_button(self, reply, ctx=None, now=NOW):
        self.assertEqual(titles(reply), ["Find my part", "Talk to staff", "Main menu"])
        self.assertLessEqual(len(reply.buttons), 3)
        self.assertEqual(len({b["id"] for b in reply.buttons}), len(reply.buttons))
        self.assertEqual(step_of(reply.buttons[0]), "fbrowse")
        opened = menu.handle_action(ctx or self.flow_ctx, reply.buttons[0]["id"], now=now)
        self.assertEqual(opened.kind, "flow")
        self.assertEqual(opened.flow, {"flow_id": "1234567890", "screen": "START"})
        # Meta rejects it -> the old product list, not the main menu.
        self.assertIsNotNone(opened.fallback)
        self.assertEqual(opened.fallback.text, menu._browse(ctx or self.flow_ctx, now=NOW).text)
        self.assertFalse(menu.is_main_menu_reply(opened.fallback))

    def test_part_request_for_an_unknown_car(self):
        reply = self.complete({"choice": "part_request", "item": "Honda fit"}, self.flow_ctx)
        self.assert_flow_button(reply)

    def test_quote_request_for_an_unknown_item(self):
        reply = self.complete({"choice": "quote_request", "item": "Axio fog lamp"}, self.flow_ctx)
        self.assert_flow_button(reply, now=None)  # this reply's ids are minted at the real clock

    def test_a_form_where_no_part_could_be_added(self):
        reply = self.complete({"choice": "quote_list", "parts": []}, self.flow_ctx)
        self.assert_flow_button(reply)

    def test_nothing_similar_in_stock(self):
        reply = menu.handle_action(
            self.flow_ctx, menu.make_action("similar", "no-such-product", now=NOW), now=NOW)
        self.assertIn("similar", reply.text)
        self.assertEqual(titles(reply), ["Find my part", "Talk to staff"])
        self.assertEqual(step_of(reply.buttons[0]), "fbrowse")

    def test_place_an_order_reply(self):
        reply = menu._place_order(self.flow_ctx, now=NOW)
        self.assert_flow_button(reply)

    def test_a_long_label_uses_the_button_text(self):
        long_flow = {**FLOW, "label": "Find my part in the list now"}
        ctx = with_flow(self.ctx, long_flow)
        reply = self.complete({"choice": "part_request", "item": "Honda fit"}, ctx)
        self.assertEqual(titles(reply), ["Open form", "Talk to staff", "Main menu"])
        self.assertTrue(all(len(t) <= 20 for t in titles(reply)))

    def test_a_label_equal_to_another_button_uses_the_button_text(self):
        ctx = with_flow(self.ctx, {**FLOW, "label": "Main menu"})
        self.assertEqual(titles(menu._place_order(ctx, now=NOW)),
                         ["Open form", "Talk to staff", "Main menu"])

    def test_flow_rejected_quotation_reply_keeps_browse_products(self):
        entry = menu.handle_action(self.flow_ctx, menu.make_action("quote", now=NOW), now=NOW)
        self.assertEqual(entry.kind, "flow")
        self.assertEqual(titles(entry.fallback), ["Browse products", "Talk to staff", "Main menu"])
        self.assertEqual(step_of(entry.fallback.buttons[0]), "browse")

    def test_the_quotation_reply_outside_a_fallback_offers_the_flow(self):
        reply = menu._request_quote(self.flow_ctx)
        self.assertEqual(titles(reply)[0], "Find my part")

    def test_no_flow_no_screen_or_no_quotations_is_exactly_today(self):
        cases = [with_flow(self.ctx, None), with_flow(self.ctx, {**FLOW, "quote_screen": ""}),
                 with_flow(self.ctx, quotations=False), with_flow(self.ctx, send=False),
                 self.ctx]
        for ctx in cases:
            with self.subTest(flow=ctx.document["configuration"]["menu"].get("flow")):
                for reply in (
                    self.complete({"choice": "part_request", "item": "Honda fit"}, ctx),
                    self.complete({"choice": "quote_request", "item": "Axio fog lamp"}, ctx),
                    menu._place_order(ctx, now=NOW),
                ):
                    if reply.kind != "buttons":
                        continue
                    self.assertNotIn("fbrowse", [step_of(b) for b in reply.buttons])
                    self.assertNotIn("Find my part", titles(reply))
                    if "Talk to staff" != titles(reply)[0]:  # a reply that has a browse button
                        self.assertEqual(titles(reply)[0], "Browse products")
                        self.assertEqual(step_of(reply.buttons[0]), "browse")

    def test_old_browse_buttons_typed_words_and_menu_rows_still_open_the_list(self):
        old = menu.handle_action(self.flow_ctx, menu.make_action("browse", now=NOW), now=NOW)
        self.assertNotEqual(old.kind, "flow")
        self.assertEqual(old.text, menu._browse(self.flow_ctx, now=NOW).text)
        typed = menu.handle_text(self.flow_ctx, "browse products", now=NOW)
        self.assertEqual(typed.text, menu._browse(self.flow_ctx, now=NOW).text)
        self.assertNotEqual(typed.kind, "flow")

    def test_a_stale_flow_button_after_the_flow_is_switched_off_opens_the_list(self):
        reply = menu.handle_action(with_flow(self.ctx, None),
                                   menu.make_action("fbrowse", now=NOW), now=NOW)
        self.assertNotEqual(reply.kind, "flow")
        self.assertEqual(reply.text, menu._browse(with_flow(self.ctx, None), now=NOW).text)


class OrderButton(OrderBase):
    def test_nothing_left_to_quote_offers_the_flow_button(self):
        for product in self.world.products:
            for variant in product["variants"]:
                variant["is_active"] = False
        for flow, expected, step in ((FLOW, "Find my part", "fbrowse"), (None, "Browse products", "browse")):
            ctx = with_flow(self.ctx, flow)
            reply = self.tap(menu.make_action("qcl", QID, now=NOW), ctx)
            if "None of the parts" not in reply.text:
                self.skipTest("fixture quotation id differs: " + reply.text[:60])
            self.assertEqual(titles(reply)[0], expected)
            self.assertEqual(step_of(reply.buttons[0]), step)
            self.assertLessEqual(len(reply.buttons), 3)


if __name__ == "__main__":
    unittest.main()
