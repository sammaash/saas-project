"""T1099 (B): Place order after a quotation.

Database-free: the in-memory World of the T1094 tests, the in-memory handover store of the part
alert tests, and a small in-memory ``orders`` store behind ``tenant_admin``. Nothing is sent; all data
is fake.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import unittest
from decimal import Decimal
from unittest import mock

try:
    from .test_part_alert_t1099 import AlertBase, DAY, STAFF
    from .test_menu_quote_t1094 import (
        BULB_SINGLE, CONVERSATION, HEADLAMP, NOW, OIL_FILTER, P_BULB, P_HEADLAMP, TENANT,
    )
except ImportError:  # discovery inside the tests directory
    from test_part_alert_t1099 import AlertBase, DAY, STAFF  # type: ignore[no-redef]
    from test_menu_quote_t1094 import (  # type: ignore[no-redef]
        BULB_SINGLE, CONVERSATION, HEADLAMP, NOW, OIL_FILTER, P_BULB, P_HEADLAMP, TENANT,
    )

from platform_admin.services import menu, menu_quote, quote_order
from saas import quotations as saas_quotations

QID = "50000000-0000-4000-8000-000000000001"
QID2 = "50000000-0000-4000-8000-000000000002"
OTHER_WA = "254799999999"


class FakeOrders:
    """The tenant's ``orders`` behind ``tenant_admin`` (idempotency key unique per tenant)."""

    def __init__(self):
        self.orders: dict[tuple[str, str], dict] = {}
        self.items: dict[str, list[dict]] = {}
        self.created = 0
        self.calls: list[str] = []

    @contextlib.contextmanager
    def admin(self, tenant_id, database_url=None):
        yield FakeAdmin(self, tenant_id)


class FakeAdmin:
    def __init__(self, store: FakeOrders, tenant_id: str):
        self.store, self.tenant = store, tenant_id

    def get_order_by_idempotency_key(self, key):
        self.store.calls.append(self.tenant)
        return self.store.orders.get((self.tenant, key))

    def create_order(self, **values):
        key = values["idempotency_key"]
        if (self.tenant, key) in self.store.orders:
            error = RuntimeError("duplicate key")
            error.sqlstate = "23505"  # type: ignore[attr-defined]
            raise error
        self.store.created += 1
        order = {"id": f"60000000-0000-4000-8000-{self.store.created:012d}",
                 "order_number": f"ORD-{self.store.created:04d}", "status": "draft",
                 "total": Decimal("0"), "tenant_id": self.tenant, **values}
        self.store.orders[(self.tenant, key)] = order
        self.store.items[order["id"]] = []
        return order["id"]

    def get_order_by_number_for_whatsapp(self, number, wa_id):
        found = next((o for (tenant, _k), o in self.store.orders.items()
                      if tenant == self.tenant and o["order_number"] == number
                      and o.get("whatsapp_wa_id") == wa_id), None)
        return dict(found) if found else None

    def get_order_payment_status(self, order_id):
        order = self._by_id(order_id)
        return {"order_number": order["order_number"], "status": order["status"],
                "total": order["total"], "amount_paid": Decimal("0"),
                "outstanding_balance": order["total"], "payment_status": "unpaid"}

    def _by_id(self, order_id):
        return next(o for o in self.store.orders.values() if o["id"] == order_id)

    def add_order_item(self, order_id, *, name, quantity, unit_price, item_type="product", **extra):
        total = Decimal(str(unit_price)) * quantity
        self.store.items[order_id].append({"name": name, "quantity": quantity, "item_type": item_type,
                                           "unit_price": Decimal(str(unit_price)),
                                           "line_total": total, **extra})
        order = self._by_id(order_id)
        order["total"] = sum(i["line_total"] for i in self.store.items[order_id])
        return len(self.store.items[order_id])

    def confirm_order(self, order_id):
        self._by_id(order_id)["status"] = "pending_payment"

    def get_order(self, order_id):
        return self._by_id(order_id)

    def list_order_items(self, order_id):
        return list(self.store.items[order_id])


