"""T1099 (A): a part that cannot be supplied reaches the team once, and the customer carries on.

Database-free (the in-memory World of the T1094 tests, plus a small in-memory handover store and a
fake staff alert sender). Nothing is sent; all data is fake.
"""

from __future__ import annotations

import datetime
import json
import unittest
from types import SimpleNamespace
from unittest import mock

try:
    from .test_menu_quote_t1094 import (
        Base, BULB_PAIR, BULB_SINGLE, HEADLAMP, OIL_FILTER, TENANT, CONVERSATION, NOW, _ctx,
        _variant,
    )
except ImportError:  # discovery inside the tests directory
    from test_menu_quote_t1094 import (  # type: ignore[no-redef]
        Base, BULB_PAIR, BULB_SINGLE, HEADLAMP, OIL_FILTER, TENANT, CONVERSATION, NOW, _ctx,
        _variant,
    )

from platform_admin.services import handover as handover_service
from platform_admin.services import menu, menu_quote, part_alert, staff_alerts

LEFT = "c-001"
BULB = "c-002"
PAIR = "c-003"
FILTER = "c-004"
STAFF = "254711111111"
DAY = datetime.date(2026, 12, 26)


class FakeHandovers:
    """In-memory ``saas.handover`` (tenant scoped) with the real dedupe rules the code relies on."""

    def __init__(self):
        self.rows: list[dict] = []
        self.failed: list[tuple[str, str]] = []
        self.notified: list[str] = []

    def create_request(self, tenant_id, *, wa_id, requested_product, dedupe_key, reason="x",
                       details=None, context=None, customer_id=None, conversation_id=None,
                       customer_name=None, database_url=None):
        key = " ".join(requested_product.lower().split())
        for row in self.rows:
            if row["tenant_id"] == tenant_id and (row["dedupe_key"] == dedupe_key or (
                    row["wa_id"] == wa_id and row["product_key"] == key
                    and row["status"] != "resolved")):
                return row, False
        row = {"id": f"00000000-0000-4000-8000-{len(self.rows) + 1:012d}", "tenant_id": tenant_id,
               "wa_id": wa_id, "requested_product": requested_product, "product_key": key,
               "dedupe_key": dedupe_key, "reason": reason, "details": dict(details or {}),
               "status": "pending", "customer_name": customer_name,
               "conversation_id": conversation_id, "notified_at": None, "created_at": None}
        self.rows.append(row)
        return row, True

    def part_keys_since(self, tenant_id, wa_id, *, hours=48, database_url=None):
        found = {}
        for row in self.rows:
            if row["tenant_id"] == tenant_id and row["wa_id"] == wa_id \
                    and row["reason"] == "unavailable_variant":
                for key in row["details"].get("part_keys") or []:
                    found.setdefault(key, row)
        return found

    def mark_notified(self, tenant_id, handover_id, target, database_url=None, **_kw):
        for row in self.rows:
            if row["id"] == handover_id:
                row["status"] = "notified"
        self.notified.append(handover_id)

    def mark_failed(self, tenant_id, handover_id, reason, database_url=None):
        for row in self.rows:
            if row["id"] == handover_id:
                row["status"] = "failed"
        self.failed.append((handover_id, reason))


