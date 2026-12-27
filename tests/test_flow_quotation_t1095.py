"""T1095: a complete WhatsApp Flow quotation request goes straight to the PDF quotation.

Database-backed (skipped without the test database, like the other quotation suites). The
catalogue is real (test products inserted for the seeded tenants and removed again); every
outbound WhatsApp call is mocked, and phone numbers and names are fake placeholders.
"""

from __future__ import annotations

import json
import unittest
from decimal import Decimal
from unittest.mock import patch

from flask import Flask

from platform_admin import routes
from platform_admin.services import menu, menu_quote
from saas import quotations as service
from saas.catalogue import CatalogueService
from saas_test_support import TENANT_ONE_ID, TENANT_TWO_ID

try:
    from .test_whatsapp_quotations import (
        CHANNEL_ONE, WA_ONE, WA_TWO, WhatsAppQuotationTestCase,
    )
except ImportError:  # discovery inside the tests directory
    from test_whatsapp_quotations import (  # type: ignore[no-redef]
        CHANNEL_ONE, WA_ONE, WA_TWO, WhatsAppQuotationTestCase,
    )

AXIO = "Toyota Axio headlamp"
AXIO_LEFT = "2012 to 2018, Left"
AXIO_RIGHT = "2012 to 2018, Right"
BUMPER = "Toyota Axio bumper"
MIRROR = "Toyota Axio mirror"
SUNROOF = "Toyota Axio sunroof"
TEST_PRODUCTS = (AXIO, BUMPER, MIRROR, SUNROOF)

DOCUMENT = {"configuration": {
    "menu": {"enabled": True, "flow": {"enabled": True, "flow_id": "1234567890"}},
    "quotations": {"enabled": True},
}}


def _flow_json(**fields) -> str:
    return json.dumps({"choice": "quote_request", **fields})


class FlowQuotationTestCase(WhatsAppQuotationTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._drop_products()
        self.addCleanup(self._drop_products)
        self._product(AXIO, [(AXIO_LEFT, "8500.00", "IN_STOCK", None),
                             (AXIO_RIGHT, "9100.00", "IN_STOCK", None)])
        self._product(BUMPER, [("Standard", "20000.00", "IN_STOCK", 3)])
        self._product(MIRROR, [("Left", "4000.00", "OUT_OF_STOCK", None),
                               ("Right", "4100.00", "IN_STOCK", None)])
        self.app = Flask(__name__)

    def _drop_products(self) -> None:
        self._execute("delete from public.products where name = any(%s) and tenant_id in "
                      "(%s, %s)", (list(TEST_PRODUCTS), TENANT_ONE_ID, TENANT_TWO_ID))

    def _product(self, name, variants, tenant_id=TENANT_ONE_ID) -> None:
        product_id = self._execute(
            "insert into public.products (tenant_id, name) values (%s, %s) returning id::text",
            (tenant_id, name))[0][0]
        for index, (variant, price, availability, stock) in enumerate(variants):
            code = f"t1095-{product_id[:8]}-{index}"
            self._execute(
                "insert into public.product_variants (tenant_id, product_id, code, name, "
                "price, sku, availability, stock_quantity, sort_order) "
                "values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (tenant_id, product_id, code, variant, price, code.upper(), availability,
                 stock, index))

    # -- driving one Flow completion the way the webhook does ---------------------------
    def _ctx(self, document=None, settings=None):
        return menu.MenuContext(
            settings=settings or self.settings, tenant_id=TENANT_ONE_ID, wa_id=WA_ONE,
            document=DOCUMENT if document is None else document,
            channel={"tenant_id": TENANT_ONE_ID, "channel_id": CHANNEL_ONE,
                     "credentials_ref": "tenants/one/whatsapp"},
            phone_number_id="dev-phone-id-cindy-001",
            customer={"id": self.customer_one, "name": "Asha"},
            conversation={"id": self.conversation_one},
            message_id="wamid.flow-1")

    def _complete(self, raw: str, message_id="wamid.flow-1"):
        """Returns (menu_reply, texts the customer got, PDFs sent). Nothing is really sent."""
        parsed = menu.parse_flow_response(raw)
        ctx = self._ctx()
        sent: list[str] = []
        docs: list[bytes] = []

        def fake_text(settings, *, text, **kwargs):
            sent.append(text)
            return {"state": "sent", "wamid": "wamid.out"}

        def fake_upload(settings, **kwargs):
            docs.append(kwargs["content"])
            return "media-1"

        with patch("platform_admin.routes._send_platform_text", side_effect=fake_text), \
                patch("platform_admin.routes._record_platform_turn"), \
                patch("platform_admin.routes._schedule_followups"), \
                patch("platform_admin.routes._maybe_ask_consent"), \
                patch("platform_admin.routes.whatsapp_service.upload_media",
                      side_effect=fake_upload), \
                patch("platform_admin.routes.whatsapp_service.send_document",
                      return_value="wamid.doc"), \
                patch("platform_admin.routes._staff_handover", return_value=True), \
                self.app.app_context():
            reply = menu.handle_flow_reply(ctx, parsed, now=1000)
            if reply.issue_quotation:
                routes._flow_quotation_turn(
                    self.settings, reply, tenant_id=TENANT_ONE_ID, channel=ctx.channel,
                    channel_id=CHANNEL_ONE, phone_number_id=ctx.phone_number_id,
                    conversation=ctx.conversation, customer=ctx.customer,
                    customer_key=ctx.wa_id, message_id=message_id, document=ctx.document)
        return reply, sent, docs

    def _quotations(self, wa_id=WA_ONE):
        return self._execute(
            "select id::text, total from public.quotations where tenant_id = %s "
            "and customer_wa_id = %s order by created_at", (TENANT_ONE_ID, wa_id))

    def _brief(self):
        return service.load_brief(self.settings, TENANT_ONE_ID, self.conversation_one)

    def _lines(self, quotation_id):
        return self._execute(
            "select description, quantity, unit_price from public.quotation_lines "
            "where quotation_id = %s", (quotation_id,))


