"""T1057: Hot lead alert: one staff alert when a lead turns Hot, with a one-tap "Take over".

Part 1 needs no database (wording, masking, the button id, the reply-path guard). Part 2 runs on real
PostgreSQL (skipped without a test database; CI never skips): the transitions that queue ONE alert, the
cases that never alert, the sender, the Take over tap and the dashboard checkbox / chip.

Every name and number is fictional and built at runtime. No real send happens: the WhatsApp send
functions are replaced by recorders.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from saas import lead_qualification as lq
from saas import plans
from platform_admin.services import hot_lead_takeover, lead_alerts

try:
    from .saas_test_support import (
        TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_TWO_ID, app_backend_test_url,
        configured_test_database_url,
    )
except ImportError:  # pragma: no cover - run as a script
    from saas_test_support import (  # type: ignore[no-redef]
        TENANT_ONE_ID, TENANT_ONE_OWNER_USER_ID, TENANT_TWO_ID, app_backend_test_url,
        configured_test_database_url,
    )

ROOT = Path(__file__).resolve().parent.parent
T1, T2 = TENANT_ONE_ID, TENANT_TWO_ID
CH1 = "c0000000-0000-4000-8000-000000000001"
TAG = "t1057-fixture"
WA = "".join(("254", "70", "00", "057"))  # fictional digits, built at runtime
STAFF = "".join(("254", "71", "11", "5701"))  # fictional staff number (digits only)
OTHER = "".join(("254", "72", "22", "5702"))
CONV = "9d4c1a52-3f2e-4b57-8a10-0b7d2c9e4a11"


# ===========================================================================================
class WordingTests(unittest.TestCase):
    def test_the_message_is_short_plain_and_has_the_link(self):
        text = lead_alerts.alert_text(
            "Wanjiru A", WA + "1234567",
            ["asked about the price (+20)", "needed_by in 2 days (+20)", "gave a quantity or budget (+15)",
             "quotation sent (+15)"], "wedding cake", "https://app.example.test/t/x/inbox/y")
        self.assertEqual(
            text, "Hot lead: Wanjiru A - asked the price; needs it this week; gave a quantity or budget - "
                  "interested in: wedding cake. Open: https://app.example.test/t/x/inbox/y")

    def test_at_most_three_reasons_and_no_need_means_no_interested_in(self):
        text = lead_alerts.alert_text("Ann", None, ["asked about the price (+20)", "quotation sent (+15)",
                                                    "replied within 1 hour of our last message (+10)",
                                                    "gave a quantity or budget (+15)"], None, None)
        self.assertEqual(text, "Hot lead: Ann - asked the price; has your quotation; replied quickly")

    def test_a_customer_without_a_name_is_shown_masked_never_in_full(self):
        number = WA + "1234567"
        text = lead_alerts.alert_text(None, number, ["asked about the price (+20)"], None, None)
        self.assertNotIn(number, text)
        self.assertIn(number[:4] + "****" + number[-3:], text)

    def test_a_phone_number_used_as_a_name_is_masked_too(self):
        number = WA + "7654321"
        text = lead_alerts.alert_text(f"Call {number} now", number, [], f"cake for {number}", None)
        self.assertNotIn(number, text)
        self.assertNotRegex(text, r"\d{9}")

    def test_the_button_id_round_trips_and_other_ids_are_not_ours(self):
        self.assertEqual(hot_lead_takeover.parse_button(hot_lead_takeover.button_id(CONV)), CONV)
        for other in ("hotlead.takeover.", "hotlead.takeover.not-a-uuid", "menu.main", "", None,
                      "x" + hot_lead_takeover.button_id(CONV)):
            self.assertIsNone(hot_lead_takeover.parse_button(other))
        self.assertLessEqual(len(hot_lead_takeover.button_id(CONV)), 256)
        self.assertLessEqual(len(hot_lead_takeover.BUTTON_TITLE), 20)

    def test_only_a_configured_staff_number_may_take_over(self):
        document = {"configuration": {"config": {"human_handover_number": "+" + STAFF}},
                    "business_rules": {"escalation": {"whatsapp": "0" + OTHER[-9:]}}}
        self.assertTrue(hot_lead_takeover.is_staff_sender(document, STAFF))
        self.assertTrue(hot_lead_takeover.is_staff_sender(document, OTHER))  # same last nine digits
        self.assertFalse(hot_lead_takeover.is_staff_sender(document, WA + "9999999"))
        self.assertFalse(hot_lead_takeover.is_staff_sender({}, STAFF))
        self.assertFalse(hot_lead_takeover.is_staff_sender(document, ""))
        self.assertFalse(hot_lead_takeover.is_staff_sender(document, "12345"))

    def test_the_setting_is_off_unless_exactly_true(self):
        self.assertFalse(lq.hot_alerts_enabled(None))
        self.assertFalse(lq.hot_alerts_enabled({}))
        self.assertFalse(lq.hot_alerts_enabled({"lead_alerts": {}}))
        self.assertFalse(lq.hot_alerts_enabled({"lead_alerts": {"hot_enabled": "true"}}))
        self.assertTrue(lq.hot_alerts_enabled({"lead_alerts": {"hot_enabled": True}}))

    def test_levels_and_thresholds_are_unchanged(self):
        self.assertEqual((lq.HOT_AT, lq.WARM_AT, lq.TEMPERATURES), (60, 30, ("hot", "warm", "cold")))
        self.assertEqual([lq.temperature_for(s) for s in (0, 29, 30, 59, 60, 100)],
                         ["cold", "cold", "warm", "warm", "hot", "hot"])

    def test_the_takeover_module_has_no_lead_code(self):
        text = (ROOT / "platform_admin/services/hot_lead_takeover.py").read_text(encoding="utf-8")
        self.assertNotRegex(text, r"(?m)^\s*(from|import)\b[^\n]*(lead_qualification|lead_alerts|lead_profiles)|^from saas import",
                            "the reply path may use the Take over handler; it must not reach lead code")

    def test_the_reply_path_does_not_reach_lead_code(self):
        for rel in ("platform_admin/routes/__init__.py", "saas/bot.py", "platform_admin/services/whatsapp.py"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            for word in ("lead_qualification", "lead_profiles"):
                self.assertNotIn(word, text, f"{rel} mentions {word}")
            self.assertNotRegex(text, r"(import|from)[^\n]*\blead_alerts\b", f"{rel} imports the alert sender")


# ===========================================================================================
@unittest.skipUnless(configured_test_database_url() and app_backend_test_url(),
                     "needs SAAS_TEST_DATABASE_URL")
class HotLeadAlertDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg  # noqa: PLC0415
        from platform_admin.app import create_app  # noqa: PLC0415
        from platform_admin.config import Settings  # noqa: PLC0415

        cls.admin_url, cls.url = configured_test_database_url(), app_backend_test_url()
        cls.settings = Settings(secret_key="s" * 40, cookie_secure=False, whatsapp_send_enabled=True,
                                whatsapp_app_secret="app-secret", app_database_url=cls.url,
                                public_url="https://app.example.test", startup_database_checks=False)
        cls.app = create_app(cls.settings)
        cls.app.config["PROPAGATE_EXCEPTIONS"] = False
        cls.admin = psycopg.connect(cls.admin_url, autocommit=True)
        with cls.admin.cursor() as cur:
            cur.execute("select to_regclass('public.lead_profiles')")
            if cur.fetchone()[0] is None:
                raise unittest.SkipTest("migration 0068 is not applied to the test database")
        cls.made = {"customers": [], "conversations": []}

    @classmethod
    def tearDownClass(cls):
        cls._cleanup()
        cls.admin.close()

    @classmethod
    def _cleanup(cls):
        with cls.admin.cursor() as cur:
            for customer in cls.made["customers"]:
                cur.execute("delete from public.lead_profiles where customer_id = %s", (customer,))
                cur.execute("delete from public.customer_messaging_consents where customer_id = %s", (customer,))
                cur.execute("delete from public.handover_requests where customer_id = %s", (customer,))
            for conv in cls.made["conversations"]:
                cur.execute("delete from public.conversation_control_events where conversation_id = %s", (conv,))
                cur.execute("delete from public.messages where conversation_id = %s", (conv,))
                cur.execute("delete from public.conversations where id = %s", (conv,))
            for customer in cls.made["customers"]:
                cur.execute("delete from public.customers where id = %s", (customer,))
            cur.execute("delete from public.whatsapp_webhook_events where message_id like %s", (f"wamid.{TAG}%",))
            cur.execute("update public.tenant_settings set configuration = jsonb_set("
                        "configuration - 'lead_alerts' - 'lead_qualification', '{config}', "
                        "coalesce(configuration -> 'config', '{}'::jsonb) - 'human_handover_number', true), "
                        "business_rules = business_rules - 'escalation' where tenant_id = any(%s::uuid[])",
                        ([T1, T2],))
        cls.made = {"customers": [], "conversations": []}

    def setUp(self):
        self._env = patch.dict(os.environ, {lq.ENV_FLAG: "1", "PLAN_ENFORCEMENT": ""})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.addCleanup(self._after)
        lq.clear_ui_cache()
        lq.reset_probe()
        plans.clear_cache()
        self.buttons, self.texts = [], []
        # T1071: by default the staff phone's 24-hour window is open (tests that need it closed patch it).
        window = patch("platform_admin.services.lead_alerts.staff_alerts.staff_window_open", return_value=True)
        window.start()
        self.addCleanup(window.stop)
        self.channel = {"phone_number_id": "phone-test-1057", "credentials_ref": "ref-1057",
                        "status": "active", "id": CH1}
        for target, kind in (("platform_admin.services.whatsapp.send_buttons", "buttons"),
                             ("platform_admin.services.whatsapp.send_text", "text")):
            patcher = patch(target, side_effect=self._recorder(kind))
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("platform_admin.services.handover._active_channel", lambda s, t: self.channel)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _recorder(self, kind):
        def record(settings, **kw):
            (self.buttons if kind == "buttons" else self.texts).append(kw)
            return f"wamid.sent-{uuid.uuid4()}"
        return record

    def _after(self):
        type(self)._cleanup()
        lq.clear_ui_cache()
        plans.clear_cache()
        self.sql("update public.subscriptions set plan_id = (select id from public.plans where code = 'starter') "
                 "where tenant_id = any(%s::uuid[])", ([T1, T2],))

    # ---------------------------------------------------------------- fixtures
    def sql(self, query, params=()):
        with self.admin.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchall() if cur.description else None

    def configure(self, *, enabled=True, staff=STAFF, escalation=None):
        self.sql("update public.tenant_settings set configuration = configuration || "
                 "jsonb_build_object('lead_alerts', jsonb_build_object('hot_enabled', %s::boolean)) "
                 "where tenant_id = %s", (enabled, T1))
        if staff:
            self.sql("update public.tenant_settings set configuration = jsonb_set(configuration, '{config}', "
                     "coalesce(configuration -> 'config', '{}'::jsonb) || jsonb_build_object("
                     "'human_handover_number', %s::text), true) where tenant_id = %s", ("+" + staff, T1))
        else:
            self.sql("update public.tenant_settings set configuration = jsonb_set(configuration, '{config}', "
                     "coalesce(configuration -> 'config', '{}'::jsonb) - 'human_handover_number', true), "
                     "business_rules = business_rules - 'escalation' where tenant_id = %s", (T1,))
        lq.clear_ui_cache()

    def customer(self, name="Fictional Lead", messages=None):
        wa_id = f"{WA}{uuid.uuid4().int % 10**7:07d}"
        cid = self.sql("insert into customers (tenant_id, wa_id, name) values (%s, %s, %s) returning id",
                       (T1, wa_id, f"{name} {TAG}"))[0][0]
        conv = self.sql("insert into conversations (tenant_id, customer_id, channel_id, last_message_at) "
                        "values (%s, %s, %s, now()) returning id", (T1, cid, CH1))[0][0]
        type(self).made["customers"].append(cid)
        type(self).made["conversations"].append(conv)
        ids = [self.message(conv, d, t, m) for d, t, m in (messages if messages is not None else
                                                           [("outbound", "Welcome! How can we help?", 55),
                                                            ("inbound", "Hello there", 50)])]
        return {"id": str(cid), "conv": str(conv), "wa_id": wa_id, "name": f"{name} {TAG}", "msgs": ids}

    def message(self, conv, direction, text, minutes_ago):
        sender = "customer" if direction == "inbound" else "assistant"
        return str(self.sql(
            "insert into messages (tenant_id, channel_id, conversation_id, direction, sender_type, "
            "provider_message_id, message_type, body_text, received_at, created_at) values "
            "(%s,%s,%s,%s,%s,%s,'text',%s, now() - make_interval(mins => %s), now() - make_interval(mins => %s)) "
            "returning id", (T1, CH1, conv, direction, sender, f"wamid.{TAG}-{uuid.uuid4()}", text,
                             minutes_ago, minutes_ago))[0][0])

    def rescore(self, c, **kw):
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        with tenant_transaction(T1, self.url) as cursor:
            return lq.rescore_customer(cursor, c["id"], **kw)

    def profile(self, c):
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        with tenant_transaction(T1, self.url) as cursor:
            return lq.get_profile(cursor, c["id"])

    def marker(self, c):
        return lq.hot_alert_of(self.profile(c)["facts"])

    def make_hot(self, c):
        """Turn a stored-cold lead Hot: a price question, a quantity and a date soon (>= 60)."""
        self.message(c["conv"], "inbound", "How much for 40 cupcakes? I need them by Friday", 40)
        due = (datetime.now(lq._zone(lq.DEFAULT_ZONE)) + timedelta(days=2)).date().isoformat()
        facts = {"need": {"value": "cupcakes", "quote": "40 cupcakes", "message_id": c["msgs"][1]},
                 "quantity_or_budget": {"value": "40", "quote": "40 cupcakes", "message_id": c["msgs"][1]},
                 "needed_by": {"value": due, "quote": "by Friday", "message_id": c["msgs"][1]}}
        return self.rescore(c, new_facts=facts)

    def cold_lead(self):
        c = self.customer()
        result = self.rescore(c)
        self.assertEqual(result.temperature, "cold")
        return c

    def send(self):
        return lead_alerts.send_next(self.settings, T1)

    def set_plan(self, code):
        self.sql("update public.subscriptions set plan_id = (select id from public.plans where code = %s) "
                 "where tenant_id = %s", (code, T1))
        plans.clear_cache()
        lq.clear_ui_cache()

    # ---------------------------------------------------------------- the trigger
    def test_cold_to_hot_queues_exactly_one_alert_and_sends_it_once(self):
        self.configure()
        c = self.cold_lead()
        self.assertIsNone(self.marker(c))
        self.assertEqual(self.make_hot(c).temperature, "hot")
        marker = self.marker(c)
        self.assertEqual(marker["status"], "queued")
        self.assertEqual(marker["conversation_id"], c["conv"])
        first = self.send()
        self.assertEqual(first.outcome, "sent", first)
        self.assertEqual(self.send().outcome, "idle")  # nothing left to send
        self.assertEqual((len(self.buttons), len(self.texts)), (1, 0))
        sent = self.buttons[0]
        self.assertEqual(sent["recipient"], "+" + STAFF)
        self.assertEqual(sent["buttons"], [{"id": hot_lead_takeover.button_id(c["conv"]), "title": "Take over"}])
        self.assertEqual(self.marker(c)["status"], "sent")
        self.assertIsNotNone(self.profile(c)["hot_alert_sent_at"])

    def test_outside_the_staff_window_an_approved_template_is_sent_instead_of_the_button_message(self):
        """T1071: free-form messages reach the staff phone only inside its 24-hour window."""
        self.configure()
        c = self.cold_lead()
        self.make_hot(c)
        approved = {"name": "staff_alert", "language": "en", "header_text": None, "body_text": "x"}
        with patch("platform_admin.services.lead_alerts.staff_alerts.staff_window_open", return_value=False), \
                patch("platform_admin.services.lead_alerts.starter_templates.staff_alert_template",
                      return_value=approved), \
                patch("platform_admin.services.staff_alerts.whatsapp_service.send_template",
                      return_value="wamid.t1") as template:
            result = self.send()
        self.assertEqual(result.outcome, "sent", result)
        self.assertEqual((len(self.buttons), len(self.texts)), (0, 0))
        values = template.call_args.kwargs["values"]
        self.assertTrue(values["customer_name"].startswith("Fictional Lead"))
        self.assertIn("asked the price", values["reason"])
        self.assertEqual(self.marker(c)["status"], "sent")

    def test_outside_the_staff_window_with_no_template_yet_the_alert_is_still_tried_and_noted(self):
        self.configure()
        c = self.cold_lead()
        self.make_hot(c)
        with patch("platform_admin.services.lead_alerts.staff_alerts.staff_window_open", return_value=False), \
                patch("platform_admin.services.lead_alerts.starter_templates.staff_alert_template",
                      return_value=None), \
                patch("platform_admin.services.lead_alerts.starter_templates."
                      "ensure_staff_alert_in_background") as ensure:
            result = self.send()
        self.assertEqual(result.outcome, "sent", result)
        self.assertEqual((len(self.buttons), len(self.texts)), (0, 1))   # plain text, no button outside the window
        ensure.assert_called_once()
        self.assertIn("may not deliver", self.marker(c)["reason"])

    def test_inside_the_staff_window_the_button_message_goes_as_before(self):
        self.configure()
        c = self.cold_lead()
        self.make_hot(c)
        with patch("platform_admin.services.lead_alerts.staff_alerts.staff_window_open", return_value=True):
            self.assertEqual(self.send().outcome, "sent")
        self.assertEqual(len(self.buttons), 1)
        self.assertNotIn("reason", self.marker(c))

    def test_the_message_has_reasons_need_and_link_but_never_the_full_number_or_message_text(self):
        self.configure()
        c = self.cold_lead()
        self.make_hot(c)
        self.send()
        body = self.buttons[0]["body"]
        self.assertTrue(body.startswith("Hot lead: Fictional Lead " + TAG), body)
        self.assertIn("asked the price", body)
        self.assertIn("interested in: cupcakes", body)
        self.assertIn(f"Open: https://app.example.test/t/{T1}/inbox/{c['conv']}", body)
        self.assertNotIn(c["wa_id"], body)
        self.assertNotIn("How much for 40 cupcakes", body)  # extracted facts only, never message content

    def test_an_unnamed_customer_is_masked_in_the_message(self):
        self.configure()
        c = self.customer()
        self.sql("update customers set name = null where id = %s", (c["id"],))
        self.rescore(c)
        self.make_hot(c)
        self.send()
        body = self.buttons[0]["body"]
        self.assertNotIn(c["wa_id"], body)
        self.assertIn(c["wa_id"][:4] + "****" + c["wa_id"][-3:], body)

    def test_hot_to_hot_does_not_alert_again(self):
        self.configure()
        c = self.cold_lead()
        self.make_hot(c)
        self.send()
        for _ in range(3):
            self.assertEqual(self.rescore(c).temperature, "hot")
        self.assertEqual(self.marker(c)["status"], "sent")
        self.assertEqual(self.send().outcome, "idle")
        self.assertEqual(len(self.buttons), 1)

    def test_hot_to_warm_to_hot_alerts_again(self):
        self.configure()
        c = self.cold_lead()
        self.make_hot(c)
        self.send()
        self.sql("update lead_profiles set temperature = 'warm', score = 40 where customer_id = %s", (c["id"],))
        self.assertEqual(self.rescore(c).temperature, "hot")  # the rules say Hot again
        self.assertEqual(self.marker(c)["status"], "queued")
        self.assertEqual(self.send().outcome, "sent")
        self.assertEqual(len(self.buttons), 2)

    def test_a_worker_retry_is_idempotent(self):
        """The transition is decided under the profile row lock against the STORED temperature, so a retry
        of the same pass (or two workers) cannot queue a second alert; two senders cannot claim one."""
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        self.configure()
        c = self.cold_lead()
        self.make_hot(c)
        queued_at = self.marker(c)["queued_at"]
        self.rescore(c)
        self.rescore(c)
        self.assertEqual(self.marker(c)["queued_at"], queued_at)
        with tenant_transaction(T1, self.url) as cursor:
            first = lq.claim_next_alert(cursor)
        with tenant_transaction(T1, self.url) as cursor:
            second = lq.claim_next_alert(cursor)
        self.assertEqual(first["customer_id"], c["id"])
        self.assertIsNone(second)

    def test_a_claim_that_never_settled_is_never_resent(self):
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        self.configure()
        c = self.cold_lead()
        self.make_hot(c)
        with tenant_transaction(T1, self.url) as cursor:
            lq.claim_next_alert(cursor)  # the process "dies" here
        later = datetime.now(timezone.utc) + timedelta(minutes=11)
        with tenant_transaction(T1, self.url) as cursor:
            self.assertIsNone(lq.claim_next_alert(cursor, now=later))
        self.assertEqual(self.marker(c)["status"], "unknown")
        self.assertEqual(self.send().outcome, "idle")
        self.assertEqual(self.buttons, [])

    def test_a_stale_queued_alert_expires_instead_of_paging_staff_late(self):
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        self.configure()
        c = self.cold_lead()
        self.make_hot(c)
        with tenant_transaction(T1, self.url) as cursor:
            self.assertIsNone(lq.claim_next_alert(cursor, now=datetime.now(timezone.utc) + timedelta(hours=7)))
        self.assertEqual(self.marker(c)["status"], "expired")

    # ---------------------------------------------------------------- never alert
    def test_lost_and_won_stages_never_alert(self):
        self.configure()
        for stage in ("lost", "won"):
            c = self.cold_lead()
            self.rescore(c, force_stage=stage)
            self.make_hot(c)
            self.assertEqual(self.marker(c), {**self.marker(c), "status": "skipped", "reason": f"stage_{stage}"})
        self.assertEqual(self.send().outcome, "idle")
        self.assertEqual(self.buttons + self.texts, [])

    def test_a_stopped_customer_never_alerts(self):
        self.configure()
        c = self.cold_lead()
        self.sql("insert into customer_messaging_consents (tenant_id, customer_id, category, status, source) "
                 "values (%s, %s, 'MARKETING', 'opted_out', 'whatsapp STOP')", (T1, c["id"]))
        result = self.make_hot(c)
        self.assertEqual(result.temperature, "cold")  # STOP forces score 0
        self.assertIsNone(self.marker(c))
        self.assertEqual(self.send().outcome, "idle")

    def test_a_conversation_a_person_already_handles_never_alerts(self):
        self.configure()
        for mode in ("human", "paused"):
            c = self.cold_lead()
            self.sql("update conversations set ai_mode = %s where id = %s", (mode, c["conv"]))
            self.make_hot(c)
            self.assertEqual(self.marker(c)["reason"], "handled_by_person")
        c = self.cold_lead()
        self.sql("insert into handover_requests (tenant_id, customer_id, conversation_id, wa_id, requested_product, "
                 "product_key, dedupe_key, status) values (%s, %s, %s, %s, 'x', 'x', %s, 'in_progress')",
                 (T1, c["id"], c["conv"], c["wa_id"], f"{TAG}-{uuid.uuid4()}"))
        self.make_hot(c)
        self.assertEqual(self.marker(c)["reason"], "handled_by_person")
        self.assertEqual(self.send().outcome, "idle")

    def test_a_lead_with_only_imported_history_never_alerts(self):
        self.configure()
        c = self.customer(messages=[])
        self.sql("insert into messages (tenant_id, channel_id, conversation_id, direction, sender_type, "
                 "provider_message_id, message_type, body_text, received_at, payload) values "
                 "(%s,%s,%s,'inbound','customer',%s,'text','How much for 40 cupcakes by Friday', now(), "
                 "'{\"imported_from\": \"history\"}'::jsonb)", (T1, CH1, c["conv"], f"wamid.{TAG}-{uuid.uuid4()}"))
        due = (datetime.now(lq._zone(lq.DEFAULT_ZONE)) + timedelta(days=2)).date().isoformat()
        self.sql("insert into quotations (tenant_id, quotation_number, customer_name, issue_date, expiry_date, "
                 "currency, subtotal, total, tax_treatment, status, customer_wa_id, source) values "
                 "(%s, %s, 'Fictional', current_date, current_date + 7, 'KES', 100, 100, 'none', 'issued', %s, 'dashboard')",
                 (T1, f"Q-{TAG}-{uuid.uuid4().hex[:6]}", c["wa_id"]))
        self.addCleanup(self.sql, "delete from public.quotations where customer_wa_id = %s", (c["wa_id"],))
        self.rescore(c)
        self.rescore(c, new_facts={"need": {"value": "cupcakes", "quote": "40 cupcakes", "message_id": "x"},
                                   "quantity_or_budget": {"value": "40", "quote": "40", "message_id": "x"},
                                   "needed_by": {"value": due, "quote": "by Friday", "message_id": "x"}})
        marker = self.marker(c)
        self.assertEqual((marker or {}).get("reason"), "no_customer_messages")
        self.assertEqual(self.send().outcome, "idle")

    def test_setting_off_or_missing_never_alerts(self):
        self.configure(enabled=False)
        c = self.cold_lead()
        self.make_hot(c)
        self.assertIsNone(self.marker(c))
        self.sql("update tenant_settings set configuration = configuration - 'lead_alerts' where tenant_id = %s", (T1,))
        c2 = self.cold_lead()
        self.make_hot(c2)
        self.assertIsNone(self.marker(c2))
        self.assertEqual(self.send().outcome, "idle")
        self.assertEqual(self.buttons + self.texts, [])

    def test_turning_the_setting_off_after_queueing_stops_the_send(self):
        self.configure()
        c = self.cold_lead()
        self.make_hot(c)
        self.configure(enabled=False)
        self.assertEqual(self.send().outcome, "idle")
        self.assertEqual(self.buttons + self.texts, [])

    def test_queued_alert_is_cancelled_when_setting_is_turned_off_and_back_on(self):
        self.configure()
        c = self.cold_lead()
        self.make_hot(c)
        self.configure(enabled=False)
        self.assertEqual(self.send().outcome, "idle")
        self.assertEqual(self.marker(c)["status"], "skipped")
        self.configure()
        self.assertEqual(self.send().outcome, "idle")
        self.assertEqual(self.buttons + self.texts, [])

    def test_queued_alert_is_cancelled_when_plan_blocks_it_and_not_sent_after_upgrade(self):
        self.configure()
        c = self.cold_lead()
        self.make_hot(c)
        os.environ["PLAN_ENFORCEMENT"] = "1"
        self.set_plan("starter")
        self.assertEqual(self.send().outcome, "idle")
        self.assertEqual(self.marker(c)["status"], "skipped")
        self.set_plan("growth")
        self.assertEqual(self.send().outcome, "idle")
        self.assertEqual(self.buttons + self.texts, [])

    def test_no_alert_is_queued_on_a_plan_that_does_not_include_it(self):
        os.environ["PLAN_ENFORCEMENT"] = "1"
        self.set_plan("starter")
        self.configure()
        c = self.cold_lead()
        self.make_hot(c)
        self.assertIsNone(self.marker(c))

    def test_starter_plan_gets_no_alert_and_no_send(self):
        os.environ["PLAN_ENFORCEMENT"] = "1"
        self.set_plan("starter")
        self.configure()
        from platform_admin.services import bot_config  # noqa: PLC0415

        self.assertIn("Growth", bot_config.lead_alerts_plan_error(T1, self.url))
        c = self.cold_lead()
        stats = lq.run_tenant(self.url, T1, None)  # the worker pass is refused for Starter
        self.assertEqual(stats["rescored"], 0)
        self.make_hot(c)  # even if something scored it, nothing is sent
        self.assertEqual(self.send().outcome, "idle")
        self.assertEqual(self.buttons + self.texts, [])
        self.set_plan("growth")
        self.assertIsNone(bot_config.lead_alerts_plan_error(T1, self.url))

    def test_the_lead_qualification_tenant_kill_switch_stops_alerts_too(self):
        self.configure()
        self.sql("update tenant_settings set configuration = configuration || "
                 "'{\"lead_qualification\": {\"enabled\": false}}'::jsonb where tenant_id = %s", (T1,))
        c = self.cold_lead()
        self.make_hot(c)
        self.assertEqual(self.send().outcome, "idle")
        self.assertEqual(self.buttons + self.texts, [])

    # ---------------------------------------------------------------- delivery
    def test_no_staff_contact_means_no_send(self):
        self.configure(staff=None)
        c = self.cold_lead()
        self.make_hot(c)
        result = self.send()
        self.assertEqual((result.outcome, result.reason), ("skipped", "no_staff_contact"))
        self.assertEqual(self.buttons + self.texts, [])
        self.assertEqual(self.marker(c)["status"], "skipped")

    def test_the_escalation_number_is_the_fallback_contact_like_the_handover_alert(self):
        self.configure(staff=None)
        self.sql("update tenant_settings set business_rules = jsonb_set(business_rules, '{escalation}', "
                 "jsonb_build_object('whatsapp', %s::text), true) where tenant_id = %s", ("+" + OTHER, T1))
        c = self.cold_lead()
        self.make_hot(c)
        self.assertEqual(self.send().outcome, "sent")
        self.assertEqual(self.buttons[0]["recipient"], "+" + OTHER)
        self.sql("update tenant_settings set business_rules = business_rules - 'escalation' where tenant_id = %s", (T1,))

    def test_a_rejected_button_send_falls_back_to_the_same_text_as_plain_text(self):
        from platform_admin.services import whatsapp  # noqa: PLC0415

        self.configure()
        c = self.cold_lead()
        self.make_hot(c)
        with patch("platform_admin.services.whatsapp.send_buttons",
                   side_effect=whatsapp.WhatsAppSendError("rejected", provider_code="131047")):
            self.assertEqual(self.send().outcome, "sent")
        self.assertEqual(len(self.texts), 1)
        self.assertTrue(self.texts[0]["text"].startswith("Hot lead: "))

    def test_an_ambiguous_send_is_recorded_unknown_and_never_resent(self):
        from platform_admin.services import whatsapp  # noqa: PLC0415

        self.configure()
        c = self.cold_lead()
        self.make_hot(c)
        with patch("platform_admin.services.whatsapp.send_buttons",
                   side_effect=whatsapp.WhatsAppSendError("timeout", ambiguous=True)):
            self.assertEqual(self.send().outcome, "unknown")
        self.assertEqual(self.send().outcome, "idle")
        self.assertEqual(self.texts, [])

    def test_a_failed_send_is_recorded_and_not_retried(self):
        self.configure()
        c = self.cold_lead()
        self.make_hot(c)
        with patch("platform_admin.services.whatsapp.send_buttons", side_effect=ValueError("no")), \
                patch("platform_admin.services.whatsapp.send_text", side_effect=RuntimeError("down")):
            self.assertEqual(self.send().outcome, "failed")
        self.assertEqual(self.marker(c)["status"], "failed")
        self.assertEqual(self.send().outcome, "idle")

    def test_a_lead_that_cooled_or_got_a_person_before_the_send_is_skipped(self):
        self.configure()
        c = self.cold_lead()
        self.make_hot(c)
        self.sql("update conversations set ai_mode = 'human' where id = %s", (c["conv"],))
        result = self.send()
        self.assertEqual((result.outcome, result.reason), ("skipped", "handled_by_person"))
        self.assertEqual(self.buttons + self.texts, [])

    def test_the_alert_never_goes_to_the_lead_and_records_nothing_as_a_message(self):
        self.configure()
        c = self.cold_lead()
        before = self.sql("select count(*) from messages where conversation_id = %s", (c["conv"],))[0][0]
        self.make_hot(c)
        self.send()
        after = self.sql("select count(*) from messages where conversation_id = %s", (c["conv"],))[0][0]
        self.assertEqual(after, before + 1)  # only the inbound message this test inserted
        for call in self.buttons + self.texts:
            self.assertNotEqual(str(call["recipient"]).lstrip("+"), c["wa_id"])

    # ---------------------------------------------------------------- Take over
    def _webhook_path(self):
        return "/webhooks/whatsapp"

    def test_take_over_from_a_staff_number_pauses_the_ai_and_confirms(self):
        self.configure()
        c = self.cold_lead()
        response = self._tap_to(self._webhook_path(), STAFF, c["conv"])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.sql("select ai_mode from conversations where id = %s", (c["conv"],))[0][0], "human")
        event = self.sql("select event_type, actor_type, metadata from conversation_control_events "
                         "where conversation_id = %s order by created_at desc limit 1", (c["conv"],))[0]
        self.assertEqual(event[0], "human_takeover")
        self.assertEqual(event[2]["source"], "hot_lead_alert")
        self.assertEqual(event[2]["note"], "taken over from hot lead alert")
        self.assertEqual(len(self.texts), 1)
        self.assertEqual(self.texts[0]["recipient"], STAFF)
        self.assertEqual(self.texts[0]["text"], f"Done: the AI is paused on {c['name']}. Reply to the customer "
                                                 "from the inbox or your WhatsApp app.")
        # the staff number never became a customer
        self.assertEqual(self.sql("select count(*) from customers where tenant_id = %s and wa_id = %s", (T1, STAFF))[0][0], 0)

    def _tap_to(self, path, sender, conversation, message_id=None):
        message_id = message_id or f"wamid.{TAG}-{uuid.uuid4()}"
        payload = {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
            "metadata": {"phone_number_id": "1057000000001"},
            "messages": [{"id": message_id, "from": sender, "type": "interactive", "interactive": {
                "type": "button_reply",
                "button_reply": {"id": hot_lead_takeover.button_id(conversation), "title": "Take over"}}}]}}]}]}
        body = json.dumps(payload).encode()
        signature = hmac.new(b"app-secret", body, hashlib.sha256).hexdigest()
        channel = {"tenant_id": T1, "channel_id": CH1, "credentials_ref": "ref", "phone_number_id": "1057000000001"}
        with patch("platform_admin.services.whatsapp.resolve_channel", return_value=channel):
            return self.app.test_client().post(
                path, data=body,
                headers={"X-Hub-Signature-256": "sha256=" + signature, "Content-Type": "application/json"})

    def test_take_over_from_any_other_number_is_ignored(self):
        self.configure()
        c = self.cold_lead()
        path = self._webhook_path()
        response = self._tap_to(path, WA + "8888888", c["conv"])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.sql("select ai_mode from conversations where id = %s", (c["conv"],))[0][0], "ai_active")
        self.assertEqual(self.texts + self.buttons, [])
        self.assertEqual(self.sql("select count(*) from customers where tenant_id = %s and wa_id = %s",
                                  (T1, WA + "8888888"))[0][0], 0)

    def test_the_customer_themselves_cannot_take_over_their_own_chat(self):
        self.configure()
        c = self.cold_lead()
        self._tap_to(self._webhook_path(), c["wa_id"], c["conv"])
        self.assertEqual(self.sql("select ai_mode from conversations where id = %s", (c["conv"],))[0][0], "ai_active")

    def test_with_no_staff_contact_configured_every_tap_is_ignored(self):
        self.configure(staff=None)
        c = self.cold_lead()
        self._tap_to(self._webhook_path(), STAFF, c["conv"])
        self.assertEqual(self.sql("select ai_mode from conversations where id = %s", (c["conv"],))[0][0], "ai_active")

    def test_a_staff_tap_on_an_unknown_conversation_changes_nothing(self):
        self.configure()
        response = self._tap_to(self._webhook_path(), STAFF, str(uuid.uuid4()))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.texts, [])

    def test_a_repeated_tap_delivery_is_answered_once(self):
        self.configure()
        c = self.cold_lead()
        path = self._webhook_path()
        mid = f"wamid.{TAG}-{uuid.uuid4()}"
        self._tap_to(path, STAFF, c["conv"], mid)
        self._tap_to(path, STAFF, c["conv"], mid)
        self.assertEqual(len(self.texts), 1)

    # ---------------------------------------------------------------- dashboard
    def client(self):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["t_user_id"] = TENANT_ONE_OWNER_USER_ID
            session["t_email"] = "member@example.test"
            session["t_exp"] = time.time() + 3600
            session["csrf_token"] = "tok"
        return client

    def test_the_checkbox_saves_the_setting_and_nothing_else(self):
        self.set_plan("growth")
        before = self.sql("select configuration from tenant_settings where tenant_id = %s", (T1,))[0][0]
        c = self.cold_lead()
        client = self.client()
        url = f"/t/{T1}/inbox/lead-alerts"
        response = client.post(url, data={"csrf_token": "tok", "hot_enabled": ["0", "1"],
                                          "conversation_id": c["conv"]})
        self.assertEqual(response.status_code, 302, response.data)
        after = self.sql("select configuration from tenant_settings where tenant_id = %s", (T1,))[0][0]
        self.assertTrue(after["lead_alerts"]["hot_enabled"])
        self.assertEqual({k: v for k, v in after.items() if k != "lead_alerts"},
                         {k: v for k, v in before.items() if k != "lead_alerts"})
        client.post(url, data={"csrf_token": "tok", "hot_enabled": "0", "conversation_id": c["conv"]})
        self.assertIs(self.sql("select configuration -> 'lead_alerts' -> 'hot_enabled' from tenant_settings "
                               "where tenant_id = %s", (T1,))[0][0], False)

    def test_the_checkbox_needs_csrf_and_is_refused_on_starter(self):
        os.environ["PLAN_ENFORCEMENT"] = "1"
        self.set_plan("starter")
        client = self.client()
        url = f"/t/{T1}/inbox/lead-alerts"
        self.assertGreaterEqual(client.post(url, data={"hot_enabled": "1"}).status_code, 400)  # no CSRF token
        client.post(url, data={"csrf_token": "tok", "hot_enabled": "1"})  # Starter: refused by the plan gate
        self.assertIsNone(self.sql("select configuration -> 'lead_alerts' from tenant_settings where tenant_id = %s",
                                   (T1,))[0][0])

    def test_the_panel_shows_the_checkbox_the_no_contact_hint_and_the_chip(self):
        self.set_plan("growth")
        self.configure(staff=None)
        c = self.cold_lead()
        html = self.client().get(f"/t/{T1}/inbox/{c['conv']}").get_data(as_text=True)
        self.assertIn("Alert my team when a lead turns Hot", html)
        self.assertIn("Add a handover contact to receive alerts", html)
        self.assertNotIn("data-hot-alert-chip", html)
        self.configure()
        self.make_hot(c)
        self.send()
        html = self.client().get(f"/t/{T1}/inbox/{c['conv']}").get_data(as_text=True)
        self.assertNotIn("Add a handover contact to receive alerts", html)
        self.assertRegex(html, r"Hot lead alert sent [^<]+")

    def test_starter_sees_available_on_growth_and_no_checkbox(self):
        os.environ["PLAN_ENFORCEMENT"] = "1"
        self.set_plan("starter")
        c = self.cold_lead()
        html = self.client().get(f"/t/{T1}/inbox/{c['conv']}").get_data(as_text=True)
        self.assertIn("Available on Growth", html)
        self.assertNotIn("Alert my team when a lead turns Hot", html)

    def test_bot_studio_section_writes_only_the_flag_and_refuses_starter(self):
        from platform_admin.services import bot_config  # noqa: PLC0415
        from platform_admin.services.validation import ServiceError  # noqa: PLC0415

        spec = bot_config.section_spec("lead_alerts")
        on = spec.build(bot_config.SubmittedForm({"present_lead_alerts_hot_enabled": "1",
                                                  "lead_alerts_hot_enabled": "1"}))
        off = spec.build(bot_config.SubmittedForm({"present_lead_alerts_hot_enabled": "1"}))
        self.assertEqual(on, {"configuration": {"lead_alerts": {"hot_enabled": True}}})
        self.assertEqual(off, {"configuration": {"lead_alerts": {"hot_enabled": False}}})
        self.assertEqual(spec.build(bot_config.SubmittedForm({})), {})  # a form without the section
        fields = bot_config.field_values({"configuration": {"lead_alerts": {"hot_enabled": True},
                                                            "config": {"human_handover_number": "+" + STAFF}}})
        self.assertEqual((fields["lead_alerts_hot_enabled"], fields["lead_alerts_has_contact"]), (True, True))
        fields = bot_config.field_values({})
        self.assertEqual((fields["lead_alerts_hot_enabled"], fields["lead_alerts_has_contact"]), (False, False))
        os.environ["PLAN_ENFORCEMENT"] = "1"
        self.set_plan("starter")
        with self.assertRaises(ServiceError) as raised:
            bot_config.apply_section(self.settings, TENANT_ONE_OWNER_USER_ID, T1, "lead_alerts",
                                     {"present_lead_alerts_hot_enabled": "1", "lead_alerts_hot_enabled": "1"})
        self.assertIn("Growth", raised.exception.message)
        self.assertEqual(raised.exception.status, 403)


if __name__ == "__main__":
    unittest.main()
