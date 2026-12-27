"""T1097: several parts in one WhatsApp Flow form -> one list -> one PDF quotation.

Database-free (the in-memory World of the T1094 tests). Nothing is sent; data is fake.
"""

from __future__ import annotations

import json
import unittest
from decimal import Decimal
from unittest import mock

try:
    from .test_menu_quote_t1094 import (
        Base, HEADLAMP, BULB_SINGLE, OIL_FILTER, TENANT, CONVERSATION, NOW, World, _ctx, _variant,
    )
except ImportError:  # discovery inside the tests directory
    from test_menu_quote_t1094 import (  # type: ignore[no-redef]
        Base, HEADLAMP, BULB_SINGLE, OIL_FILTER, TENANT, CONVERSATION, NOW, World, _ctx, _variant,
    )

from platform_admin.services import menu, menu_quote
from platform_admin.services import bot_config

LEFT = "c-001"      # headlamp left (8,000 in these tests)
BULB = "c-002"
FILTER = "c-004"
RIGHT_ID = "30000000-0000-4000-8000-000000000009"
FLOW = {"enabled": True, "flow_id": "1234567890"}


def form(parts, **fields) -> str:
    return json.dumps({"choice": "quote_list", "parts": parts, **fields})


def pairs(*items):
    out = {}
    for n, (code, qty) in enumerate(items, start=1):
        out[f"s{n}"] = code
        out[f"q{n}"] = qty
    return out


def document(quote_screen=None, flow=True, quotations=True, **menu_extra):
    flow_cfg = dict(FLOW, **({"quote_screen": quote_screen} if quote_screen is not None else {}))
    return {"currency": "KES", "configuration": {
        "quotations": {"enabled": quotations},
        "menu": {"enabled": True, **({"flow": flow_cfg} if flow else {}), **menu_extra}}}


class QuoteListBase(Base):
    def setUp(self):
        super().setUp()
        self.world.products[0]["variants"][0]["price"] = "8000.00"
        self.world.products[0]["variants"].append(
            _variant(RIGHT_ID, "Right", "8200.00", code="c-009", sku="s-009"))
        self.world.products[1]["variants"][0]["price"] = "650.00"  # "Single" bulb
        self.world.products[1]["variants"][0]["stock_quantity"] = 5
        self.world.products[1]["variants"][0]["availability"] = "IN_STOCK"

    def complete(self, raw, ctx=None):
        return menu.handle_flow_reply(ctx or self.ctx, menu.parse_flow_response(raw), now=NOW)

    def lines(self):
        return [(i["variant_id"], i.get("quantity")) for i in self.items()]


class ParseTests(unittest.TestCase):
    def parts(self, raw):
        return menu.parse_flow_response(raw).parts

    def test_codes_and_quantities_pair_up(self):
        self.assertEqual(self.parts(form(["A1", "B2"], **pairs(("A1", "2"), ("B2", 3)))),
                         (("A1", "2"), ("B2", "3")))

    def test_a_single_string_is_a_list_of_one(self):
        self.assertEqual(self.parts(form("A1", s1="a1", q1="4")), (("A1", "4"),))

    def test_bad_parts_are_empty(self):
        for bad in ([], [f"c{n}" for n in range(21)], {"a": 1}, 5, None, True, ""):
            self.assertEqual(self.parts(form(bad)), (), bad)

    def test_nested_objects_and_non_strings_are_dropped(self):
        self.assertEqual(self.parts(form([{"code": "A1"}, ["B2"], 7, "C3"])), (("C3", ""),))

    def test_pairs_for_unticked_codes_are_ignored(self):
        self.assertEqual(self.parts(form(["A1"], **pairs(("ZZ", "9"), ("A1", "1")))),
                         (("A1", "1"),))

    def test_twenty_codes_are_accepted_and_only_the_known_keys_read(self):
        codes = [f"c{n}" for n in range(20)]
        parsed = menu.parse_flow_response(form(codes, name="Mallory", price="1", total="1",
                                               details="chassis 123"))
        self.assertEqual(len(parsed.parts), 20)
        self.assertEqual(parsed.fields, {"details": "chassis 123"})

    def test_the_4000_character_limit_stays(self):
        self.assertIsNone(menu.parse_flow_response(form(["A"], details="x" * 4000)))

    def test_other_choices_carry_no_parts(self):
        parsed = menu.parse_flow_response(json.dumps({"choice": "quote_request",
                                                      "parts": ["A"], "item": "x"}))
        self.assertEqual(parsed.parts, ())


