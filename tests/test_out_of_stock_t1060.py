"""Out-of-stock flow (T1060): honest reply + "Notify me", team alert, evening summary and the
"Back in stock" window.

Runs the real services, routes, RLS and dispatch boundary against the local test database with a
synthetic channel, customers and products on tenant two; only the final HTTPS call to Meta is
replaced, so nothing leaves the machine. Numbers are digit-only placeholders (never real or
E.164-formatted).
"""

from __future__ import annotations

import dataclasses
import time as time_module
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from platform_admin.app import create_app
from platform_admin.services import customers as customer_service
from platform_admin.services import menu as menu_service
from platform_admin.services import restock as rs
from platform_admin.services import stockout as so
from platform_admin.services import automation_pump, whatsapp
from saas import plans
from tests.saas_test_support import TENANT_TWO_ID, TENANT_TWO_OWNER_USER_ID
from tests.test_automations import AutomationDatabaseCase, as_superuser
from tests.test_plan_tiers import PlanFixtureMixin

UTC = timezone.utc
CSRF = "test-csrf"
# 2026-12-02: Nairobi is UTC+3, so 14:00Z is 17:00 there and 15:00Z is 18:00.
BEFORE_SIX = datetime(2026, 12, 2, 14, 0, tzinfo=UTC)
SIX_PM = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
NEXT_DAY = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)


class OutOfStockCase(PlanFixtureMixin, AutomationDatabaseCase):
    def setUp(self):
        super().setUp()
        self.settings = dataclasses.replace(self.settings, public_url="https://dash.example.test")
        self.staff = "1666" + self.suffix[:7]
        self.extra_customers: list[str] = []
        self.category = f"Cakes{self.suffix}"
        self.product_id = self._product("Red Velvet Cake", "OUT_OF_STOCK")
        self._set_category(self.product_id, self.category)
        self.product_name = self._product_name()
        self.addCleanup(self._restore_settings)
        self._saved_config = self._config()
        self._set_staff(self.staff)

    # ---- fixtures
    @staticmethod
    def _reset_tenant(cursor):
        for sql in ("delete from public.stockout_notices where tenant_id = %s",
                    "delete from public.stockout_asks where tenant_id = %s",
                    "delete from public.stockout_settings where tenant_id = %s"):
            cursor.execute(sql, (TENANT_TWO_ID,))
        AutomationDatabaseCase._reset_tenant(cursor)

    def _cleanup(self):
        with as_superuser() as cursor:
            cursor.execute("delete from public.restock_subscriptions where customer_id = any(%s::uuid[])",
                           (self.extra_customers,))
        super()._cleanup()
        with as_superuser() as cursor:
            for customer_id in self.extra_customers:
                cursor.execute("delete from public.messages where conversation_id in "
                               "(select id from public.conversations where customer_id = %s)",
                               (customer_id,))
                cursor.execute("delete from public.conversations where customer_id = %s",
                               (customer_id,))
                cursor.execute("delete from public.customers where id = %s", (customer_id,))

    def _product(self, name, availability, category=None):
        with as_superuser() as cursor:
            label = "".join(chr(97 + int(d)) for d in self.suffix[:6]).title()
            cursor.execute("insert into public.products (tenant_id, name) values (%s, %s) "
                           "returning id", (TENANT_TWO_ID, f"{label} {name}"))
            product_id = str(cursor.fetchone()[0])
            cursor.execute(
                "insert into public.product_variants (tenant_id, product_id, code, sku, name, "
                "price, availability) values (%s, %s, %s, %s, 'Standard', 2500, %s)",
                (TENANT_TWO_ID, product_id, "V" + uuid.uuid4().hex[:8],
                 "SKU" + uuid.uuid4().hex[:8], availability))
        self.products.append(product_id)
        return product_id

    def _set_category(self, product_id, category):
        with as_superuser() as cursor:
            cursor.execute("update public.products set category = %s where id = %s",
                           (category, product_id))

    def _product_name(self, product_id=None):
        with as_superuser() as cursor:
            cursor.execute("select name from public.products where id = %s",
                           (product_id or self.product_id,))
            return cursor.fetchone()[0]

    def _availability(self, value, product_id=None):
        with as_superuser() as cursor:
            cursor.execute("update public.product_variants set availability = %s "
                           "where product_id = %s", (value, product_id or self.product_id))

    def _config(self):
        with as_superuser() as cursor:
            cursor.execute("select configuration from public.tenant_settings where tenant_id = %s",
                           (TENANT_TWO_ID,))
            return cursor.fetchone()[0]

    def _set_staff(self, number):
        from psycopg.types.json import Jsonb  # noqa: PLC0415

        config = dict(self._config() or {})
        inner = dict(config.get("config") or {})
        if number:
            inner["human_handover_number"] = number
        else:
            inner.pop("human_handover_number", None)
        config["config"] = inner
        with as_superuser() as cursor:
            cursor.execute("update public.tenant_settings set configuration = %s where tenant_id = %s",
                           (Jsonb(config), TENANT_TWO_ID))

    def _menu_on(self):
        from psycopg.types.json import Jsonb  # noqa: PLC0415

        config = dict(self._config() or {})
        config["menu"] = {**(config.get("menu") or {}), "enabled": True}
        with as_superuser() as cursor:
            cursor.execute("update public.tenant_settings set configuration = %s where tenant_id = %s",
                           (Jsonb(config), TENANT_TWO_ID))

    def _restore_settings(self):
        from psycopg.types.json import Jsonb  # noqa: PLC0415

        with as_superuser() as cursor:
            cursor.execute("update public.tenant_settings set configuration = %s where tenant_id = %s",
                           (Jsonb(self._saved_config), TENANT_TWO_ID))

    @staticmethod
    def _rollout():
        with as_superuser() as cursor:
            cursor.execute("select applied_at from public.stockout_rollout")
            return cursor.fetchone()[0]

    def _tenant_created(self, when):
        """Make tenant two look like it was created before / after 0076 was applied."""
        with as_superuser() as cursor:
            cursor.execute("update public.stockout_rollout set applied_at = %s", (when,))

    def _other_customer(self):
        wa_id = "1777" + uuid.uuid4().hex[:0] + str(uuid.uuid4().int)[:7]
        customer = customer_service.get_or_create_customer(
            self.settings, TENANT_TWO_ID, self.channel_id, wa_id)
        conversation = customer_service.get_or_create_conversation(
            self.settings, TENANT_TWO_ID, customer["id"], self.channel_id)
        self.extra_customers.append(str(customer["id"]))
        return customer, conversation, wa_id

    # ---- actions
    def _offer(self, text=None, customer=None, conversation=None, wa_id=None):
        return rs.maybe_offer(
            self.settings, TENANT_TWO_ID, conversation=conversation or self.conversation,
            customer=customer or self.customer, channel={"credentials_ref": None},
            channel_id=self.channel_id, phone_number_id=self.phone_number_id,
            customer_key=wa_id or self.wa_id,
            text=text or f"do you have {self._product_name()}?", dispatch=self._dispatch(),
            send_buttons=whatsapp.send_buttons)

    def _ask(self, customer=None, now=None):
        return so.on_customer_ask(
            self.settings, TENANT_TWO_ID, product={"id": self.product_id, "name": self.product_name},
            customer_id=str((customer or self.customer)["id"]),
            channel={"credentials_ref": None}, phone_number_id=self.phone_number_id,
            document=menu_service.load_document(self.settings, TENANT_TWO_ID) or {}, now=now)

    def _subscribe(self, customer=None, conversation=None, wa_id=None):
        """Offer, then the customer taps Notify me (the real RS-CONSENT handler)."""
        customer = customer or self.customer
        self.assertEqual(self._offer(customer=customer, conversation=conversation,
                                     wa_id=wa_id), "sent")
        sub_id = self._sub_for(customer)[0]
        rs.handle_tap(self.settings, TENANT_TWO_ID, customer_id=str(customer["id"]),
                      action="yes", subscription_id=sub_id,
                      evidence_message_id=f"wamid.tap{uuid.uuid4().hex[:8]}")
        return sub_id

    def _sub_for(self, customer):
        with as_superuser() as cursor:
            cursor.execute("select id, status, evidence_message_id from public.restock_subscriptions "
                           "where tenant_id = %s and customer_id = %s order by created_at desc",
                           (TENANT_TWO_ID, str(customer["id"])))
            row = cursor.fetchone()
            return (str(row[0]), row[1], row[2]) if row else None

    def _rows(self, sql, *params):
        with as_superuser() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall()

    def _interactive(self):
        return [m for m in self.sent if m.get("type") == "interactive"][-1]

    def _to_staff(self):
        return [m for m in self.sent if m.get("to") == self.staff]

    def _staff_texts(self):
        return [m["text"]["body"] for m in self._to_staff()]

    def _send_summary(self, now):
        return so.send_next(self.settings, TENANT_TWO_ID, send_text=whatsapp.send_text,
                            send_template=whatsapp.send_template, dispatch=self._dispatch(),
                            now=now)

    def _notices(self, kind=None):
        rows = self._rows("select kind, status, attempts from public.stockout_notices "
                          "where tenant_id = %s order by created_at", TENANT_TWO_ID)
        return [r for r in rows if kind is None or r[0] == kind]