class AlertBase(Base):
    """A context that can reach the team (channel, phone number id, staff contact)."""

    send_error: str | None = None

    def setUp(self):
        super().setUp()
        self.store = FakeHandovers()
        self.alerts: list[dict] = []
        self.silenced: list = []

        def send_alert(settings, **kwargs):
            self.alerts.append(kwargs)
            return staff_alerts.AlertSend(self.send_error, "wamid.staff", "text")

        for target in (
            mock.patch.object(part_alert.handover_store, "create_request", self.store.create_request),
            mock.patch.object(part_alert.handover_store, "part_keys_since", self.store.part_keys_since),
            mock.patch.object(handover_service.handover_store, "mark_notified", self.store.mark_notified),
            mock.patch.object(handover_service.handover_store, "mark_failed", self.store.mark_failed),
            mock.patch.object(handover_service.staff_alerts, "send_alert", send_alert),
            mock.patch.object(part_alert, "_day", side_effect=lambda ctx: self.day),
            mock.patch.object(menu.conversation_control, "request_human",
                              side_effect=lambda *a, **k: self.silenced.append(k)),
        ):
            target.start()
            self.addCleanup(target.stop)
        self.day = DAY
        self.world.products[1]["variants"][0].update(price="650.00", stock_quantity=5)
        self.world.products[0]["variants"][0].update(price="8000.00")
        self.ctx = self.make_ctx()

    def make_ctx(self, **overrides):
        document = {"currency": "KES", "business_name": "Test Parts", "timezone": "UTC",
                    "configuration": {"config": {"human_handover_number": STAFF},
                                      "quotations": {"enabled": True}, "menu": {"enabled": True}}}
        values = dict(
            settings=SimpleNamespace(whatsapp_send_enabled=True, app_database_url="unused",
                                     public_url="https://app.example.test",
                                     messaging_automations_enabled=False),
            document=document, channel={"channel_id": "ch1", "credentials_ref": "ref"},
            phone_number_id="pn1", message_id="wamid.in-1")
        values.update(overrides)
        return _ctx(self.world, **values)

    def out_of(self, variant_id):
        for product in self.world.products:
            for variant in product["variants"]:
                if variant["id"] == variant_id:
                    variant["availability"] = "OUT_OF_STOCK"

    def assert_not_silenced(self):
        self.assertEqual(self.silenced, [])