class ListTests(QuoteListBase):
    def test_two_parts_make_one_list_with_the_total_and_no_pdf(self):
        reply = self.complete(form([LEFT, BULB], **pairs((LEFT, "1"), (BULB, "2"))))
        self.assertIn("Total: KES 9,300.00", reply.text)
        self.assertEqual(self.button_titles(reply),
                         ["Add another item", "Get quotation", "Change list"])
        self.assert_limits(reply)
        self.assertEqual(self.world.quotations, [])
        self.assertEqual(self.lines(), [(HEADLAMP, 1), (BULB_SINGLE, 2)])
        self.assertTrue(all(i["menu"] for i in self.items()))

    def test_get_quotation_gives_one_pdf_for_the_list(self):
        self.complete(form([LEFT, BULB], **pairs((LEFT, "1"), (BULB, "2"))))
        step = self.issue()
        self.assertEqual(len(self.world.quotations), 1)
        self.assertEqual(Decimal(self.world.quotations[0]["total"]), Decimal("9300.00"))
        self.assertEqual(step.pdf, b"%PDF-fake")

    def test_the_whole_form_is_one_write(self):
        with mock.patch.object(menu_quote.saas_quotations, "save_brief",
                               wraps=self.world.save_brief) as save:
            self.complete(form([LEFT, BULB], **pairs((LEFT, "1"), (BULB, "2"))))
        self.assertEqual(save.call_count, 1)

    def test_left_and_right_are_two_lines(self):
        self.complete(form([LEFT, "c-009"], **pairs((LEFT, "1"), ("c-009", "1"))))
        self.assertEqual(self.lines(), [(HEADLAMP, 1), (RIGHT_ID, 1)])

    def test_a_second_form_adds_to_the_same_list_and_a_repeated_code_replaces_the_quantity(self):
        self.complete(form([LEFT], **pairs((LEFT, "1"))))
        reply = self.complete(form([BULB, LEFT], **pairs((BULB, "2"), (LEFT, "3"))))
        self.assertEqual(self.lines(), [(HEADLAMP, 3), (BULB_SINGLE, 2)])
        self.assertIn("Total: KES 25,300.00", reply.text)

    def test_codes_match_case_insensitively_and_by_sku(self):
        self.complete(form(["C-001", "S-002"], **pairs(("C-001", "1"), ("S-002", "1"))))
        self.assertEqual(len(self.items()), 2)

    def test_the_note_is_kept_and_never_a_line(self):
        self.complete(form([LEFT], details="Chassis NZE144-0000", **pairs((LEFT, "1"))))
        self.assertEqual(self.world.briefs[(TENANT, CONVERSATION)]["brief"]["notes"],
                         "Chassis NZE144-0000")
        self.assertEqual(len(self.items()), 1)

    def test_a_price_or_name_in_the_form_is_ignored(self):
        reply = self.complete(form([LEFT], price="1", unit_price="1", name="Mallory",
                                   **pairs((LEFT, "1"))))
        self.assertIn("Total: KES 8,000.00", reply.text)
        self.assertNotIn("customer_name", self.world.briefs[(TENANT, CONVERSATION)]["brief"])

    def test_items_already_on_the_list_stay(self):
        self.option(OIL_FILTER)
        self.qty(OIL_FILTER, 2)
        self.complete(form([LEFT], **pairs((LEFT, "1"))))
        self.assertEqual(self.lines(), [(OIL_FILTER, 2), (HEADLAMP, 1)])