class SwitchTests(OutOfStockCase):
    def test_off_for_an_existing_tenant_nothing_happens(self):
        self._tenant_created(datetime.now(UTC) + timedelta(days=1))  # tenant predates 0076
        self.assertIsNone(self._offer())
        self.assertEqual(self.sent, [])
        self.assertEqual(self._rows("select count(*) from public.stockout_asks "
                                    "where tenant_id = %s", TENANT_TWO_ID), [(0,)])
        self.assertEqual(self._rows("select count(*) from public.messaging_automations "
                                    "where tenant_id = %s", TENANT_TWO_ID), [(0,)])  # not switched on

    def test_switched_off_explicitly_nothing_happens_even_for_a_new_tenant(self):
        self._tenant_created(datetime.now(UTC) - timedelta(days=1))
        self._enable("restock", enabled=False)
        self.assertIsNone(self._offer())
        self.assertIsNone(self._ask())
        self.assertEqual(self.sent, [])
        self.assertEqual(self._notices(), [])
        self.assertEqual(self._send_summary(SIX_PM).outcome, "idle")

    def test_on_by_default_for_a_new_tenant(self):
        self._tenant_created(datetime.now(UTC) - timedelta(days=1))
        self._inbound(5)
        self.assertEqual(self._offer(), "sent")
        self.assertEqual(self._rows("select enabled from public.messaging_automations "
                                    "where tenant_id = %s and kind = 'restock'", TENANT_TWO_ID),
                         [(True,)])

    def test_the_owner_switch_and_summary_settings_are_saved_and_audited(self):
        so.save_settings(self.settings, TENANT_TWO_ID, TENANT_TWO_OWNER_USER_ID,
                         {"enabled": "1", "summary_enabled": "1", "summary_time": "19:30"})
        with as_superuser() as cursor:
            cursor.execute("select enabled from public.messaging_automations where tenant_id = %s "
                           "and kind = 'restock'", (TENANT_TWO_ID,))
            self.assertEqual(cursor.fetchone(), (True,))
        view = so.overview(self.settings, TENANT_TWO_ID)
        self.assertEqual((view["enabled"], view["summary_enabled"], view["summary_time"]),
                         (True, True, "19:30"))
        so.save_settings(self.settings, TENANT_TWO_ID, TENANT_TWO_OWNER_USER_ID, {})
        view = so.overview(self.settings, TENANT_TWO_ID)
        self.assertEqual((view["enabled"], view["summary_enabled"]), (False, False))
        self.assertIn(("restock", "settings_changed", None), self._events("restock"))
        with self.assertRaises(Exception):
            so.save_settings(self.settings, TENANT_TWO_ID, TENANT_TWO_OWNER_USER_ID,
                             {"enabled": "1", "summary_time": "25:99"})