def quotation(qid=QID, *, wa="254700000094", tenant=TENANT, number="Q-1", expiry=None, **extra):
    return {
        "id": qid, "tenant_id": tenant, "customer_wa_id": wa, "quotation_number": number,
        "status": "issued", "currency": "KES", "total": "9300.00", "tax_amount": "0.00",
        "customer_name": "Test Customer", "expiry_date": expiry or DAY + datetime.timedelta(days=14),
        "lines": [
            {"sku": "s-001", "description": "Toyota Axio headlamp, 2012 to 2018 – Left",
             "quantity": 1, "unit_price": "8000.00", "subtotal": "8000.00",
             "source_variant_id": HEADLAMP, "source_product_id": P_HEADLAMP},
            {"sku": "s-002", "description": "H4 headlamp bulb – Single", "quantity": 2,
             "unit_price": "650.00", "subtotal": "1300.00",
             "source_variant_id": BULB_SINGLE, "source_product_id": P_BULB}],
        **extra}


class OrderBase(AlertBase):
    def setUp(self):
        super().setUp()
        self.orders = FakeOrders()
        self.quotes = {QID: quotation()}
        self.flagged: list = []
        self.world.products[0]["variants"][0]["price"] = "8000.00"
        self.world.products[1]["variants"][0].update(price="650.00", stock_quantity=5)

        def get_quotation(settings, tenant_id, quotation_id, *, customer_wa_id=None):
            found = self.quotes.get(quotation_id)
            if found is None or found["tenant_id"] != tenant_id:
                return None
            if customer_wa_id is not None and found["customer_wa_id"] != customer_wa_id:
                return None
            return dict(found)

        def latest(settings, tenant_id, wa_id):
            mine = [q for q in self.quotes.values()
                    if q["tenant_id"] == tenant_id and q["customer_wa_id"] == wa_id]
            return dict(mine[-1]) if mine else None

        for target in (
            mock.patch.object(quote_order, "tenant_admin", self.orders.admin),
            mock.patch.object(saas_quotations, "get_quotation", get_quotation),
            mock.patch.object(saas_quotations, "latest_quotation_for_customer", latest),
            mock.patch.object(quote_order.conversation_control, "set_needs_attention",
                              side_effect=lambda *a, **k: self.flagged.append(k)),
        ):
            target.start()
            self.addCleanup(target.stop)
        self.ctx = self.order_ctx()

    def order_ctx(self, place_order=True, **overrides):
        ctx = self.make_ctx(**overrides)
        configuration = dict(ctx.document["configuration"])
        configuration["quotations"] = {"enabled": True, **({"place_order": place_order}
                                                           if place_order is not None else {})}
        return dataclasses.replace(ctx, document={**ctx.document, "configuration": configuration})

    def place_order(self, qid=QID, ctx=None):
        return self.tap(menu.make_action("qop", qid, now=NOW), ctx)

    def fulfil(self, how, qid=QID, ctx=None):
        return self.tap(menu.make_action("qof", f"{how}-{qid}", now=NOW), ctx)

    def say_text(self, text, ctx=None):
        return quote_order.handle_text(ctx or self.ctx, text, now=NOW)

    def assert_nothing_created(self):
        self.assertEqual(self.orders.created, 0)
        self.assertEqual(self.alerts, [])
        self.assertEqual(self.store.rows, [])


class SwitchTests(unittest.TestCase):
    def test_only_a_stored_json_true_with_quotations_on_enables_it(self):
        on = {"quotations": {"enabled": True, "place_order": True}}
        self.assertTrue(saas_quotations.place_order_enabled(on))
        for bad in (None, {}, {"quotations": {"place_order": True}},
                    {"quotations": {"enabled": True}},
                    {"quotations": {"enabled": True, "place_order": "true"}},
                    {"quotations": {"enabled": True, "place_order": 1}},
                    {"quotations": {"enabled": False, "place_order": True}}, "x"):
            self.assertFalse(saas_quotations.place_order_enabled(bad), bad)