class UnusableLineTests(QuoteListBase):
    def test_an_out_of_stock_line_is_named_and_the_others_stay(self):
        self.world.products[1]["variants"][0]["availability"] = "OUT_OF_STOCK"
        reply = self.complete(form([LEFT, BULB], **pairs((LEFT, "1"), (BULB, "2"))))
        # T1099: the unavailable part is named (and reported to the team: see test_part_alert_t1099)
        self.assertIn("H4 headlamp bulb – Single is out of stock right now.", reply.text)
        self.assertEqual(self.lines(), [(HEADLAMP, 1)])
        self.assertTrue(reply.text.index("out of stock") < reply.text.index("Your quotation"))

    def test_more_than_the_stock_is_named_and_not_added(self):
        reply = self.complete(form([LEFT, BULB], **pairs((LEFT, "1"), (BULB, "6"))))
        self.assertIn("only 5 of H4 headlamp bulb – Single in stock", reply.text)  # T1099 wording; the team is told
        self.assertEqual(self.lines(), [(HEADLAMP, 1)])

    def test_all_out_of_stock_changes_nothing_and_offers_the_three_buttons(self):
        for p in self.world.products:
            for v in p["variants"]:
                v["availability"] = "OUT_OF_STOCK"
        reply = self.complete(form([LEFT, BULB], **pairs((LEFT, "1"), (BULB, "2"))))
        self.assertEqual(self.button_titles(reply),
                         ["Browse products", "Talk to staff", "Main menu"])
        self.assertEqual(self.items(), [])

    def test_unknown_code_and_a_code_of_another_tenant(self):
        reply = self.complete(form(["nope", LEFT], **pairs(("nope", "1"), (LEFT, "1"))))
        self.assertIn("couldn't find nope in our list", reply.text)  # T1099: reported to the team
        self.assertEqual(self.lines(), [(HEADLAMP, 1)])
        # the catalogue read is tenant scoped: another tenant's code is simply not in it
        self.world.products[2]["variants"][0]["code"] = "other-tenant-only"
        other_ctx_world = World()
        with mock.patch.object(menu, "_catalogue", side_effect=lambda ctx: [
                p for p in other_ctx_world.active() if p["id"] != self.world.products[2]["id"]]):
            reply = self.complete(form(["other-tenant-only"], **pairs(("other-tenant-only", "1"))))
        self.assertEqual(self.button_titles(reply),
                         ["Browse products", "Talk to staff", "Main menu"])

    def test_an_ambiguous_code_is_never_guessed(self):
        self.world.products[2]["variants"][0]["code"] = LEFT
        reply = self.complete(form([LEFT], **pairs((LEFT, "1"))))
        self.assertIn("no longer listed", reply.text)
        self.assertEqual(self.items(), [])

    def test_a_bad_quantity_keeps_the_line_and_asks_with_the_quantity_list(self):
        for bad in ("", "0", "-1", "1.5", "two", "99999999999"):
            self.world.briefs.clear()
            reply = self.complete(form([LEFT, BULB], **pairs((LEFT, bad), (BULB, "2"))))
            self.assertEqual(self.lines(), [(HEADLAMP, None), (BULB_SINGLE, 2)], bad)
            self.assertEqual(reply.kind, "list", bad)
            self.assertIn("How many", reply.text)
            self.assertTrue([i for i in self.items() if i.get("asked")][0]["variant_id"]
                            == HEADLAMP)
            self.assertEqual(self.world.quotations, [])

    def test_a_missing_quantity_keeps_the_old_quantity(self):
        self.complete(form([LEFT], **pairs((LEFT, "4"))))
        self.complete(form([LEFT]))
        self.assertEqual(self.lines(), [(HEADLAMP, 4)])

    def test_the_twenty_item_limit_holds(self):
        self.world.briefs[(TENANT, CONVERSATION)] = {"status": "collecting", "missing_fields": [],
            "brief": {"items": [{"product_name": f"Old {n}", "variant": "x", "quantity": 1,
                                 "variant_id": f"old-{n}", "menu": True} for n in range(20)]}}
        reply = self.complete(form([LEFT], **pairs((LEFT, "1"))))
        self.assertIn("the list is full", reply.text)
        self.assertEqual(len(self.items()), 20)

    # ---- T1100: a full list ------------------------------------------------------------
    def fill(self, n):
        self.world.briefs[(TENANT, CONVERSATION)] = {"status": "collecting", "missing_fields": [],
            "brief": {"items": [{"product_name": f"Old {k}", "variant": "x", "quantity": 1,
                                 "variant_id": f"old-{k}", "menu": True} for k in range(n)]}}

    FALLBACK = ["Browse products", "Talk to staff", "Main menu"]

    def test_t1100_full_list_and_one_new_part_saves_nothing_and_offers_the_fallback(self):
        self.fill(20)
        with mock.patch.object(menu_quote.saas_quotations, "save_brief",
                               wraps=self.world.save_brief) as save:
            reply = self.complete(form([LEFT], **pairs((LEFT, "1"))))
        self.assertEqual(save.call_count, 0)
        self.assertEqual(len(self.items()), 20)
        self.assertEqual([i["variant_id"] for i in self.items()], [f"old-{k}" for k in range(20)])
        self.assertEqual(self.button_titles(reply), self.FALLBACK)
        self.assertIn("list is full", reply.text)
        self.assertIn("Toyota Axio headlamp, 2012 to 2018 – Left", reply.text)
        self.assertIn("haven't changed your list", reply.text)
        self.assert_limits(reply)

    def test_t1100_full_list_and_a_part_already_on_it_updates_the_quantity(self):
        self.fill(19)
        self.world.briefs[(TENANT, CONVERSATION)]["brief"]["items"].append(
            {"product_name": "Toyota Axio headlamp, 2012 to 2018", "variant": "Left",
             "quantity": 1, "variant_id": HEADLAMP, "menu": True})
        reply = self.complete(form([LEFT], **pairs((LEFT, "3"))))
        self.assertEqual(len(self.items()), 20)
        self.assertEqual(self.items()[-1]["quantity"], 3)
        self.assertEqual(self.button_titles(reply),
                         ["Add another item", "Get quotation", "Change list"])

    def test_t1100_nineteen_items_and_two_new_parts_adds_one_and_names_the_other(self):
        self.fill(19)
        reply = self.complete(form([LEFT, BULB], **pairs((LEFT, "1"), (BULB, "2"))))
        self.assertEqual(len(self.items()), 20)
        self.assertEqual(self.items()[-1]["variant_id"], HEADLAMP)
        self.assertIn("H4 headlamp bulb – Single (the list is full)", reply.text)
        self.assertEqual(self.button_titles(reply),
                         ["Add another item", "Get quotation", "Change list"])

    # ---- T1100: the note of a list form ------------------------------------------------
    def note_of(self, length, choice_fields=None):
        self.complete(form([LEFT], details="n" * length, **pairs((LEFT, "1"))))
        return self.world.briefs[(TENANT, CONVERSATION)]["brief"]["notes"]

    def test_t1100_note_lengths_on_quote_list(self):
        for length, kept, cut in ((500, 500, False), (501, 501, False), (1000, 1000, False),
                                  (1001, 1000, True)):
            with self.subTest(length=length):
                self.world.briefs.clear()
                parsed = menu.parse_flow_response(form([LEFT], details="n" * length))
                self.assertEqual(len(parsed.fields["details"]), kept)
                self.assertEqual(parsed.note_cut, cut)
                self.world.briefs.clear()
                reply = menu.handle_flow_reply(self.ctx, parsed, now=NOW)
                self.assertEqual(len(self.world.briefs[(TENANT, CONVERSATION)]["brief"]["notes"]),
                                 kept)
                self.assertEqual("note was shortened" in reply.text, cut)

    def test_t1100_one_constant_and_other_choices_keep_500(self):
        self.assertEqual(menu.FLOW_LIST_NOTE_LIMIT, 1000)
        for choice in ("quote_request", "part_request", "talk_to_team"):
            parsed = menu.parse_flow_response(
                json.dumps({"choice": choice, "details": "n" * 900}))
            self.assertEqual(len(parsed.fields["details"]), 500, choice)
            self.assertFalse(parsed.note_cut)