STARTERS = "platform_admin.services.starter_templates"


class RestockTemplateSetupTests(OutOfStockCase):
    """T1069: the standard restock template is set up behind the scenes (best effort)."""

    def setUp(self):
        super().setUp()
        self.patcher = patch(f"{STARTERS}.ensure_kind",
                             return_value={"outcome": "submitted", "message": None, "assigned": False})
        self.ensure_kind = self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def _outside_window(self):
        with as_superuser() as cursor:
            cursor.execute("update public.messages set created_at = now() - interval '3 days' "
                           "where conversation_id = %s and direction = 'inbound'",
                           (self.conversation_id,))

    def _send(self, now=SIX_PM):
        return so.send_notices(self.settings, TENANT_TWO_ID, send_text=whatsapp.send_text,
                               send_template=whatsapp.send_template, dispatch=self._dispatch(),
                               now=now)

    def _switch(self, on=True):
        so.save_settings(self.settings, TENANT_TWO_ID, TENANT_TWO_OWNER_USER_ID,
                         {"enabled": "1"} if on else {})

    def test_switching_the_flow_on_sets_up_the_restock_template_once(self):
        self._switch()
        self.ensure_kind.assert_called_once()
        args = self.ensure_kind.call_args.args
        self.assertEqual((args[1], args[2], args[3]), (TENANT_TWO_ID, TENANT_TWO_OWNER_USER_ID, "restock"))
        self._switch()                      # saving again while on changes nothing
        self.ensure_kind.assert_called_once()

    def test_switching_it_off_sets_nothing_up(self):
        self._switch(on=False)
        self.ensure_kind.assert_not_called()

    def test_a_new_tenants_default_sets_it_up_once(self):
        self._tenant_created(datetime.now(UTC) - timedelta(days=1))
        self._inbound(5)
        self.assertEqual(self._offer(), "sent")
        self.ensure_kind.assert_called_once()
        self.assertEqual(self.ensure_kind.call_args.args[3], "restock")
        self._offer()
        self._ask()
        self.ensure_kind.assert_called_once()

    def test_an_existing_tenant_that_is_off_sets_nothing_up(self):
        self._tenant_created(datetime.now(UTC) + timedelta(days=1))
        self.assertIsNone(self._offer())
        self.ensure_kind.assert_not_called()

    def test_a_failing_setup_never_stops_the_switch_saving(self):
        self.ensure_kind.side_effect = RuntimeError("Meta is down")
        self._switch()
        self.assertTrue(so.overview(self.settings, TENANT_TWO_ID)["enabled"])
        self.ensure_kind.side_effect = so.ServiceError("Connect a WhatsApp number first.", 409)
        self._switch(on=False)
        self._switch()
        self.assertTrue(so.overview(self.settings, TENANT_TWO_ID)["enabled"])

    def test_a_failing_setup_never_stops_the_customer_reply_or_logs_personal_data(self):
        self._tenant_created(datetime.now(UTC) - timedelta(days=1))
        self._inbound(5)
        self.ensure_kind.side_effect = RuntimeError(f"boom {self.wa_id}")
        with self.assertLogs("platform_admin.services.stockout", level="INFO") as logs:
            self.assertEqual(self._offer(), "sent")
        self.assertNotIn(self.wa_id, "\n".join(logs.output))
        self.assertEqual(self._interactive()["interactive"]["action"]["buttons"][0]["reply"]["title"],
                         "Notify me")

    def test_setup_logs_carry_no_provider_or_validation_text(self):
        secret = "Acme Bakery +15550001111"
        cases = [{"side_effect": so.ServiceError(f"Bad name {secret}", 409)},
                 {"side_effect": None, "return_value": {"outcome": "failed", "message": secret}}]
        for case in cases:
            self.ensure_kind.side_effect = case["side_effect"]
            if "return_value" in case:
                self.ensure_kind.return_value = case["return_value"]
            with self.assertLogs("platform_admin.services.stockout", level="INFO") as logs:
                so.ensure_template(self.settings, TENANT_TWO_ID, OWNER_ID, source="switch")
            joined = "\n".join(logs.output)
            self.assertNotIn("Acme", joined)
            self.assertNotIn("5550001111", joined)
            self.assertIn(TENANT_TWO_ID, joined)

    def test_outside_the_window_with_no_template_sets_it_up_and_holds_honestly(self):
        self._enable("restock")
        self._inbound(5)
        self._subscribe()
        self._outside_window()
        so.mark_back_in_stock(self.settings, TENANT_TWO_ID, OWNER_ID, self.product_id)
        before = len(self.sent)
        counts = self._send()
        self.assertEqual((counts["sent"], counts["held"]), (0, 1))
        self.assertEqual(len(self.sent), before)                      # nothing sent
        self.ensure_kind.assert_called_once()
        self.assertEqual(self.ensure_kind.call_args.args[3], "restock")
        self.assertIn("will go out automatically", so.results_text(counts))

    def test_once_a_template_is_assigned_the_outside_window_notice_goes_with_it(self):
        self._enable("restock")
        self._inbound(5)
        self._subscribe()
        template_id = self._template("Good news {{customer_name}}: {{product_name}} is back at "
                                     "{{business_name}}.", category="UTILITY")
        self._enable("restock", template_id=template_id)
        self._outside_window()
        so.mark_back_in_stock(self.settings, TENANT_TWO_ID, OWNER_ID, self.product_id)
        before = len(self.sent)
        self.assertEqual(self._send()["sent"], 1)
        self.assertEqual(self.sent[before]["type"], "template")
        self.ensure_kind.assert_not_called()                           # nothing to set up

    def test_inside_the_window_a_notice_is_text_and_sets_nothing_up(self):
        self._enable("restock")
        self._inbound(5)
        self._subscribe()
        so.mark_back_in_stock(self.settings, TENANT_TWO_ID, OWNER_ID, self.product_id)
        before = len(self.sent)
        self.assertEqual(self._send()["sent"], 1)
        self.assertEqual(self.sent[before]["type"], "text")
        self.ensure_kind.assert_not_called()

    def test_a_template_someone_chose_is_never_replaced(self):
        chosen = self._template("Hello {{customer_name}}, {{product_name}} is back.",
                                category="UTILITY")
        self._enable("restock", template_id=chosen)
        # the real mechanism, with only the call to Meta replaced: it must leave the choice alone
        from platform_admin.services import starter_templates as st  # noqa: PLC0415

        self.patcher.stop()
        with patch.object(st.templates, "submit", return_value={}):
            so.ensure_template(self.settings, TENANT_TWO_ID, TENANT_TWO_OWNER_USER_ID)
            so.ensure_template(self.settings, TENANT_TWO_ID)
        self.assertEqual(self._rows("select template_id::text from public.messaging_automations "
                                    "where tenant_id = %s and kind = 'restock'", TENANT_TWO_ID),
                         [(chosen,)])

    def test_the_card_says_where_the_template_stands(self):
        self._enable("restock")
        info = {"available": True, "reason": None, "channel": {"id": "c"},
                "items": [{"kind": "restock", "state": "submitted", "assigned": False,
                           "automation_has_template": False}]}
        with patch(f"{STARTERS}.overview", return_value=info):
            self.assertIn("start once WhatsApp approves the message",
                          so.overview(self.settings, TENANT_TWO_ID)["template_note"])
            info["items"][0].update(state="approved", assigned=True)
            self.assertEqual(so.overview(self.settings, TENANT_TWO_ID)["template_note"],
                             so.TEMPLATE_READY)
            info["items"][0].update(state="rejected", assigned=False)
            self.assertEqual(so.overview(self.settings, TENANT_TWO_ID)["template_note"],
                             so.TEMPLATE_PROBLEM)
        with patch(f"{STARTERS}.overview", side_effect=RuntimeError("x")):
            self.assertIsNone(so.overview(self.settings, TENANT_TWO_ID)["template_note"])