class BotStudioSwitchTests(unittest.TestCase):
    """The tenant switch in Bot Studio, next to the quotation switch."""

    def patch(self, **form):
        from platform_admin.services import bot_config  # noqa: PLC0415

        return bot_config._quotations_patch(bot_config.SubmittedForm(form))  # noqa: SLF001

    def test_it_saves_json_true_and_false_without_touching_the_other_switch(self):
        self.assertEqual(self.patch(present_quotations_place_order="1", quotations_place_order="1"),
                         {"configuration": {"quotations": {"place_order": True}}})
        self.assertEqual(self.patch(present_quotations_place_order="1"),
                         {"configuration": {"quotations": {"place_order": False}}})
        both = self.patch(present_quotations_enabled="1", quotations_enabled="1",
                          present_quotations_place_order="1", quotations_place_order="1")
        self.assertEqual(both, {"configuration": {"quotations": {"enabled": True,
                                                                 "place_order": True}}})

    def test_a_save_that_does_not_carry_it_leaves_the_stored_value_alone(self):
        self.assertEqual(self.patch(present_quotations_enabled="1", quotations_enabled="1"),
                         {"configuration": {"quotations": {"enabled": True}}})
        self.assertEqual(self.patch(), {})

    def test_the_template_shows_the_switch(self):
        text = open("platform_admin/templates/tenant_studio.html", encoding="utf-8").read()
        self.assertIn('name="quotations_place_order"', text)
        self.assertIn('name="present_quotations_place_order"', text)


class TypedWordsTests(unittest.TestCase):
    def test_the_words_that_place_an_order(self):
        for text in ("place order", "Place Order!", "please place my order", "nataka kuorder",
                     "Nataka ku order", "nataka kuweka order", "naomba kuorder"):
            self.assertTrue(quote_order.is_place_order_text(text), text)

    def test_a_bare_yes_or_ok_never_places_an_order(self):
        for text in ("yes", "ok", "okay", "ndiyo", "sawa", "Yes please", "order", "ok place it",
                     "I want to order", "how do I place an order?"):
            self.assertFalse(quote_order.is_place_order_text(text), text)


class OfferTests(OrderBase):
    def test_the_message_after_the_pdf_has_three_buttons_for_this_quotation(self):
        reply = quote_order.offer_reply(self.quotes[QID], now=NOW)
        self.assertEqual(self.button_titles(reply), ["Place order", "Change list", "Talk to staff"])
        self.assert_limits(reply)
        parsed = [menu.parse_action(b["id"], now=NOW).selection for b in reply.buttons]
        self.assertEqual([p.step for p in parsed], ["qop", "qcl", "staff"])
        self.assertEqual([p.arg for p in parsed[:2]], [QID, QID])