class MenuTapTests(AlertBase):
    def test_one_option_out_of_stock_alerts_the_team_once_and_the_customer_carries_on(self):
        self.out_of(BULB_SINGLE)  # "Single" is out, "Pair" is in stock
        reply = self.option(BULB_SINGLE)
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("is out of stock right now. I've told our team and they will reply here.",
                      reply.text)
        self.assertEqual(self.button_titles(reply), ["Other options", "Talk to staff", "Main menu"])
        self.assert_limits(reply)
        self.assert_not_silenced()
        self.assertEqual(self.store.notified, [self.store.rows[0]["id"]])
        self.assertEqual(self.store.rows[0]["reason"], "unavailable_variant")
        self.assertEqual(self.store.rows[0]["tenant_id"], TENANT)

    def test_the_alert_says_what_is_known_and_never_a_price_or_a_promise(self):
        self.out_of(BULB_SINGLE)
        self.option(BULB_SINGLE)
        text = self.alerts[0]["text"]
        self.assertIn("Part not available — Test Parts", text)
        self.assertIn("H4 headlamp bulb – Single", text)
        self.assertIn("out of stock", text)
        self.assertIn("Customer WhatsApp: 254700000094", text)
        self.assertIn("https://app.example.test/t/" + TENANT + "/handovers", text)
        self.assertNotIn("KES", text)
        self.assertEqual(self.alerts[0]["target"], STAFF)

    def test_the_same_tap_again_the_same_day_sends_no_second_alert(self):
        self.out_of(BULB_SINGLE)
        first = self.option(BULB_SINGLE)
        again = self.option(BULB_SINGLE)
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(len(self.store.rows), 1)
        self.assertIn("I've told our team", again.text)  # true: the first alert was accepted
        self.assertIn("I've told our team", first.text)

    def test_the_next_day_it_is_a_new_alert(self):
        self.out_of(BULB_SINGLE)
        self.option(BULB_SINGLE)
        self.day = DAY + datetime.timedelta(days=1)
        self.option(BULB_SINGLE)
        self.assertEqual(len(self.alerts), 2)

    def test_two_different_parts_are_two_alerts(self):
        self.out_of(BULB_SINGLE)
        self.out_of(OIL_FILTER)
        self.world.products[2]["variants"].append(_variant(
            "30000000-0000-4000-8000-0000000000ff", "Large", "900.00"))
        self.option(BULB_SINGLE)
        self.option(OIL_FILTER)
        self.assertEqual(len(self.alerts), 2)

    def test_an_alert_that_fails_is_never_called_told(self):
        self.send_error = "ServiceError: window closed"
        self.out_of(BULB_SINGLE)
        reply = self.option(BULB_SINGLE)
        self.assertNotIn("I've told our team", reply.text)
        self.assertIn("I've recorded your request, but I couldn't reach our team just now.",
                      reply.text)
        self.assertEqual(len(self.store.failed), 1)
        self.assertEqual(self.store.rows[0]["status"], "failed")
        again = self.option(BULB_SINGLE)  # still not called told, and no second alert today
        self.assertNotIn("I've told our team", again.text)
        self.assertEqual(len(self.alerts), 1)

    def test_no_staff_contact_is_an_honest_failure_not_a_claim(self):
        ctx = self.make_ctx(document={"currency": "KES", "configuration": {
            "quotations": {"enabled": True}, "menu": {"enabled": True}}})
        self.out_of(BULB_SINGLE)
        reply = self.tap(menu.make_action("opt", BULB_SINGLE, now=NOW), ctx)
        self.assertNotIn("I've told our team", reply.text)
        self.assertEqual(self.alerts, [])
        self.assertEqual(len(self.store.failed), 1)

    def test_a_whole_product_out_of_stock_keeps_the_existing_reply(self):
        self.out_of(BULB_SINGLE)
        self.out_of(BULB_PAIR)
        sentinel = menu.MenuReply(text="Notify me / See similar / Talk to staff")
        with mock.patch.object(menu, "_out_of_stock_offer", return_value=sentinel):
            self.assertIs(self.option(BULB_SINGLE), sentinel)
        self.assertEqual(self.alerts, [])
        # switch off: today's plain answer, still no part alert (the whole product is the stock-out case)
        reply = self.option(BULB_SINGLE)
        self.assertIn("Sorry, this option is out of stock right now.", reply.text)
        self.assertEqual(self.alerts, [])

    def test_in_stock_options_are_untouched(self):
        reply = self.option(BULB_PAIR)
        self.assertEqual(reply.kind, "list")
        self.assertEqual(self.alerts, [])

    def test_talk_to_staff_keeps_its_behaviour_and_pauses_samma(self):
        with mock.patch.object(menu.handover_service, "request_staff_assistance",
                               return_value=(True, "I've let the team know.")) as asked:
            reply = self.step("staff")
        asked.assert_called_once()
        self.assertEqual(len(self.silenced), 1)  # request_human: the chat is paused, as today
        self.assertTrue(reply.notice)

    def test_a_tapped_quantity_above_the_stock_alerts_and_the_rest_of_the_list_stays(self):
        self.option(OIL_FILTER)
        self.qty(OIL_FILTER, 2)
        self.option(BULB_SINGLE)
        reply = self.qty(BULB_SINGLE, 6)  # only 5 in stock
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("only 5 of H4 headlamp bulb – Single in stock", reply.text)
        self.assertIn("I've told our team", reply.text)
        self.assertIn("2 x Oil filter", reply.text)
        self.assertEqual(self.button_titles(reply), ["Add another item", "Get quotation", "Change list"])
        self.assert_not_silenced()