class GateTests(QuoteListBase):
    def test_quotations_off_goes_to_the_team(self):
        ctx = _ctx(self.world, document=document(quotations=False))
        with mock.patch.object(menu, "_staff", return_value="staff") as staff:
            result = self.complete(form([LEFT], details="note"), ctx)
        self.assertEqual(result, "staff")
        self.assertEqual(staff.call_args.kwargs["requested_product"],
                         "Quotation request (from the Flow)")
        self.assertEqual(self.items(), [])

    def test_sending_off_changes_nothing(self):
        ctx = _ctx(self.world)
        ctx.settings.whatsapp_send_enabled = False
        self.complete(form([LEFT], **pairs((LEFT, "1"))), ctx)
        self.assertEqual(self.items(), [])

    def test_the_same_form_twice_leaves_the_list_unchanged(self):
        raw = form([LEFT, BULB], **pairs((LEFT, "1"), (BULB, "2")))
        self.complete(raw)
        before = self.lines()
        self.complete(raw)
        self.assertEqual(self.lines(), before)

    def test_every_catalogue_read_is_for_this_tenant(self):
        self.complete(form([LEFT], **pairs((LEFT, "1"))))
        self.assertEqual(set(self.world.tenant_calls), {TENANT})


class PartRequestTests(QuoteListBase):
    def test_part_request_is_reported_as_a_missing_part_and_does_not_pause_samma(self):
        # T1099: no longer the "Talk to staff" path (which pauses the chat); see test_part_alert_t1099
        raw = json.dumps({"choice": "part_request", "item": "Axio fog lamp", "details": "2014",
                          "name": "Mallory", "price": "1"})
        with mock.patch.object(menu, "_staff") as staff:
            reply = self.complete(raw)
        staff.assert_not_called()
        self.assertIn("Axio fog lamp", reply.text)
        self.assertEqual(self.button_titles(reply),
                         ["Browse products", "Talk to staff", "Main menu"])