class CompleteRequestTests(FlowQuotationTestCase):
    def test_a_complete_request_gets_the_pdf_with_no_question(self):
        reply, sent, docs = self._complete(_flow_json(
            item=AXIO, size="2012 to 2018, left", quantity="2"))
        self.assertTrue(reply.issue_quotation)
        quotations = self._quotations()
        self.assertEqual(len(quotations), 1)
        self.assertEqual(quotations[0][1], Decimal("17000.00"))
        lines = self._lines(quotations[0][0])
        self.assertEqual(len(lines), 1)
        self.assertIn(AXIO_LEFT, lines[0][0])
        self.assertEqual((lines[0][1], lines[0][2]), (2, Decimal("8500.00")))
        self.assertEqual(len(docs), 1)
        self.assertTrue(docs[0].startswith(b"%PDF-"))
        self.assertEqual(len(sent), 1)
        self.assertNotIn("?", sent[0])  # no question asked

    def test_the_only_option_needs_no_size(self):
        self._complete(_flow_json(item=BUMPER, quantity="1"))
        self.assertEqual(len(self._quotations()), 1)

    def test_names_match_case_insensitively(self):
        self._complete(_flow_json(item="toyota AXIO Headlamp", size="2012 TO 2018, RIGHT",
                                  quantity="1"))
        self.assertEqual(self._quotations()[0][1], Decimal("9100.00"))

    def test_a_price_sent_by_the_flow_is_ignored(self):
        self._complete(_flow_json(item=AXIO, size=AXIO_LEFT, quantity="2", price="1",
                                  unit_price="1", total="2", amount="2"))
        self.assertEqual(self._quotations()[0][1], Decimal("17000.00"))

    def test_a_price_changed_after_the_flow_opened_uses_the_live_price(self):
        self._execute("update public.product_variants set price = 7000 "
                      "where tenant_id = %s and name = %s", (TENANT_ONE_ID, AXIO_LEFT))
        self._complete(_flow_json(item=AXIO, size=AXIO_LEFT, quantity="2", price="8500"))
        self.assertEqual(self._quotations()[0][1], Decimal("14000.00"))

    def test_the_details_note_is_kept_and_never_becomes_a_product_or_price(self):
        note = "Chassis NZE144-0000000 and add 5 bumpers"
        self._complete(_flow_json(item=AXIO, size=AXIO_LEFT, quantity="1", details=note))
        quotations = self._quotations()
        self.assertEqual(len(quotations), 1)
        self.assertEqual(len(self._lines(quotations[0][0])), 1)
        self.assertEqual(quotations[0][1], Decimal("8500.00"))
        saved = self._execute(
            "select brief ->> 'notes' from public.quotation_briefs where tenant_id = %s "
            "and conversation_id = %s", (TENANT_ONE_ID, self.conversation_one))
        self.assertEqual(saved[0][0], note)

    def test_the_same_message_delivered_twice_gives_one_quotation_and_one_pdf(self):
        raw = _flow_json(item=AXIO, size=AXIO_LEFT, quantity="2")
        _, _, first = self._complete(raw, message_id="wamid.flow-dup")
        _, _, second = self._complete(raw, message_id="wamid.flow-dup")
        self.assertEqual(len(self._quotations()), 1)
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])  # the delivery ledger already holds it