class PlaceOrderTests(OrderBase):
    def test_quotation_to_pick_up_one_order_one_alert_one_message(self):
        ask = self.place_order()
        self.assertEqual(self.button_titles(ask), ["Pick up", "Delivery"])
        self.assertEqual(self.orders.created, 0)  # nothing yet
        reply = self.fulfil("p")
        self.assertEqual(self.orders.created, 1)
        order = next(iter(self.orders.orders.values()))
        self.assertEqual(order["status"], "pending_payment")  # the status before payment
        self.assertEqual(order["total"], Decimal("9300.00"))
        self.assertEqual(order["fulfilment"], "pickup")
        self.assertEqual(order["idempotency_key"], f"quotation:{QID}")
        self.assertEqual(order["whatsapp_wa_id"], "254700000094")
        self.assertEqual(reply.text, (
            "Order ORD-0001 received: 1 x Toyota Axio headlamp, 2012 to 2018 – Left, "
            "2 x H4 headlamp bulb – Single, total KES 9,300.00. "
            "Our team will confirm the fit and how to pay."))
        self.assertTrue(reply.consent_due)  # the consent question comes after the order
        self.assertEqual(len(self.alerts), 1)
        self.assert_not_silenced()

    def test_prices_come_from_the_quotation_and_nothing_is_paid_or_reserved(self):
        self.fulfil("p")
        items = next(iter(self.orders.items.values()))
        self.assertEqual([(i["quantity"], i["unit_price"]) for i in items],
                         [(1, Decimal("8000.00")), (2, Decimal("650.00"))])
        self.assertEqual({i["variant_id"] for i in items}, {HEADLAMP, BULB_SINGLE})

    def test_the_staff_alert_has_everything_the_team_needs(self):
        self.fulfil("p")
        text = self.alerts[0]["text"]
        self.assertIn("New order ORD-0001 — Test Parts", text)
        self.assertIn("Customer name: Test Customer", text)
        self.assertIn("1 x Toyota Axio headlamp, 2012 to 2018 – Left: KES 8,000.00", text)
        self.assertIn("2 x H4 headlamp bulb – Single: KES 1,300.00", text)
        self.assertIn("Total: KES 9,300.00 (quotation Q-1)", text)
        self.assertIn("Pick up", text)
        self.assertIn("Not paid. No stock reserved.", text)
        self.assertIn("https://app.example.test/t/" + TENANT + "/handovers", text)
        self.assertEqual(self.alerts[0]["values"]["reason"], "New order ORD-0001")

    def test_the_request_is_labelled_new_order_and_the_inbox_is_flagged_without_pausing(self):
        self.fulfil("p")
        row = self.store.rows[0]
        self.assertEqual(row["requested_product"], "New order ORD-0001")
        self.assertEqual(row["details"]["fulfilment"], "Pick up")
        self.assertEqual(row["status"], "notified")
        self.assertEqual(len(self.flagged), 1)
        self.assertTrue(self.flagged[0]["active"])
        self.assertEqual(self.flagged[0]["source"], "order")  # T1104: the chat can say it is a new order
        self.assert_not_silenced()

    def test_the_chassis_note_from_the_form_goes_to_the_team(self):
        self.world.briefs[(TENANT, CONVERSATION)] = {
            "brief": {"items": [], "notes": "Chassis NZE141, 2010"}, "status": "quoted",
            "missing_fields": []}
        self.fulfil("p")
        self.assertIn("Chassis / note: Chassis NZE141, 2010", self.alerts[0]["text"])

    def test_delivery_asks_for_the_place_in_one_message_and_stores_it(self):
        ask = self.fulfil("d")
        self.assertEqual(self.orders.created, 0)
        self.assertIn("Where should we deliver?", ask.text)
        for word in ("KES", "fee", "charge of", "cost of"):
            self.assertNotIn(word, ask.text)
        reply = self.say_text("Westlands, near Sarit Centre")
        order = next(iter(self.orders.orders.values()))
        self.assertEqual(order["fulfilment"], "delivery")
        self.assertEqual(order["delivery_location"], "Westlands, near Sarit Centre")
        self.assertIn("Order ORD-0001 received", reply.text)
        self.assertNotIn("fee", reply.text)
        self.assertIn("Delivery to: Westlands, near Sarit Centre", self.alerts[0]["text"])
        self.assertEqual(len(self.alerts), 1)
        # the question is answered: the next message is not a place again
        self.assertIsNone(self.say_text("Kilimani"))
        self.assertEqual(self.orders.created, 1)

    def test_a_place_typed_without_being_asked_is_not_an_order(self):
        self.assertIsNone(self.say_text("Westlands, near Sarit Centre"))
        self.assert_nothing_created()

    def test_the_place_question_expires(self):
        self.fulfil("d")
        with mock.patch.object(quote_order, "_now", return_value=quote_order._now() + 3600):
            self.assertIsNone(self.say_text("Westlands"))
        self.assertEqual(self.orders.created, 0)

    def test_cancel_while_asked_for_the_place(self):
        self.fulfil("d")
        reply = self.say_text("cancel")
        self.assertIn("I haven't placed an order", reply.text)
        self.assertIsNone(self.say_text("Westlands"))
        self.assert_nothing_created()

    def test_a_word_that_is_not_a_place_is_not_taken_as_one(self):
        self.fulfil("d")
        for text in ("yes", "ok", "12", "menu", "x"):
            self.assertIsNone(self.say_text(text), text)
        self.assertEqual(self.orders.created, 0)

    def test_a_question_while_the_place_is_awaited_never_places_an_order(self):
        self.fulfil("d")
        for text in ("How much is delivery?", "how much is delivery", "do you deliver to Thika?",
                     "Thika?", "bei ya delivery ni gani", "can I pick up instead", "I want to change the list",
                     "cancel my order", "remove the bulbs", "delivery ni ngapi"):
            with self.subTest(text=text):
                self.assertIsNone(self.say_text(text))
        self.assert_nothing_created()
        # the question stays open: a real place still completes the order
        self.assertIn("Order ORD-0001 received", self.say_text("Thika town").text)
        self.assertEqual(self.orders.created, 1)

    def test_ordinary_places_are_accepted(self):
        for text in ("Westlands", "No. 5 Ngong Road", "Thika town, near the stadium", "Nakuru CBD",
                     "Delivery to Kasarani", "I'm in Ruiru", "Industrial Area, Enterprise Rd"):
            with self.subTest(text=text):
                self.orders.orders.clear()
                self.orders.created = 0
                self.fulfil("d")
                self.assertIn("received", self.say_text(text).text)

    def test_items_are_named_shortly_not_with_the_whole_description(self):
        long = "Sample part. Fit is checked with the chassis number before sale."
        q = quotation()
        for line in q["lines"]:
            line["description"] += f": {long}"
        self.quotes[QID] = q
        reply = self.fulfil("p")
        self.assertIn("1 x Toyota Axio headlamp, 2012 to 2018 – Left, 2 x H4 headlamp bulb – Single",
                      reply.text)
        self.assertNotIn("Sample part", reply.text)
        self.assertNotIn("Sample part", self.alerts[0]["text"])

    def test_double_tap_and_duplicate_webhook_give_one_order_and_one_alert(self):
        first = self.fulfil("p")
        second = self.fulfil("p")
        third = self.fulfil("p")
        self.assertEqual(self.orders.created, 1)
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(len(self.store.rows), 1)
        self.assertIn("Order ORD-0001 received", first.text)
        for again in (second, third):
            self.assertIn("Order ORD-0001 was already received", again.text)
            self.assertIn("I haven't created another one", again.text)
            self.assertFalse(again.consent_due)

    def test_a_lost_race_on_the_key_returns_the_winner(self):
        # two taps both passed the lookup; the second insert hits the unique key
        real = FakeAdmin.get_order_by_idempotency_key
        calls = {"n": 0}

        def blind_first(self_, key):
            calls["n"] += 1
            return None if calls["n"] == 1 else real(self_, key)

        self.fulfil("p")
        with mock.patch.object(FakeAdmin, "get_order_by_idempotency_key", blind_first):
            order, items, created = quote_order._create_order(
                self.ctx, self.quotes[QID], "pickup", None)
        self.assertFalse(created)
        self.assertEqual(order["order_number"], "ORD-0001")
        self.assertEqual(self.orders.created, 1)

    def test_tax_in_the_quotation_keeps_the_order_total_equal_to_it(self):
        self.quotes[QID].update(tax_amount="1488.00", total="10788.00")
        self.fulfil("p")
        order = next(iter(self.orders.orders.values()))
        self.assertEqual(order["total"], Decimal("10788.00"))

    def test_an_alert_failure_keeps_the_order_and_shows_on_the_request(self):
        self.send_error = "ServiceError: window closed"
        reply = self.fulfil("p")
        self.assertEqual(self.orders.created, 1)
        self.assertIn("Order ORD-0001 received", reply.text)
        self.assertEqual(self.store.rows[0]["status"], "failed")  # visible on the Handovers page
        self.assertEqual(len(self.store.failed), 1)
        self.assertEqual(len(self.flagged), 1)

    def test_a_storage_failure_creates_nothing_and_says_so(self):
        with mock.patch.object(FakeAdmin, "add_order_item", side_effect=ValueError("boom")):
            reply = self.fulfil("p")
        self.assertIn("nothing was created", reply.text)
        self.assertEqual(self.alerts, [])
        self.assertEqual(self.store.rows, [])

    def test_samma_keeps_answering_after_an_order(self):
        self.fulfil("p")
        self.assertEqual(self.silenced, [])
        # the typed path says nothing more about it and the menu still works
        self.assertEqual(self.step("main").kind, "list")