class CustomerReplyTests(OutOfStockCase):
    def setUp(self):
        super().setUp()
        self._enable("restock")
        self._inbound(5)

    def test_out_of_stock_ask_gets_an_honest_reply_with_notify_me(self):
        self.assertEqual(self._offer(), "sent")
        message = self._interactive()
        self.assertEqual(message["type"], "interactive")
        body = message["interactive"]["body"]["text"]
        self.assertIn("out of stock", body)
        self.assertIn("can't say when", body)           # never a restock date
        buttons = message["interactive"]["action"]["buttons"]
        sub_id = self._sub_for(self.customer)[0]
        self.assertEqual(buttons[0]["reply"], {"id": f"restock.v1.yes.{sub_id}", "title": "Notify me"})

    def test_with_the_menu_off_the_buttons_are_exactly_notify_me_and_no_thanks(self):
        self.assertEqual(self._offer(), "sent")
        titles = [b["reply"]["title"] for b in self._interactive()["interactive"]["action"]["buttons"]]
        self.assertEqual(titles, ["Notify me", "No thanks"])

    def test_with_the_menu_on_it_offers_notify_see_similar_and_talk_to_staff(self):
        self._menu_on()
        similar = self._product("Lemon Drizzle", "IN_STOCK")
        self._set_category(similar, self.category)
        self.assertEqual(self._offer(), "sent")
        buttons = self._interactive()["interactive"]["action"]["buttons"]
        self.assertEqual([b["reply"]["title"] for b in buttons],
                         ["Notify me", "See similar", "Talk to staff"])
        self.assertTrue(buttons[1]["reply"]["id"].startswith(f"{menu_service.ACTION_PREFIX}.similar."))
        self.assertTrue(buttons[2]["reply"]["id"].startswith(f"{menu_service.ACTION_PREFIX}.staff."))

    def test_see_similar_is_left_out_when_nothing_similar_is_in_stock(self):
        self._menu_on()
        self.assertEqual(self._offer(), "sent")
        titles = [b["reply"]["title"] for b in self._interactive()["interactive"]["action"]["buttons"]]
        self.assertEqual(titles, ["Notify me", "Talk to staff"])

    def test_notify_me_records_the_subscription_with_consent_evidence(self):
        sub_id = self._subscribe()
        self.assertEqual(self._sub_for(self.customer)[1:], ("subscribed", self._sub_for(self.customer)[2]))
        self.assertTrue(self._sub_for(self.customer)[2].startswith("wamid.tap"))
        self.assertEqual(self._rows("select count(*) from public.customer_messaging_consents "
                                    "where customer_id = %s", self.customer_id), [(0,)])
        self.assertTrue(sub_id)

    def test_the_menu_option_tap_answers_honestly_and_counts_the_ask(self):
        self._menu_on()
        similar = self._product("Lemon Drizzle", "IN_STOCK")
        self._set_category(similar, self.category)
        with as_superuser() as cursor:
            cursor.execute("select id from public.product_variants where product_id = %s",
                           (self.product_id,))
            variant_id = str(cursor.fetchone()[0])
        document = menu_service.load_document(self.settings, TENANT_TWO_ID)
        ctx = menu_service.MenuContext(
            settings=self.settings, tenant_id=TENANT_TWO_ID, wa_id=self.wa_id, document=document,
            channel={"channel_id": self.channel_id, "credentials_ref": None},
            phone_number_id=self.phone_number_id, customer=self.customer,
            conversation=self.conversation, message_id="wamid.in-menu")
        reply = menu_service.handle_action(ctx, menu_service.make_action("opt", variant_id))
        self.assertIn("out of stock", reply.text)
        self.assertEqual([b["title"] for b in reply.buttons],
                         ["Notify me", "See similar", "Talk to staff"])
        sub_id = self._sub_for(self.customer)[0]
        self.assertEqual(reply.buttons[0]["id"], f"restock.v1.yes.{sub_id}")
        self.assertEqual(len(self._staff_texts()), 1)                 # the team was told
        # "See similar" lists the in-stock product of the same category.
        similar_reply = menu_service.handle_action(ctx, reply.buttons[1]["id"])
        self.assertEqual(similar_reply.kind, "list")
        self.assertIn(self._product_name(similar), similar_reply.text)
        titles = [row["title"] for row in similar_reply.sections[0]["rows"]]
        self.assertEqual(titles, [self._product_name(similar)])

    def test_the_menu_is_unchanged_while_the_switch_is_off(self):
        self._enable("restock", enabled=False)
        self._menu_on()
        with as_superuser() as cursor:
            cursor.execute("select id from public.product_variants where product_id = %s",
                           (self.product_id,))
            variant_id = str(cursor.fetchone()[0])
        ctx = menu_service.MenuContext(
            settings=self.settings, tenant_id=TENANT_TWO_ID, wa_id=self.wa_id,
            document=menu_service.load_document(self.settings, TENANT_TWO_ID),
            channel={"channel_id": self.channel_id, "credentials_ref": None},
            phone_number_id=self.phone_number_id, customer=self.customer,
            conversation=self.conversation, message_id="wamid.in-menu")
        reply = menu_service.handle_action(ctx, menu_service.make_action("opt", variant_id))
        self.assertIn("Sorry, this option is out of stock right now", reply.text)
        self.assertEqual(self.sent, [])
        self.assertEqual(self._rows("select count(*) from public.stockout_asks"), [(0,)])

    def test_an_opted_out_customer_is_not_offered_a_notice(self):
        self._consent("MARKETING", "opted_out")
        self.assertIsNone(self._offer())                      # unchanged: nothing sent
        self.assertEqual(self._rows("select count(*) from public.restock_subscriptions "
                                    "where tenant_id = %s", TENANT_TWO_ID), [(0,)])
        self.assertEqual(len(self._staff_texts()), 1)         # the team still hears about the ask