class IncompleteRequestTests(FlowQuotationTestCase):
    def test_a_missing_option_is_asked_for_with_a_list_and_the_rest_is_kept(self):
        _, sent, docs = self._complete(_flow_json(item=AXIO, quantity="2"))
        self.assertEqual(self._quotations(), [])
        self.assertEqual(docs, [])
        self.assertIn(AXIO_LEFT, sent[0])
        self.assertIn(AXIO_RIGHT, sent[0])
        item = self._brief()["brief"]["items"][0]
        self.assertEqual((item["product_name"], item["quantity"]), (AXIO, 2))

    def test_an_unknown_option_is_not_guessed(self):
        reply, sent, docs = self._complete(_flow_json(
            item=AXIO, size="2019 to 2021, left", quantity="2"))
        self.assertFalse(reply.issue_quotation)
        self.assertEqual(self._quotations(), [])
        self.assertEqual(docs, [])
        self.assertIn("2019 to 2021, left", reply.text)
        self.assertIn(f"- {AXIO_RIGHT}", reply.text)
        item = self._brief()["brief"]["items"][0]
        self.assertFalse(item.get("variant"))
        self.assertEqual(item["quantity"], 2)

    def test_an_unknown_product_is_not_quoted_and_offers_help(self):
        reply, sent, docs = self._complete(_flow_json(item="Toyota Axio spoiler",
                                                      size="Left", quantity="1"))
        self.assertFalse(reply.issue_quotation)
        self.assertEqual(self._quotations(), [])
        self.assertIsNone(self._brief())
        self.assertEqual([b["title"] for b in reply.buttons],
                         ["Browse products", "Talk to staff", "Main menu"])

    def test_a_bad_quantity_is_asked_again_and_the_valid_part_is_kept(self):
        for number, quantity in enumerate(("0", "-1", "1.5", "two", "100001", "1e3")):
            with self.subTest(quantity=quantity):
                _, sent, docs = self._complete(
                    _flow_json(item=AXIO, size=AXIO_LEFT, quantity=quantity),
                    message_id=f"wamid.flow-q{number}")
                self.assertEqual(self._quotations(), [])
                self.assertEqual(docs, [])
                self.assertIn("whole number", sent[-1])
                self.assertIn("How many", sent[-1])
                item = self._brief()["brief"]["items"][0]
                self.assertEqual(item["variant"], AXIO_LEFT)

    def test_a_missing_quantity_is_asked_for(self):
        _, sent, _ = self._complete(_flow_json(item=AXIO, size=AXIO_LEFT))
        self.assertEqual(self._quotations(), [])
        self.assertIn("How many", sent[0])

    def test_quantity_up_to_the_stock_is_accepted(self):
        self._complete(_flow_json(item=BUMPER, quantity="3"))
        self.assertEqual(len(self._quotations()), 1)