class CheckAgainTests(OrderBase):
    def assert_told(self, reply, *fragments):
        for fragment in fragments:
            self.assertIn(fragment, reply.text)
        self.assertIn("I haven't placed an order", reply.text)
        self.assertEqual(self.button_titles(reply), ["Change list", "Talk to staff"])
        self.assert_limits(reply)
        self.assert_nothing_created()

    def test_price_changed(self):
        self.world.products[0]["variants"][0]["price"] = "8500.00"
        self.assert_told(self.place_order(), "the price of Toyota Axio headlamp, 2012 to 2018 – Left "
                         "changed from KES 8,000.00 to KES 8,500.00", "Since your quotation")

    def test_out_of_stock(self):
        self.out_of(BULB_SINGLE)
        self.assert_told(self.place_order(), "H4 headlamp bulb – Single is out of stock")

    def test_more_than_the_stock(self):
        self.world.products[1]["variants"][0]["stock_quantity"] = 1
        self.assert_told(self.place_order(), "only 1 of H4 headlamp bulb – Single in stock "
                         "(you asked for 2)")

    def test_option_removed_or_inactive(self):
        self.world.products[1]["variants"][0]["is_active"] = False
        self.assert_told(self.place_order(), "H4 headlamp bulb – Single is no longer available")

    def test_expired_quotation(self):
        self.quotes[QID]["expiry_date"] = DAY - datetime.timedelta(days=1)
        self.assert_told(self.place_order(), "Quotation Q-1 has expired.")

    def test_a_cancelled_quotation(self):
        self.quotes[QID]["status"] = "cancelled"
        self.assert_told(self.place_order(), "no longer valid")

    def test_already_ordered_creates_nothing_new(self):
        self.fulfil("p")
        reply = self.place_order()
        self.assertIn("Order ORD-0001 was already received", reply.text)
        self.assertEqual(self.orders.created, 1)
        self.assertEqual(len(self.alerts), 1)

    def test_it_is_checked_again_when_the_place_arrives(self):
        self.fulfil("d")
        self.out_of(BULB_SINGLE)  # changes between the question and the answer
        reply = self.say_text("Westlands")
        self.assertIn("out of stock", reply.text)
        self.assertIn("I haven't placed an order", reply.text)
        self.assertEqual(self.orders.created, 0)
        self.assertIsNone(self.say_text("Westlands"))  # and the question is closed

    def test_the_catalogue_cannot_be_read(self):
        with mock.patch.object(menu, "_catalogue", return_value=None):
            reply = self.place_order()
        self.assertIn("haven't placed an order", reply.text)
        self.assert_nothing_created()

    def test_the_new_quotation_is_offered_through_change_list(self):
        self.out_of(BULB_SINGLE)
        reply = self.place_order()
        self.assertEqual(menu.parse_action(reply.buttons[0]["id"], now=NOW).selection.step, "qcl")