class FlowTests(AlertBase):
    def complete(self, payload, ctx=None):
        return menu.handle_flow_reply(ctx or self.ctx, menu.parse_flow_response(
            json.dumps(payload)), now=NOW)

    def setUp(self):
        super().setUp()
        world = self.world

        class Catalogue:
            def __init__(self, tenant_id, *_a, **_k):
                world.tenant_calls.append(tenant_id)

            def list_active_products(self):
                return world.active()

        for patch in (mock.patch.object(menu, "CatalogueService", Catalogue),
                      mock.patch.object(menu.quotation_service, "update_brief",
                                        return_value={})):
            patch.start()
            self.addCleanup(patch.stop)

    def parts(self, *items, **fields):
        data = {"choice": "quote_list", "parts": [c for c, _q in items], **fields}
        for n, (code, qty) in enumerate(items, start=1):
            data[f"s{n}"], data[f"q{n}"] = code, qty
        return data

    def test_left_out_right_in_one_alert_and_the_other_parts_are_still_quoted(self):
        self.world.products[0]["variants"].append(
            _variant("30000000-0000-4000-8000-000000000009", "Right", "8200.00",
                     code="c-009", sku="s-009"))
        self.out_of(HEADLAMP)
        reply = self.complete(self.parts((LEFT, "1"), ("c-009", "1"), (BULB, "2")))
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("Toyota Axio headlamp, 2012 to 2018 – Left is out of stock right now. "
                      "I've told our team and they will reply here.", reply.text)
        self.assertIn("1 x Toyota Axio headlamp, 2012 to 2018 – Right", reply.text)
        self.assertIn("2 x H4 headlamp bulb – Single", reply.text)
        self.assertEqual(self.button_titles(reply), ["Add another item", "Get quotation", "Change list"])
        self.assert_not_silenced()

    def test_t1100_full_list_plus_an_unavailable_part_one_alert_and_fallback_buttons(self):
        self.world.briefs[(TENANT, CONVERSATION)] = {"status": "collecting", "missing_fields": [],
            "brief": {"items": [{"product_name": f"Old {k}", "variant": "x", "quantity": 1,
                                 "variant_id": f"old-{k}", "menu": True} for k in range(20)]}}
        self.out_of(BULB_SINGLE)
        reply = self.complete(self.parts((LEFT, "1"), (BULB, "2"), details="c" * 1001))
        self.assertEqual(len(self.alerts), 1)
        self.assertLessEqual(len(self.alerts[0]["text"]), 4096)
        self.assertEqual(reply.text.count("I've told our team"), 1)
        self.assertIn("list is full", reply.text)
        self.assertEqual(self.button_titles(reply),
                         ["Browse products", "Talk to staff", "Main menu"])
        self.assertEqual(len(self.world.briefs[(TENANT, CONVERSATION)]["brief"]["items"]), 20)

    def test_the_same_form_again_the_same_day_sends_no_second_alert(self):
        self.out_of(HEADLAMP)
        self.complete(self.parts((LEFT, "1"), (BULB, "2")))
        self.complete(self.parts((LEFT, "1"), (BULB, "2")))
        self.assertEqual(len(self.alerts), 1)

    def test_two_unavailable_parts_in_one_form_make_one_alert_that_lists_both(self):
        self.out_of(HEADLAMP)
        self.world.products[1]["variants"][0]["stock_quantity"] = 1
        reply = self.complete(self.parts((LEFT, "1"), (BULB, "3"), (FILTER, "1"),
                                         details="Chassis NZE141, 2010"))
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(len(self.store.rows), 1)
        text = self.alerts[0]["text"]
        self.assertIn("Toyota Axio headlamp, 2012 to 2018 – Left", text)
        self.assertIn("H4 headlamp bulb – Single", text)
        self.assertIn("asked: 3", text)
        self.assertIn("in stock: 1", text)
        self.assertIn("Chassis / note: Chassis NZE141, 2010", text)
        self.assertEqual(reply.text.count("I've told our team"), 1)
        self.assertIn("1 x Oil filter", reply.text)

    def test_more_than_the_stock_is_reported_with_the_stock_and_the_quantity(self):
        reply = self.complete(self.parts((BULB, "9")))
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("only 5 of H4 headlamp bulb – Single in stock", reply.text)
        self.assertIn("asked: 9", self.alerts[0]["text"])
        self.assertIn("in stock: 5", self.alerts[0]["text"])

    def test_an_item_the_form_names_that_is_not_found_is_reported(self):
        reply = self.complete(self.parts(("zz-404", "1"), (BULB, "1")))
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("I couldn't find zz-404 in our list. I've told our team", reply.text)
        self.assertIn("1 x H4 headlamp bulb", reply.text)

    def test_quote_request_for_an_option_out_of_stock_while_others_are_in_stock(self):
        self.out_of(BULB_SINGLE)
        reply = self.complete({"choice": "quote_request", "item": "H4 headlamp bulb",
                               "size": "Single", "quantity": "2", "details": "Chassis ABC"})
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("is out of stock right now. I've told our team", reply.text)
        self.assertIn("Pair", reply.text)  # the options that are available
        self.assertIn("Chassis ABC", self.alerts[0]["text"])
        self.assert_not_silenced()

    def test_quote_request_for_a_part_not_in_the_catalogue(self):
        reply = self.complete({"choice": "quote_request", "item": "Axio fog lamp"})
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("I couldn't find Axio fog lamp in our list. I've told our team", reply.text)
        self.assertEqual(self.button_titles(reply), ["Browse products", "Talk to staff", "Main menu"])

    def test_part_request_goes_to_the_team_and_does_not_pause_samma(self):
        reply = self.complete({"choice": "part_request", "item": "Axio fog lamp",
                               "details": "chassis NZE141"})
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("Chassis / note: chassis NZE141", self.alerts[0]["text"])
        self.assertIn("I couldn't find Axio fog lamp in our list.", reply.text)
        self.assert_not_silenced()
        self.complete({"choice": "part_request", "item": "axio  FOG lamp"})  # same part, same day
        self.assertEqual(len(self.alerts), 1)

    def test_an_alert_failure_in_a_form_is_honest(self):
        self.send_error = "ServiceError: window closed"
        reply = self.complete({"choice": "part_request", "item": "Axio fog lamp"})
        self.assertNotIn("I've told our team", reply.text)
        self.assertIn("I couldn't reach our team just now", reply.text)

    def test_no_second_tenants_data_is_read(self):
        self.out_of(HEADLAMP)
        self.complete(self.parts((LEFT, "1")))
        self.assertEqual({row["tenant_id"] for row in self.store.rows}, {TENANT})
        self.assertLessEqual(set(self.world.tenant_calls), {TENANT})