class StockTests(FlowQuotationTestCase):
    def test_an_out_of_stock_option_is_refused_and_the_others_are_offered(self):
        reply, _, docs = self._complete(_flow_json(item=MIRROR, size="Left", quantity="1"))
        self.assertFalse(reply.issue_quotation)
        self.assertEqual(self._quotations(), [])
        self.assertEqual(docs, [])
        self.assertIn("out of stock", reply.text)
        self.assertIn("- Right", reply.text)
        self.assertNotIn("- Left", reply.text)
        self.assertEqual([b["title"] for b in reply.buttons], ["Talk to staff", "Main menu"])
        self.assertFalse(self._brief()["brief"]["items"][0].get("variant"))

    def test_more_than_the_stock_is_refused(self):
        reply, _, _ = self._complete(_flow_json(item=BUMPER, quantity="4"))
        self.assertEqual(self._quotations(), [])
        self.assertIn("have only 3 of", reply.text)  # T1099 wording (the team is also told)

    def test_a_disabled_option_is_not_quoted_and_the_live_ones_are_offered(self):
        self._execute("update public.product_variants set is_active = false "
                      "where tenant_id = %s and name = %s", (TENANT_ONE_ID, AXIO_LEFT))
        reply, _, docs = self._complete(_flow_json(item=AXIO, size=AXIO_LEFT, quantity="1"))
        # Only "Right" is left, but the customer chose "Left": nothing is quoted or guessed.
        self.assertFalse(reply.issue_quotation)
        self.assertEqual(self._quotations(), [])
        self.assertEqual(docs, [])
        self.assertIn(f"- {AXIO_RIGHT}", reply.text)
        # What is valid is kept (product, quantity), but the sole option is not chosen for them.
        item = self._brief()["brief"]["items"][0]
        self.assertEqual((item["product_name"], item["quantity"]), (AXIO, 1))
        self.assertFalse(item.get("variant"))

    def test_the_option_given_next_completes_the_kept_request(self):
        self._execute("update public.product_variants set is_active = false "
                      "where tenant_id = %s and name = %s", (TENANT_ONE_ID, AXIO_LEFT))
        self._complete(_flow_json(item=AXIO, size=AXIO_LEFT, quantity="2"))
        self.assertEqual(self._quotations(), [])
        # The customer picks the listed option: only the option is supplied, nothing retyped.
        _, sent, docs = self._complete(
            _flow_json(item=AXIO, size=AXIO_RIGHT, quantity="2"), message_id="wamid.flow-2")
        quotations = self._quotations()
        self.assertEqual(len(quotations), 1)
        self.assertEqual(len(docs), 1)
        lines = self._lines(quotations[0][0])
        self.assertEqual([int(l[1]) for l in lines], [2])


class OpenRequestTests(FlowQuotationTestCase):
    def _open_request(self, items):
        service.start_brief(self.settings, TENANT_ONE_ID, self.conversation_one, WA_ONE)
        service.update_brief(self.settings, TENANT_ONE_ID, self.conversation_one, WA_ONE,
                             {"items": items})

    def test_the_item_joins_an_open_request_and_one_quotation_has_every_line(self):
        self._open_request([{"product_name": BUMPER, "quantity": 1}])
        self._complete(_flow_json(item=AXIO, size=AXIO_LEFT, quantity="2"))
        quotations = self._quotations()
        self.assertEqual(len(quotations), 1)
        self.assertEqual(len(self._lines(quotations[0][0])), 2)
        self.assertEqual(quotations[0][1], Decimal("37000.00"))

    # -- together with a tapped list (T1094) -------------------------------------------
    def _tap(self, product_name, option_name, quantity=None):
        product = next(p for p in CatalogueService(
            TENANT_ONE_ID, self.settings.app_database_url).list_active_products()
            if p["name"] == product_name)
        variant = next(v for v in product["variants"] if v["name"] == option_name)
        ctx = self._ctx()
        self.assertIn(menu_quote.add_option(ctx, product, variant), ("added", "again"))
        if quantity:
            self.assertTrue(menu_quote.set_quantity(ctx, str(variant["id"]), quantity))

    def _quoted(self):
        quotations = self._quotations()
        self.assertEqual(len(quotations), 1)
        return quotations[0][1], sorted(
            (int(q), p) for _d, q, p in self._lines(quotations[0][0]))

    def test_another_option_of_a_tapped_product_is_added_and_never_replaces_it(self):
        self._tap(AXIO, AXIO_LEFT, 1)
        self._complete(_flow_json(item=AXIO, size=AXIO_RIGHT, quantity="2"))
        self.assertEqual(self._quoted(), (Decimal("26700.00"), [
            (1, Decimal("8500.00")), (2, Decimal("9100.00"))]))

    def test_the_same_option_as_a_tapped_line_updates_that_line_only(self):
        self._tap(AXIO, AXIO_LEFT, 1)
        self._tap(AXIO, AXIO_RIGHT, 1)
        self._complete(_flow_json(item=AXIO, size=AXIO_RIGHT, quantity="3"))
        self.assertEqual(self._quoted(), (Decimal("35800.00"), [
            (1, Decimal("8500.00")), (3, Decimal("9100.00"))]))

    def test_an_unknown_option_never_changes_a_tapped_line(self):
        self._tap(AXIO, AXIO_LEFT, 1)
        reply, _, docs = self._complete(_flow_json(item=AXIO, size="Centre", quantity="4"))
        self.assertFalse(reply.issue_quotation)
        self.assertEqual((self._quotations(), docs), ([], []))
        first = self._brief()["brief"]["items"][0]
        self.assertEqual((first["variant"], first["quantity"]), (AXIO_LEFT, 1))

    def test_a_tapped_item_without_a_quantity_is_asked_for_with_the_quantity_list(self):
        self._tap(BUMPER, "Standard")
        with patch("platform_admin.routes._quotation_menu_turn",
                   return_value="shown") as shown:
            _, sent, docs = self._complete(
                _flow_json(item=AXIO, size=AXIO_LEFT, quantity="2"))
        self.assertEqual((self._quotations(), sent, docs), ([], [], []))
        step = shown.call_args.kwargs["step"]
        self.assertEqual((step.kind, step.details["screen"]), ("menu", "qty"))
        screen = menu_quote.render_for_flow(self._ctx(), step.details)
        self.assertIn(BUMPER, screen.text)
        self.assertIn("How many would you like?", screen.text)

    def test_the_flow_note_survives_a_change_of_the_tapped_list(self):
        self._tap(BUMPER, "Standard")
        with patch("platform_admin.routes._quotation_menu_turn", return_value="shown"):
            self._complete(_flow_json(item=AXIO, size=AXIO_LEFT, quantity="2",
                                      details="Chassis NZE141"))
        self._tap(BUMPER, "Standard", 1)
        self.assertEqual(self._brief()["brief"]["notes"], "Chassis NZE141")

    def test_an_incomplete_other_item_is_asked_for_by_name_and_nothing_is_issued(self):
        self._open_request([{"product_name": MIRROR, "quantity": 1}])  # option missing
        _, sent, docs = self._complete(_flow_json(item=AXIO, size=AXIO_LEFT, quantity="2"))
        self.assertEqual(self._quotations(), [])
        self.assertEqual(docs, [])
        self.assertIn(MIRROR, sent[0])
        names = [i["product_name"] for i in self._brief()["brief"]["items"]]
        self.assertEqual(names, [MIRROR, AXIO])