class OwnershipTests(OrderBase):
    def test_another_customers_quotation_is_refused(self):
        self.quotes[QID2] = quotation(QID2, wa=OTHER_WA, number="Q-2")
        for reply in (self.place_order(QID2), self.fulfil("p", QID2), self.fulfil("d", QID2)):
            self.assertIn("couldn't find that quotation", reply.text)
        self.assert_nothing_created()
        self.assertIsNone(self.say_text("Westlands"))

    def test_another_tenants_quotation_is_refused(self):
        self.quotes[QID2] = quotation(QID2, tenant="tenant-other", number="Q-2")
        self.assertIn("couldn't find that quotation", self.place_order(QID2).text)
        self.assertIn("couldn't find that quotation", self.fulfil("p", QID2).text)
        self.assert_nothing_created()

    def test_an_unknown_or_malformed_id_is_refused(self):
        for arg in ("50000000-0000-4000-8000-0000000000ff", "not-a-uuid"):
            reply = self.tap(menu.make_action("qop", arg, now=NOW))
            self.assertIn("couldn't find that quotation", reply.text)
        self.assertIn("couldn't find that quotation", self.tap(
            menu.make_action("qof", "p-nonsense", now=NOW)).text)
        self.assert_nothing_created()

    def test_typed_place_order_uses_only_this_customers_latest_quotation(self):
        self.quotes[QID2] = quotation(QID2, wa=OTHER_WA, number="Q-2")
        reply = self.say_text("place order")
        arg = menu.parse_action(reply.buttons[0]["id"], now=NOW).selection.arg
        self.assertEqual(arg, f"p-{QID}")

    def test_every_order_read_and_write_is_for_this_tenant(self):
        self.fulfil("p")
        self.assertEqual(set(self.orders.calls), {TENANT})
        self.assertEqual(next(iter(self.orders.orders))[0], TENANT)