class TeamAlertTests(OutOfStockCase):
    def setUp(self):
        super().setUp()
        self._enable("restock")
        self._inbound(5)

    def test_first_ask_of_the_day_alerts_the_team_once_per_product(self):
        self.assertEqual(self._offer(), "sent")
        texts = self._staff_texts()
        self.assertEqual(len(texts), 1)
        self.assertEqual(
            texts[0], f"Out of stock and asked for: {self.product_name} - 1 customer waiting so far "
            f"today. Update stock: https://dash.example.test/t/{TENANT_TWO_ID}/back-in-stock")
        # Never a customer number or the customer's words.
        self.assertNotIn(self.wa_id, texts[0])
        self.assertNotIn("do you have", texts[0])
        # More asks the same day only raise the count: no extra alert.
        other, conversation, wa_id = self._other_customer()
        self._inbound_for(conversation)
        self._offer(customer=other, conversation=conversation, wa_id=wa_id)
        self._ask()
        self.assertEqual(len(self._staff_texts()), 1)
        self.assertEqual(self._rows("select count(distinct customer_id) from public.stockout_asks "
                                    "where tenant_id = %s and product_id = %s", TENANT_TWO_ID,
                                    self.product_id), [(2,)])
        # A different product the same day is its own first ask.
        second = self._product("Black Forest", "OUT_OF_STOCK")
        self._offer(text=f"{self._product_name(second)} please?")
        self.assertEqual(len(self._staff_texts()), 2)
        self.assertIn(self._product_name(second), self._staff_texts()[1])

    def _inbound_for(self, conversation):
        with as_superuser() as cursor:
            cursor.execute(
                "insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                "sender_type, provider_message_id, message_type, body_text, payload) values "
                "(%s, %s, %s, 'inbound', 'customer', %s, 'text', 'hello', '{}'::jsonb)",
                (TENANT_TWO_ID, self.channel_id, str(conversation["id"]),
                 f"wamid.in{uuid.uuid4().hex[:10]}"))

    def test_the_next_day_alerts_again(self):
        self.assertIsNotNone(self._ask(now=SIX_PM))
        self.assertEqual(len(self._staff_texts()), 1)
        self._ask(now=SIX_PM + timedelta(hours=1))
        self.assertEqual(len(self._staff_texts()), 1)
        self.assertEqual(self._ask(now=NEXT_DAY).first_today, True)
        self.assertEqual(len(self._staff_texts()), 2)

    def test_the_count_in_the_alert_is_the_customers_waiting_so_far(self):
        self._ask()
        other, _, _ = self._other_customer()
        ask = self._ask(customer=other)
        self.assertEqual((ask.first_today, ask.count), (False, 2))

    def test_a_failed_alert_is_recorded_and_not_retried_for_the_same_product_and_day(self):
        self.meta_error = RuntimeError("down")
        ask = self._ask()
        self.assertEqual((ask.first_today, ask.alerted), (True, False))
        self.assertEqual(self._notices("alert")[0][1], "failed")
        self.meta_error = None
        self._ask()
        self.assertEqual(self._staff_texts(), [])

    def test_no_staff_contact_means_a_skipped_alert_and_the_customer_is_unaffected(self):
        self._set_staff(None)
        ask = self._ask()
        self.assertFalse(ask.alerted)
        self.assertEqual(self._notices("alert")[0][1], "skipped")
        self.assertEqual(self.sent, [])

    def test_the_flow_is_isolated_per_tenant(self):
        self._ask()
        other_tenant = self._rows("select count(*) from public.stockout_asks "
                                  "where tenant_id <> %s", TENANT_TWO_ID)
        self.assertEqual(other_tenant, [(0,)])