class GatesTests(FlowQuotationTestCase):
    def test_quotations_off_hands_over_to_the_team_as_before(self):
        document = {"configuration": {**DOCUMENT["configuration"], "quotations": {}}}
        with patch("platform_admin.services.menu.handover_service.request_staff_assistance",
                   return_value=(True, "ok")) as staff, \
                patch("platform_admin.services.menu.conversation_control.request_human"):
            reply = menu.handle_flow_reply(
                self._ctx(document=document),
                menu.parse_flow_response(_flow_json(item=AXIO, size=AXIO_LEFT, quantity="1")),
                now=1000)
        staff.assert_called_once()
        self.assertFalse(reply.issue_quotation)
        self.assertEqual(self._quotations(), [])
        self.assertIsNone(self._brief())

    def test_sending_off_never_issues(self):
        settings = type(self.settings)(**{**self.settings.__dict__,
                                          "whatsapp_send_enabled": False})
        reply = menu.handle_flow_reply(
            self._ctx(settings=settings),
            menu.parse_flow_response(_flow_json(item=AXIO, size=AXIO_LEFT, quantity="1")),
            now=1000)
        self.assertFalse(reply.issue_quotation)
        self.assertIn("can't be issued", reply.text)
        self.assertEqual(self._quotations(), [])

    def test_choices_other_than_a_quote_never_issue(self):
        for choice in ("plan_growth", "unknown_choice", "talk_to_team", "demo_request",
                       "audit_request"):
            raw = json.dumps({"choice": choice, "item": AXIO, "size": AXIO_LEFT,
                              "quantity": "1", "consent": True})
            with patch("platform_admin.services.menu.handover_service."
                       "request_staff_assistance", return_value=(True, "ok")), \
                    patch("platform_admin.services.menu.conversation_control.request_human"):
                reply = menu.handle_flow_reply(
                    self._ctx(), menu.parse_flow_response(raw), now=1000)
            self.assertFalse(reply.issue_quotation, choice)
        self.assertEqual(self._quotations(), [])
        self.assertIsNone(self._brief())

    def test_another_tenants_product_is_never_matched(self):
        self._product(SUNROOF, [("Standard", "50000.00", "IN_STOCK", None)],
                      tenant_id=TENANT_TWO_ID)
        reply, _, _ = self._complete(_flow_json(item=SUNROOF, quantity="1"))
        self.assertFalse(reply.issue_quotation)
        self.assertEqual(self._quotations(), [])
        self.assertEqual(self._quotations(WA_TWO), [])


if __name__ == "__main__":
    unittest.main()