class MenuRowTests(QuoteListBase):
    def rows(self, doc):
        reply = menu.main_menu(doc, now=NOW, quotations_enabled=True)
        return [r["title"] for r in self.rows_of(reply)]

    def rows_of(self, reply):
        return [r for s in reply.sections for r in s["rows"]]

    def test_unset_keeps_today_s_menu_and_replies(self):
        plain = document()
        unset_rows = self.rows(plain)
        self.assertEqual(unset_rows.index("Request a Quotation"),
                         unset_rows.index("My Order") + 1 if "My Order" in unset_rows
                         else len(unset_rows) - 1)
        ctx = _ctx(self.world, document=plain)
        self.assertEqual(menu.handle_action(ctx, menu.make_action("quote", None, now=NOW),
                                            now=NOW).kind, "buttons")
        self.option(HEADLAMP)
        self.qty(HEADLAMP, 1)
        self.assertEqual(self.step("qadd").kind, "list")  # the category, as today

    def test_set_places_the_row_before_talk_to_staff(self):
        rows = self.rows(document("QUOTE"))
        self.assertEqual(rows.index("Request a Quotation") + 1, rows.index("Talk to Staff"))
        self.assertLessEqual(len(rows), 10)

    def test_set_without_a_handover_option_keeps_the_old_place(self):
        doc = document("QUOTE")
        doc["configuration"]["menu"]["options"] = [
            {"id": "browse", "label": "Browse", "action": "browse_products", "enabled": True,
             "position": 1},
            {"id": "my_order", "label": "My Order", "action": "my_order", "enabled": True,
             "position": 2},
            {"id": "faqs", "label": "FAQs", "action": "faqs", "enabled": True, "position": 3},
        ]
        rows = self.rows(doc)
        self.assertEqual(rows.index("Request a Quotation"), rows.index("My Order") + 1)

    def test_the_row_opens_the_flow_with_today_s_reply_as_fallback(self):
        ctx = _ctx(self.world, document=document("QUOTE"))
        reply = menu.handle_action(ctx, menu.make_action("quote", None, now=NOW), now=NOW)
        self.assertEqual(reply.kind, "flow")
        self.assertEqual(reply.flow, {"flow_id": "1234567890", "screen": "QUOTE"})
        self.assertEqual(reply.fallback.kind, "buttons")
        self.assertIn("Request a Quotation", reply.fallback.header)

    def test_add_another_item_opens_the_flow_with_the_category_as_fallback(self):
        ctx = _ctx(self.world, document=document("QUOTE"))
        self.ctx = ctx
        self.option(HEADLAMP)
        self.qty(HEADLAMP, 1)
        reply = self.step("qadd")
        self.assertEqual(reply.kind, "flow")
        self.assertEqual(reply.flow["screen"], "QUOTE")
        self.assertEqual(reply.fallback.kind, "list")

    def test_a_full_list_does_not_open_the_flow(self):
        self.ctx = _ctx(self.world, document=document("QUOTE"))
        self.world.briefs[(TENANT, CONVERSATION)] = {"status": "collecting", "missing_fields": [],
            "brief": {"items": [{"product_name": f"Old {n}", "quantity": 1} for n in range(20)]}}
        self.assertEqual(self.step("qadd").kind, "buttons")

    def test_flow_off_or_quotations_off_means_no_flow_row(self):
        for doc in (document("QUOTE", flow=False), document("QUOTE", quotations=False)):
            ctx = _ctx(self.world, document=doc)
            reply = menu.handle_action(ctx, menu.make_action("quote", None, now=NOW), now=NOW)
            self.assertNotEqual(reply.kind, "flow")

    def test_the_ten_row_limit_still_holds(self):
        rows = self.rows(document("QUOTE"))
        self.assertLessEqual(len(rows), 10)


class SettingsTests(unittest.TestCase):
    def test_flow_config_validates_quote_screen_like_faq_screen(self):
        self.assertIsNone(menu.flow_config(document()).quote_screen)
        self.assertEqual(menu.flow_config(document("QUOTE")).quote_screen, "QUOTE")
        self.assertIsNone(menu.flow_config(document("bad screen")).quote_screen)
        self.assertIsNone(menu.flow_config(document("")).quote_screen)

    def test_bot_studio_form_field_is_validated_and_shown(self):
        self.assertTrue(hasattr(bot_config, "_flow_screen"))
        self.assertEqual(bot_config._flow_screen("QUOTE", "Quotation screen", allow_none=True),
                         "QUOTE")
        with self.assertRaises(Exception):
            bot_config._flow_screen("QUOTE/1", "Quotation screen", allow_none=True)


if __name__ == "__main__":
    unittest.main()