class TypedPlaceOrderTests(OrderBase):
    def test_place_order_in_words_does_what_the_button_does(self):
        for text in ("place order", "nataka kuorder"):
            reply = self.say_text(text)
            self.assertEqual(self.button_titles(reply), ["Pick up", "Delivery"], text)

    def test_yes_or_ok_after_the_pdf_places_nothing(self):
        for text in ("yes", "ok", "okay", "ndiyo"):
            self.assertIsNone(self.say_text(text), text)
        self.assert_nothing_created()

    def test_place_order_with_no_quotation_is_not_ours(self):
        self.quotes.clear()
        self.assertIsNone(self.say_text("place order"))
        self.assert_nothing_created()

    def test_typed_after_it_is_already_ordered(self):
        self.fulfil("p")
        pick = self.say_text("place order")
        self.assertIn("was already received", pick.text)
        self.assertEqual(self.orders.created, 1)


class MyOrderTests(OrderBase):
    def test_my_order_finds_the_order_for_the_same_customer_only(self):
        self.fulfil("p")
        number = next(iter(self.orders.orders.values()))["order_number"]
        with mock.patch.object(menu, "tenant_admin", self.orders.admin):
            mine = menu._order_status(self.ctx, number, now=NOW)  # noqa: SLF001
            other = menu._order_status(  # noqa: SLF001
                dataclasses.replace(self.ctx, wa_id=OTHER_WA), number, now=NOW)
        self.assertIn(f"Order {number}", mine.text)
        self.assertIn("Total: KES 9,300.00", mine.text)
        self.assertNotIn(number, other.text)
        self.assertIn("couldn't find an order", other.text)

    def test_my_order_does_not_find_it_for_another_tenant(self):
        self.fulfil("p")
        number = next(iter(self.orders.orders.values()))["order_number"]
        foreign = dataclasses.replace(self.ctx, tenant_id="other-tenant")
        with mock.patch.object(menu, "tenant_admin", self.orders.admin):
            reply = menu._order_status(foreign, number, now=NOW)  # noqa: SLF001
        self.assertIn("couldn't find an order", reply.text)