class EveningSummaryTests(OutOfStockCase):
    def setUp(self):
        super().setUp()
        self._enable("restock")
        self._inbound(5)
        # The asks (and their live alerts) happen before the summary is due.
        self._ask(now=BEFORE_SIX)
        other, _, _ = self._other_customer()
        self._ask(customer=other, now=BEFORE_SIX)
        self.second = self._product("Black Forest", "OUT_OF_STOCK")
        so.on_customer_ask(self.settings, TENANT_TWO_ID,
                           product={"id": self.second, "name": self._product_name(self.second)},
                           customer_id=self.customer_id, channel={"credentials_ref": None},
                           phone_number_id=self.phone_number_id,
                           document=menu_service.load_document(self.settings, TENANT_TWO_ID) or {},
                           now=BEFORE_SIX)
        self.alerts = len(self._staff_texts())

    def test_nothing_is_sent_before_the_set_time(self):
        result = self._send_summary(BEFORE_SIX)
        self.assertEqual((result.outcome, result.reason), ("idle", "not_yet"))
        self.assertEqual(len(self._staff_texts()), self.alerts)

    def test_at_the_set_time_one_summary_goes_out_and_only_once(self):
        result = self._send_summary(SIX_PM)
        self.assertEqual(result.outcome, "sent")
        text = self._staff_texts()[-1]
        self.assertTrue(text.startswith("Today customers asked for these out-of-stock items: "))
        self.assertIn(f"{self.product_name} (2 waiting)", text)
        self.assertIn(f"{self._product_name(self.second)} (1 waiting)", text)
        self.assertIn(f"Mark what's back in stock: https://dash.example.test/t/{TENANT_TWO_ID}/back-in-stock",
                      text)
        self.assertNotIn(self.wa_id, text)
        for later in (SIX_PM, SIX_PM + timedelta(minutes=5), SIX_PM + timedelta(hours=3)):
            self.assertEqual(self._send_summary(later).outcome, "idle")
        self.assertEqual(len(self._staff_texts()), self.alerts + 1)
        self.assertEqual(self._notices("summary"), [("summary", "sent", 1)])

    def test_nothing_asked_that_day_means_no_message(self):
        result = self._send_summary(NEXT_DAY + timedelta(hours=7))   # 3 Dec 19:00 Nairobi
        self.assertEqual((result.outcome, result.reason), ("idle", "nothing_asked"))
        self.assertEqual(len(self._staff_texts()), self.alerts)
        self.assertEqual(self._notices("summary"), [])

    def test_the_summary_can_be_switched_off_or_moved(self):
        so.save_settings(self.settings, TENANT_TWO_ID, OWNER_ID,
                         {"enabled": "1", "summary_time": "20:00", "summary_enabled": "1"})
        self.assertEqual(self._send_summary(SIX_PM).reason, "not_yet")
        self.assertEqual(self._send_summary(SIX_PM + timedelta(hours=2)).outcome, "sent")

    def test_summary_switched_off_sends_nothing(self):
        so.save_settings(self.settings, TENANT_TWO_ID, OWNER_ID,
                         {"enabled": "1", "summary_time": "18:00"})
        self.assertEqual(self._send_summary(SIX_PM).reason, "summary_off")
        self.assertEqual(len(self._staff_texts()), self.alerts)

    def test_a_failed_summary_is_retried_but_never_more_than_three_times(self):
        self.meta_error = RuntimeError("down")
        for attempt in (1, 2, 3):
            self.assertEqual(self._send_summary(SIX_PM).outcome, "failed")
            self.assertEqual(self._notices("summary"), [("summary", "failed", attempt)])
        self.assertEqual(self._send_summary(SIX_PM).outcome, "idle")
        self.meta_error = None
        self.assertEqual(self._send_summary(SIX_PM).outcome, "idle")   # gave up for the day

    def test_a_failed_summary_that_recovers_is_sent_once(self):
        self.meta_error = RuntimeError("down")
        self.assertEqual(self._send_summary(SIX_PM).outcome, "failed")
        self.meta_error = None
        self.assertEqual(self._send_summary(SIX_PM).outcome, "sent")
        self.assertEqual(self._send_summary(SIX_PM).outcome, "idle")
        self.assertEqual(self._notices("summary"), [("summary", "sent", 2)])

    def test_the_pump_runs_the_summary_for_a_tenant_with_nothing_else_due(self):
        due = automation_pump.stockout_due_tenants(self.settings)
        # The asks are older than "now" in the test clock only through created_at: they were just
        # made, so this tenant is listed until its summary settles.
        self.assertIn(TENANT_TWO_ID, due)

    def test_plan_gating_a_starter_tenant_gets_no_alert_and_no_summary(self):
        self._plan_fixture_setup()
        self.enforce()
        self.set_plan("starter", TENANT_TWO_ID)
        alerts = len(self._staff_texts())
        self.assertIsNone(self._ask(now=NEXT_DAY))
        self.assertEqual(len(self._staff_texts()), alerts)
        self.assertEqual(self._send_summary(SIX_PM).outcome, "idle")
        self.assertEqual(len(self._staff_texts()), alerts)
        self.assertEqual(self._notices("summary"), [])
        self.set_plan("growth", TENANT_TWO_ID)
        self.assertEqual(self._send_summary(SIX_PM).outcome, "sent")