class ReportTests(AlertBase):
    def test_no_way_to_reach_the_team_is_never_a_claim(self):
        ctx = self.make_ctx(channel=None)
        outcome = part_alert.report(ctx, [part_alert.Part("Axio fog lamp", part_alert.NOT_FOUND)])
        self.assertFalse(outcome.notified)
        self.assertNotIn("I've told our team", outcome.text)
        self.assertEqual(self.alerts, [])

    def test_a_storage_failure_is_honest_and_never_raises(self):
        with mock.patch.object(part_alert.handover_store, "part_keys_since",
                               side_effect=RuntimeError("db down")):
            outcome = part_alert.report(self.ctx, [part_alert.Part("Axio fog lamp",
                                                                   part_alert.NOT_FOUND)])
        self.assertFalse(outcome.recorded)
        self.assertNotIn("I've told our team", outcome.text)

    def test_many_parts_are_counted_in_the_customer_text_and_all_listed_for_staff(self):
        parts = [part_alert.Part(f"Part {n}", part_alert.OUT_OF_STOCK, key=f"k{n}") for n in range(9)]
        outcome = part_alert.report(self.ctx, parts)
        self.assertIn("and 3 more", outcome.text)
        self.assertEqual(self.alerts[0]["text"].count("- Part "), 9)

    def test_the_customer_wording_never_promises_a_date_a_price_or_that_it_will_be_found(self):
        for kind in part_alert.KINDS:
            for notified, recorded in ((True, True), (False, True), (False, False)):
                text = part_alert.customer_text(
                    [part_alert.Part("Left lamp", kind, stock=2)], notified=notified,
                    recorded=recorded)
                lowered = text.lower()
                for word in ("will be back", "tomorrow", "we will find", "price", "kes", "date"):
                    self.assertNotIn(word, lowered)


if __name__ == "__main__":
    unittest.main()