class SwitchOffTests(OrderBase):
    def test_switch_off_nothing_after_a_quotation_changes(self):
        for place_order in (None, False):
            ctx = self.order_ctx(place_order=place_order)
            self.assertFalse(quote_order.enabled(ctx))
            self.assertIsNone(self.say_text("place order", ctx))
            for tap in (self.place_order(ctx=ctx), self.fulfil("p", ctx=ctx), self.fulfil("d", ctx=ctx),
                        self.tap(menu.make_action("qcl", QID, now=NOW), ctx)):
                self.assertIn("isn't available right now", tap.text)
        self.assert_nothing_created()

    def test_quotations_off_or_sending_off_is_off(self):
        on = self.order_ctx()
        self.assertTrue(quote_order.enabled(on))
        cases = {
            "quotations off": dataclasses.replace(on, document={**on.document, "configuration": {
                "quotations": {"enabled": False, "place_order": True}, "menu": {"enabled": True}}}),
            "sending off": dataclasses.replace(on, settings=mock.Mock(
                whatsapp_send_enabled=False, app_database_url="unused")),
        }
        for name, ctx in cases.items():
            self.assertFalse(quote_order.enabled(ctx), name)
            self.assertIsNone(self.say_text("place order", ctx), name)
        self.assert_nothing_created()

    def test_the_one_switch_is_enough_the_general_menu_switch_is_not_needed(self):
        on = self.order_ctx()
        menu_off = dataclasses.replace(on, document={**on.document, "configuration": {
            "quotations": {"enabled": True, "place_order": True}}})
        self.assertFalse(menu.is_enabled(menu_off.document))
        self.assertTrue(quote_order.enabled(menu_off))
        ask = self.tap(menu.make_action("qop", QID, now=NOW), menu_off)
        self.assertEqual(self.button_titles(ask), ["Pick up", "Delivery"])
        self.tap(menu.make_action("qof", f"p-{QID}", now=NOW), menu_off)
        self.assertEqual(self.orders.created, 1)
        typed = self.say_text("place order", menu_off)
        self.assertIn("was already received", typed.text)
        self.assertEqual(self.orders.created, 1)

    def test_the_menu_row_place_an_order_is_unchanged_with_the_switch_on(self):
        reply = self.step("order")
        self.assertIn("To place an order, tell us what you'd like", reply.text)


class ChangeListTests(OrderBase):
    def test_change_list_reopens_the_quoted_items_as_the_open_list(self):
        self.world.briefs[(TENANT, CONVERSATION)] = {
            "brief": {"items": [], "notes": "Chassis NZE141"}, "status": "quoted",
            "missing_fields": []}
        reply = self.tap(menu.make_action("qcl", QID, now=NOW))
        self.assertEqual(self.button_titles(reply), ["Add another item", "Get quotation", "Change list"])
        self.assertIn("I've reopened the parts from quotation Q-1", reply.text)
        self.assertIn("Total: KES 9,300.00", reply.text)
        self.assertEqual([(i["variant_id"], i["quantity"]) for i in self.items()],
                         [(HEADLAMP, 1), (BULB_SINGLE, 2)])
        row = self.world.briefs[(TENANT, CONVERSATION)]
        self.assertEqual(row["status"], "collecting")
        self.assertEqual(row["brief"]["notes"], "Chassis NZE141")
        self.assertEqual(self.orders.created, 0)

    def test_parts_that_are_gone_are_left_out_and_said(self):
        self.world.products[1]["variants"][0]["is_active"] = False
        reply = self.tap(menu.make_action("qcl", QID, now=NOW))
        self.assertIn("left out what is no longer available: H4 headlamp bulb – Single", reply.text)
        self.assertEqual([i["variant_id"] for i in self.items()], [HEADLAMP])

    def test_another_customers_quotation_cannot_be_reopened(self):
        self.quotes[QID2] = quotation(QID2, wa=OTHER_WA)
        reply = self.tap(menu.make_action("qcl", QID2, now=NOW))
        self.assertIn("couldn't find that quotation", reply.text)
        self.assertEqual(self.items(), [])

    def test_starting_a_new_list_drops_an_unanswered_place_question(self):
        self.fulfil("d")
        self.option(OIL_FILTER)  # the customer moved on: the list is rewritten
        self.qty(OIL_FILTER, 1)
        self.assertIsNone(self.say_text("Westlands"))
        self.assertEqual(self.orders.created, 0)


if __name__ == "__main__":
    unittest.main()