OWNER_ID = TENANT_TWO_OWNER_USER_ID


class BackInStockTests(OutOfStockCase):
    def setUp(self):
        super().setUp()
        self._enable("restock")
        self._inbound(5)
        self.app = create_app(self.settings, bot_provider=Mock())
        self.client = self.app.test_client()
        patcher = patch("platform_admin.authz.tenant_membership.membership_for",
                        side_effect=lambda user, tenant, url=None:
                        {"role": "owner"} if (user, tenant) == (OWNER_ID, TENANT_TWO_ID) else None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.base = f"/t/{TENANT_TWO_ID}"

    def _login(self):
        with self.client.session_transaction() as session:
            session.update(t_user_id=OWNER_ID, t_email="owner@localhost",
                           t_exp=time_module.time() + 600, csrf_token=CSRF)

    def _post(self, path, **form):
        return self.client.post(f"{self.base}{path}", data={"csrf_token": CSRF, **form})

    def _send(self, now=SIX_PM):
        return so.send_notices(self.settings, TENANT_TWO_ID, send_text=whatsapp.send_text,
                               send_template=whatsapp.send_template, dispatch=self._dispatch(),
                               now=now)

    def _customer_texts(self, wa_id):
        return [m for m in self.sent if m.get("to") == wa_id]

    def test_the_page_needs_a_sign_in_and_the_link_never_signs_anyone_in(self):
        response = self.client.get(f"{self.base}/back-in-stock")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])
        for path in ("/back-in-stock/send", f"/back-in-stock/{self.product_id}"):
            posted = self.client.post(f"{self.base}{path}", data={"csrf_token": CSRF})
            self.assertIn(posted.status_code, (302, 400, 401, 403))
        self.assertEqual(self._rows("select availability from public.product_variants "
                                    "where product_id = %s", self.product_id), [("OUT_OF_STOCK",)])
        self.assertEqual(self.client.get(f"{self.base}/back-in-stock?token=abc&u={OWNER_ID}")
                         .status_code, 302)

    def test_the_page_lists_out_of_stock_items_with_waiting_customers(self):
        self._subscribe()
        self._login()
        response = self.client.get(f"{self.base}/back-in-stock")
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.product_name, html)
        self.assertIn("1 waiting for a message", html)
        self.assertIn("Back in stock</button>", html)

    def test_back_in_stock_sets_availability_like_the_catalogue_editor(self):
        self._subscribe()
        self._login()
        response = self._post(f"/back-in-stock/{self.product_id}")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._rows("select availability from public.product_variants "
                                    "where product_id = %s", self.product_id), [("IN_STOCK",)])
        self.assertIn(("restock", "back_in_stock", None), self._events("restock"))
        html = self.client.get(f"{self.base}/back-in-stock").get_data(as_text=True)
        self.assertIn("Send notices (1 customer)", html)
        # Marking again changes nothing and says so.
        self._post(f"/back-in-stock/{self.product_id}")
        self.assertEqual(self._rows("select count(*) from public.automation_events "
                                    "where tenant_id = %s and event = 'back_in_stock'",
                                    TENANT_TWO_ID), [(1,)])

    def test_another_tenants_product_cannot_be_marked(self):
        self._login()
        with as_superuser() as cursor:
            cursor.execute("select id from public.products where tenant_id <> %s limit 1",
                           (TENANT_TWO_ID,))
            foreign = cursor.fetchone()
        if foreign is None:
            self.skipTest("no product on another tenant")
        before = self._rows("select availability from public.product_variants where product_id = %s",
                            str(foreign[0]))
        self._post(f"/back-in-stock/{foreign[0]}")
        self.assertEqual(self._rows("select availability from public.product_variants "
                                    "where product_id = %s", str(foreign[0])), before)

    def test_send_notices_inside_the_window_sends_free_text_once(self):
        self._subscribe()
        so.mark_back_in_stock(self.settings, TENANT_TWO_ID, OWNER_ID, self.product_id)
        before = len(self.sent)
        counts = self._send()
        self.assertEqual(counts, {"sent": 1, "unreachable": 0, "held": 0})
        self.assertEqual(self.sent[before]["type"], "text")
        self.assertIn("available again", self.sent[before]["text"]["body"])
        self.assertEqual(so.results_text(counts), "Sent to 1.")
        self.assertEqual(self._send(), {"sent": 0, "unreachable": 0, "held": 0})   # once only
        self.assertEqual(len(self.sent), before + 1)

    def test_send_notices_outside_the_window_uses_the_assigned_template(self):
        self._subscribe()
        template_id = self._template("Good news {{customer_name}}: {{product_name}} is back at "
                                     "{{business_name}}.", category="UTILITY")
        self._enable("restock", template_id=template_id)
        with as_superuser() as cursor:
            cursor.execute("update public.messages set created_at = now() - interval '3 days' "
                           "where conversation_id = %s and direction = 'inbound'",
                           (self.conversation_id,))
        so.mark_back_in_stock(self.settings, TENANT_TWO_ID, OWNER_ID, self.product_id)
        before = len(self.sent)
        counts = self._send()
        self.assertEqual(counts["sent"], 1)
        self.assertEqual(self.sent[before]["type"], "template")

    def test_outside_the_window_without_a_template_nothing_is_sent_and_it_is_said(self):
        self._subscribe()
        with as_superuser() as cursor:
            cursor.execute("update public.messages set created_at = now() - interval '3 days' "
                           "where conversation_id = %s and direction = 'inbound'",
                           (self.conversation_id,))
        so.mark_back_in_stock(self.settings, TENANT_TWO_ID, OWNER_ID, self.product_id)
        before = len(self.sent)
        counts = self._send()
        self.assertEqual((counts["sent"], counts["held"]), (0, 1))
        self.assertEqual(len(self.sent), before)
        self.assertIn("will go out automatically", so.results_text(counts))

    def test_an_opted_out_customer_is_never_messaged_and_others_still_are(self):
        other, conversation, wa_id = self._other_customer()
        with as_superuser() as cursor:
            cursor.execute(
                "insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                "sender_type, provider_message_id, message_type, body_text, payload) values "
                "(%s, %s, %s, 'inbound', 'customer', %s, 'text', 'hi', '{}'::jsonb)",
                (TENANT_TWO_ID, self.channel_id, str(conversation["id"]),
                 f"wamid.in{uuid.uuid4().hex[:10]}"))
        self._subscribe()
        self._subscribe(customer=other, conversation=conversation, wa_id=wa_id)
        self._consent("MARKETING", "opted_out")              # the first customer says STOP
        so.mark_back_in_stock(self.settings, TENANT_TWO_ID, OWNER_ID, self.product_id)
        before = len(self.sent)
        counts = self._send()
        self.assertEqual(counts["sent"], 1)
        self.assertEqual(self._customer_texts(self.wa_id)[-1].get("type"), "interactive")  # the confirmation only
        self.assertEqual(self.sent[before]["to"], wa_id)
        self.assertEqual(self._sub_for(self.customer)[1], "cancelled")

    def test_the_send_button_sends_and_reports_plain_results(self):
        self._subscribe()
        so.mark_back_in_stock(self.settings, TENANT_TWO_ID, OWNER_ID, self.product_id)
        self._login()
        # The route uses the real clock; pin quiet hours off so the result does not depend on
        # the time of day the suite runs at (CI hit the tenant's quiet hours and held the notice).
        with patch.object(automation_pump, "enabled", return_value=True), \
                patch.object(rs.broadcasts, "in_quiet_hours", return_value=False):
            response = self._post("/back-in-stock/send")
        self.assertEqual(response.status_code, 302)
        with self.client.session_transaction() as session:
            flashes = [m for _, m in session.get("_flashes", [])]
        self.assertIn("Sent to 1.", flashes)
        self.assertEqual(self._sub_for(self.customer)[1], "notified")

    def test_switch_off_means_the_page_still_opens_but_nothing_is_offered(self):
        self._enable("restock", enabled=False)
        self._login()
        html = self.client.get(f"{self.base}/back-in-stock").get_data(as_text=True)
        self.assertIn("switched off", html)

    def test_plan_gating_a_starter_tenant_sees_the_upgrade_screen(self):
        self._plan_fixture_setup()
        self.enforce()
        self.set_plan("starter", TENANT_TWO_ID)
        self._login()
        response = self.client.get(f"{self.base}/back-in-stock")
        self.assertIn('data-plan-upgrade="automations"', response.get_data(as_text=True))

    def test_viewing_the_pages_writes_nothing_even_for_a_new_tenant(self):
        self._tenant_created(datetime.now(UTC) - timedelta(days=1))
        with as_superuser() as cursor:
            cursor.execute("delete from public.messaging_automations where tenant_id = %s",
                           (TENANT_TWO_ID,))
        self._login()
        catalogue = self.client.get(f"{self.base}/catalogue").get_data(as_text=True)
        self.assertIn("checked", catalogue.split('name="enabled"')[1].split(">")[0])  # shown ON
        self.assertEqual(self.client.get(f"{self.base}/back-in-stock").status_code, 200)
        self.assertEqual(self._rows("select count(*) from public.messaging_automations "
                                    "where tenant_id = %s", TENANT_TWO_ID), [(0,)])
        self.assertEqual(self._events(), [])

    def test_the_catalogue_page_has_the_switch(self):
        self._login()
        html = self.client.get(f"{self.base}/catalogue").get_data(as_text=True)
        self.assertIn("When something is out of stock", html)
        self.assertIn("summary_time", html)
        response = self._post("/catalogue/out-of-stock", enabled="1", summary_enabled="1",
                              summary_time="18:30")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(so.overview(self.settings, TENANT_TWO_ID)["summary_time"], "18:30")


class MigrationTests(OutOfStockCase):
    def setUp(self):
        super().setUp()
        self._enable("restock")

    def test_the_new_tables_enforce_tenant_isolation(self):
        self._ask()
        self.assertEqual(self._rows("select count(*) from public.stockout_asks where tenant_id = %s",
                                    TENANT_TWO_ID), [(1,)])
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415
        from tests.saas_test_support import TENANT_ONE_ID  # noqa: PLC0415

        with tenant_transaction(TENANT_ONE_ID, self.settings.app_database_url) as cursor:
            for table in ("stockout_asks", "stockout_notices", "stockout_settings"):
                cursor.execute(f"select count(*) from public.{table}")
                self.assertEqual(cursor.fetchone()[0], 0, table)

    def test_one_ask_per_customer_product_and_day(self):
        self._ask()
        self._ask()
        self.assertEqual(self._rows("select count(*) from public.stockout_asks where tenant_id = %s",
                                    TENANT_TWO_ID), [(1,)])


if __name__ == "__main__":
    unittest.main()
