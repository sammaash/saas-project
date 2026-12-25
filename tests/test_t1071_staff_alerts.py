"""T1071: staff alerts always reach the team (or the dashboard says they did not).

Real PostgreSQL (tenant 002 fixtures, restored after every test) for the store and the re-alert rule;
the inbox routes use the stubbed harness of test_tenant_inbox. Nothing is sent: the WhatsApp send
functions are replaced by recorders, every number and name is fictional.
"""

from __future__ import annotations

import json
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from platform_admin.app import create_app
from platform_admin.config import Settings
from platform_admin.services import conversation_control
from platform_admin.services import customers as customers_service
from platform_admin.services import handover as handover_service
from platform_admin.services import lead_alerts, outbound_dispatch, staff_alerts, starter_templates
from platform_admin.services import message_templates as templates
from saas import handover as handover_store

try:
    from .saas_test_support import TENANT_TWO_ID, _connect
    from .test_handover_flow import CHANNEL_PHONE_ID, CUSTOMER, STAFF, _HandoverTestCase, _settings
    from .test_tenant_inbox import CONV_A, TENANT_A, _AcceptAll, _InboxTestCase
except ImportError:  # discovery inside the tests directory
    from saas_test_support import TENANT_TWO_ID, _connect  # type: ignore[no-redef]
    from test_handover_flow import (  # type: ignore[no-redef]
        CHANNEL_PHONE_ID, CUSTOMER, STAFF, _HandoverTestCase, _settings)
    from test_tenant_inbox import CONV_A, TENANT_A, _AcceptAll, _InboxTestCase  # type: ignore[no-redef]

CHANNEL_ID = "c0000000-0000-4000-8000-000000000002"
OTHER_CUSTOMER = "254711000222"
DOCUMENT = {"business_name": "Test Bakery", "configuration": {"config": {"human_handover_number": STAFF}},
            "business_rules": {}}
SEND_TEXT = "platform_admin.services.staff_alerts.whatsapp_service.send_text"
SEND_TEMPLATE = "platform_admin.services.staff_alerts.whatsapp_service.send_template"


class _AlertCase(_HandoverTestCase):
    """Tenant 002 with a staff contact, a customer with a conversation, and recording senders."""

    def setUp(self):
        super().setUp()
        self.install_settings(STAFF)
        self.settings = _settings()
        self.customer = customers_service.get_or_create_customer(
            self.settings, TENANT_TWO_ID, CHANNEL_ID, CUSTOMER, name="Wanjiru")
        self.conversation = customers_service.get_or_create_conversation(
            self.settings, TENANT_TWO_ID, str(self.customer["id"]), CHANNEL_ID)
        self.channel = {"credentials_ref": None, "channel_id": CHANNEL_ID}
        self.sent_ids: list[str] = []
        self.window = True
        self.template_row = None
        self.addCleanup(self._clean_extra)
        for target, kwargs in (
            (SEND_TEXT, {"side_effect": self._fake_text}),
            (SEND_TEMPLATE, {"side_effect": self._fake_template}),
            ("platform_admin.services.staff_alerts.staff_window_open",
             {"side_effect": lambda *a, **k: self.window}),
            ("platform_admin.services.staff_alerts.starter_templates.staff_alert_template",
             {"side_effect": lambda *a, **k: self.template_row}),
            ("platform_admin.services.staff_alerts.starter_templates.ensure_staff_alert_in_background",
             {"return_value": False}),
        ):
            patcher = patch(target, **kwargs)
            setattr(self, "m_" + target.rsplit(".", 1)[-1], patcher.start())
            self.addCleanup(patcher.stop)

    def _clean_extra(self):
        conn = _connect()
        with conn, conn.cursor() as cursor:
            for table in ("conversation_control_events", "whatsapp_template_events", "whatsapp_templates"):
                cursor.execute(f"delete from public.{table} where tenant_id = %s", (TENANT_TWO_ID,))
        conn.close()

    def _fake_text(self, *_a, **kwargs):
        if getattr(self, "fail_text", None):
            raise RuntimeError(self.fail_text)
        self.sent_ids.append(f"wamid.alert-{len(self.sent_ids) + 1}")
        return self.sent_ids[-1]

    def _fake_template(self, *_a, **_k):
        self.sent_ids.append(f"wamid.tmpl-{len(self.sent_ids) + 1}")
        return self.sent_ids[-1]

    def tap(self, message_id: str):
        return handover_service.request_staff_assistance(
            self.settings, tenant_id=TENANT_TWO_ID, channel=self.channel,
            phone_number_id=CHANNEL_PHONE_ID, customer_key=CUSTOMER, customer=self.customer,
            conversation=self.conversation, message_id=message_id, settings_document=DOCUMENT,
            business_name="Test Bakery")

    def only_request(self) -> dict:
        rows = handover_store.list_requests(TENANT_TWO_ID, database_url=self.settings.app_database_url)
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def age_alert(self, minutes: int):
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("update public.handover_requests set notified_at = now() - make_interval(mins => %s) "
                           "where tenant_id = %s", (minutes, TENANT_TWO_ID))
        conn.close()


class ReAlertRuleTests(_AlertCase):
    def test_a_double_tap_inside_the_interval_does_not_page_staff_twice(self):
        first = self.tap("wamid.tap-1")
        second = self.tap("wamid.tap-2")
        self.assertEqual(len(self.sent_ids), 1)
        self.assertTrue(first[0] and second[0])
        self.assertEqual(second[1], handover_service.staff_assistance_text(True))
        row = self.only_request()
        self.assertEqual(handover_store.alert_info(row)["alerts_sent"], 1)
        self.assertEqual(handover_service.describe(row)["realerts"], 0)

    def test_a_tap_after_the_interval_sends_a_new_alert_and_records_it(self):
        self.tap("wamid.tap-1")
        self.age_alert(handover_service.REALERT_INTERVAL.seconds // 60 - 1)
        self.tap("wamid.tap-2")
        self.assertEqual(len(self.sent_ids), 1, "29 minutes is still inside the interval")
        self.age_alert(handover_service.REALERT_INTERVAL.seconds // 60 + 1)
        notified, text = self.tap("wamid.tap-3")
        self.assertEqual(len(self.sent_ids), 2)
        self.assertTrue(notified)
        self.assertEqual(text, handover_service.staff_assistance_text(True))
        row = self.only_request()
        shown = handover_service.describe(row)
        self.assertEqual((shown["alerts_sent"], shown["realerts"]), (2, 1))
        self.assertEqual(row["status"], "notified")
        self.assertEqual(handover_store.alert_info(row)["message_id"], "wamid.alert-2")
        self.assertEqual(handover_store.public_details(row["details"]), {"source": "whatsapp_menu"})

    def test_a_tap_after_the_ai_was_resumed_alerts_again_even_inside_the_interval(self):
        self.tap("wamid.tap-1")
        conversation_id = str(self.conversation["id"])
        for mode in ("human", "ai_active"):
            conversation_control.set_mode(
                self.settings, actor_user_id=None, tenant_id=TENANT_TWO_ID,
                conversation_id=conversation_id, new_mode=mode)
        self.tap("wamid.tap-2")
        self.assertEqual(len(self.sent_ids), 2)

    def test_the_pause_that_follows_a_tap_alone_is_not_a_resume(self):
        self.tap("wamid.tap-1")
        conversation_control.request_human(
            self.settings, tenant_id=TENANT_TWO_ID, conversation_id=str(self.conversation["id"]),
            source="whatsapp_menu")
        self.tap("wamid.tap-2")
        self.assertEqual(len(self.sent_ids), 1)

    def test_a_failed_alert_is_retried_on_the_next_tap_and_the_wording_stays_truthful(self):
        self.fail_text = "boom"
        notified, text = self.tap("wamid.tap-1")
        self.assertFalse(notified)
        self.assertEqual(text, handover_service.staff_assistance_text(False))
        self.assertNotIn("let the team know", text)
        self.assertEqual(self.only_request()["status"], "failed")
        self.fail_text = None
        notified, text = self.tap("wamid.tap-2")
        self.assertTrue(notified)
        self.assertEqual(self.only_request()["status"], "notified")

    def test_an_in_progress_request_is_not_reset_by_a_re_alert(self):
        self.tap("wamid.tap-1")
        row = self.only_request()
        handover_store.set_status(TENANT_TWO_ID, str(row["id"]), "in_progress", self.settings.app_database_url)
        self.age_alert(31)
        self.tap("wamid.tap-2")
        self.assertEqual(len(self.sent_ids), 2)
        self.assertEqual(self.only_request()["status"], "in_progress")

    def test_the_ai_path_uses_the_same_rule(self):
        record, _ = handover_store.create_request(
            TENANT_TWO_ID, wa_id=CUSTOMER, requested_product="pina colada cake", dedupe_key="wamid.ai-1",
            database_url=self.settings.app_database_url)
        bot = MagicMock(handover={"handover_id": str(record["id"])}, handover_failed=False,
                        text="ok", context=MagicMock(settings=DOCUMENT, tenant={"name": "Test Bakery"}))

        def turn(message_id):
            return handover_service.handle_turn(
                self.settings, tenant_id=TENANT_TWO_ID, channel=self.channel, phone_number_id=CHANNEL_PHONE_ID,
                customer_key=CUSTOMER, customer=self.customer, conversation=self.conversation,
                message_id=message_id, customer_message="pina colada cake?", bot_response=bot)

        turn("wamid.ai-1")
        turn("wamid.ai-2")
        self.assertEqual(len(self.sent_ids), 1)
        self.age_alert(45)
        text = turn("wamid.ai-3")
        self.assertEqual(len(self.sent_ids), 2)
        self.assertIn("shared your request", text)


class AutoResolveTests(_AlertCase):
    def test_resolving_a_conversation_closes_its_open_requests_and_records_who(self):
        self.tap("wamid.tap-1")
        other_customer = customers_service.get_or_create_customer(
            self.settings, TENANT_TWO_ID, CHANNEL_ID, OTHER_CUSTOMER, name="Other")
        other_conversation = customers_service.get_or_create_conversation(
            self.settings, TENANT_TWO_ID, str(other_customer["id"]), CHANNEL_ID)
        other, _ = handover_store.create_request(
            TENANT_TWO_ID, wa_id=OTHER_CUSTOMER, requested_product="other",
            dedupe_key="wamid.other", conversation_id=str(other_conversation["id"]),
            database_url=self.settings.app_database_url)
        count = handover_service.auto_resolve(
            self.settings, TENANT_TWO_ID, str(self.conversation["id"]), by="staff replied in the inbox")
        self.assertEqual(count, 1)
        rows = {r["wa_id"]: r for r in handover_store.list_requests(
            TENANT_TWO_ID, database_url=self.settings.app_database_url)}
        self.assertEqual(rows[CUSTOMER]["status"], "resolved")
        self.assertIsNotNone(rows[CUSTOMER]["resolved_at"])
        self.assertEqual(handover_service.describe(rows[CUSTOMER])["resolved_by"], "staff replied in the inbox")
        self.assertEqual(rows[OTHER_CUSTOMER]["status"], "pending")
        # and a new request is now a new request, alerted straight away
        self.tap("wamid.tap-2")
        self.assertEqual(len(self.sent_ids), 2)

    def test_a_request_without_a_conversation_is_found_by_its_customer(self):
        handover_store.create_request(
            TENANT_TWO_ID, wa_id=CUSTOMER, requested_product="from the AI tool", dedupe_key="wamid.ai",
            database_url=self.settings.app_database_url)
        self.assertEqual(handover_service.auto_resolve(
            self.settings, TENANT_TWO_ID, str(self.conversation["id"]), by="AI resumed from the inbox"), 1)

    def test_another_tenant_cannot_resolve_it(self):
        self.tap("wamid.tap-1")
        from tests.saas_test_support import TENANT_ONE_ID  # noqa: PLC0415
        self.assertEqual(handover_store.resolve_for_conversation(
            TENANT_ONE_ID, str(self.conversation["id"]), "x", self.settings.app_database_url), 0)
        self.assertEqual(self.only_request()["status"], "notified")


class WindowAndTemplateTests(_AlertCase):
    def test_inside_the_window_the_alert_is_text(self):
        self.window = True
        self.tap("wamid.tap-1")
        self.assertEqual(self.m_send_text.call_count, 1)
        self.m_send_template.assert_not_called()
        self.assertEqual(handover_store.alert_info(self.only_request())["via"], "text")

    def test_outside_the_window_the_approved_template_is_sent(self):
        self.window = False
        self.template_row = {"name": "staff_alert", "language": "en", "header_text": None,
                             "body_text": templates.STAFF_ALERT_STARTER["body_text"]}
        notified, _ = self.tap("wamid.tap-1")
        self.assertTrue(notified)
        self.m_send_text.assert_not_called()
        kwargs = self.m_send_template.call_args.kwargs
        self.assertEqual(kwargs["recipient"], STAFF)
        self.assertEqual(kwargs["template"]["name"], "staff_alert")
        self.assertEqual(set(kwargs["values"]), {"customer_name", "reason"})
        self.assertEqual(kwargs["values"]["customer_name"], "Wanjiru")
        self.assertNotIn("\n", kwargs["values"]["reason"])
        row = self.only_request()
        self.assertEqual(row["status"], "notified")
        self.assertEqual(handover_store.alert_info(row)["via"], "template")
        self.assertIsNone(row["notification_error"])

    def test_outside_the_window_without_a_template_text_is_tried_and_the_risk_recorded(self):
        self.window = False
        self.template_row = None
        notified, _ = self.tap("wamid.tap-1")
        self.assertTrue(notified)
        self.assertEqual(self.m_send_text.call_count, 1)
        self.m_send_template.assert_not_called()
        self.m_ensure_staff_alert_in_background.assert_called()
        row = self.only_request()
        self.assertEqual(row["status"], "notified")
        self.assertIn("may not deliver", row["notification_error"])

    def test_an_unreadable_window_still_sends_text_without_a_false_warning(self):
        self.window = None
        self.tap("wamid.tap-1")
        self.assertEqual(self.m_send_text.call_count, 1)
        self.assertIsNone(self.only_request()["notification_error"])

    def test_a_template_send_failure_is_recorded_as_failed(self):
        self.window = False
        self.template_row = {"name": "staff_alert", "language": "en", "header_text": None, "body_text": "x"}
        self.m_send_template.side_effect = RuntimeError("template rejected")
        notified, text = self.tap("wamid.tap-1")
        self.assertFalse(notified)
        row = self.only_request()
        self.assertEqual(row["status"], "failed")
        self.assertIn("template rejected", row["notification_error"])

    def test_the_window_is_read_from_the_staff_phones_own_messages(self):
        patch.stopall()
        self.addCleanup(self._clean_events)
        staff = staff_alerts.staff_window_open
        self.assertFalse(staff(self.settings, TENANT_TWO_ID, self.channel, STAFF))
        self._event(STAFF.lstrip("+"), hours_ago=2)
        self.assertTrue(staff(self.settings, TENANT_TWO_ID, self.channel, STAFF))
        self.assertTrue(staff(self.settings, TENANT_TWO_ID, self.channel, "0" + STAFF[-9:]))
        self._clean_events()
        self._event(STAFF.lstrip("+"), hours_ago=23.8)   # inside 24h but inside the safety margin
        self.assertFalse(staff(self.settings, TENANT_TWO_ID, self.channel, STAFF))
        self._clean_events()
        self._event(CUSTOMER, hours_ago=1)                # a customer's message opens nothing
        self.assertFalse(staff(self.settings, TENANT_TWO_ID, self.channel, STAFF))
        self.assertFalse(staff(self.settings, "11111111-1111-4111-8111-111111111111", self.channel, STAFF))

    def _event(self, key, hours_ago):
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute(
                "insert into public.whatsapp_webhook_events (tenant_id, channel_id, message_id, customer_key, "
                "received_at) values (%s, %s, %s, %s, now() - make_interval(secs => %s))",
                (TENANT_TWO_ID, CHANNEL_ID, f"wamid.in-{uuid.uuid4()}", key, hours_ago * 3600))
        conn.close()

    def _clean_events(self):
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("delete from public.whatsapp_webhook_events where tenant_id = %s", (TENANT_TWO_ID,))
        conn.close()

    def test_hot_lead_alerts_use_the_same_window_and_template_logic(self):
        stubs = [patch.object(lead_alerts.lq, "globally_enabled", return_value=True)]
        for stub in stubs:
            stub.start()
            self.addCleanup(stub.stop)
        # Drive the sender's branch directly: closed window + approved template -> template only.
        self.window = False
        self.template_row = {"name": "staff_alert", "language": "en", "header_text": None, "body_text": "x"}
        values = staff_alerts.template_values("Wanjiru", CUSTOMER, "hot lead: asked the price")
        result = staff_alerts.send_alert(
            self.settings, tenant_id=TENANT_TWO_ID, channel=self.channel, phone_number_id=CHANNEL_PHONE_ID,
            target=STAFF, text="Hot lead: Wanjiru", values=values)
        self.assertEqual((result.error, result.via), (None, "template"))
        self.m_send_text.assert_not_called()


class TemplateSetupTests(_AlertCase):
    """The staff alert template is created and submitted once per tenant, through the starter mechanism."""

    def setUp(self):
        super().setUp()
        patch.stopall()
        def submit(_settings, tenant_id, _user, template_id):
            conn = _connect()
            with conn, conn.cursor() as cursor:   # what a real submission leaves behind
                cursor.execute("update public.whatsapp_templates set status = 'pending', "
                               "meta_template_id = '5550001', meta_status = 'PENDING', submitted_at = now() "
                               "where id = %s", (template_id,))
            conn.close()
            return {"message": None}

        self.m_submit = patch("platform_admin.services.message_templates.submit", side_effect=submit).start()
        self.addCleanup(patch.stopall)
        starter_templates._staff_alert_checked.clear()
        self.suffix = uuid.uuid4().hex[:8]
        self.waba = "9" + str(int(self.suffix, 16))
        conn = _connect()
        with conn, conn.cursor() as cursor:   # templates need a channel with a numeric account id
            cursor.execute(
                "insert into public.tenant_channels (tenant_id, phone_number_id, waba_id, status, "
                "is_default) values (%s, %s, %s, 'active', false) returning id",
                (TENANT_TWO_ID, "8" + self.suffix, self.waba))
            self.new_channel = str(cursor.fetchone()[0])
        conn.close()
        self.addCleanup(self._remove_channel)

    def _remove_channel(self):
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("delete from public.whatsapp_template_events where tenant_id = %s", (TENANT_TWO_ID,))
            cursor.execute("delete from public.whatsapp_templates where tenant_id = %s", (TENANT_TWO_ID,))
            cursor.execute("delete from public.tenant_channels where id = %s", (self.new_channel,))
        conn.close()

    def test_it_is_created_and_submitted_once(self):
        first = starter_templates.ensure_staff_alert(self.settings, TENANT_TWO_ID)
        second = starter_templates.ensure_staff_alert(self.settings, TENANT_TWO_ID)
        self.assertEqual(first["outcome"], "submitted", first)
        self.assertEqual(second["outcome"], "exists")
        self.assertEqual(self.m_submit.call_count, 1)
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("select name, category, body_text, created_by from public.whatsapp_templates "
                           "where tenant_id = %s", (TENANT_TWO_ID,))
            rows = cursor.fetchall()
        conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "staff_alert")
        self.assertEqual(rows[0][1], "UTILITY")
        self.assertIn("{{customer_name}}", rows[0][2])
        self.assertIn("{{reason}}", rows[0][2])
        self.assertIsNone(rows[0][3])

    def test_it_is_not_an_automation_starter(self):
        self.assertNotIn("staff_alert", starter_templates.STARTER_KINDS)
        self.assertNotIn("staff_alert", templates.STARTERS)

    def test_the_lookup_finds_it_only_once_approved(self):
        starter_templates.ensure_staff_alert(self.settings, TENANT_TWO_ID)
        self.assertIsNone(starter_templates.staff_alert_template(self.settings, TENANT_TWO_ID))
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("update public.whatsapp_templates set status = 'approved', meta_template_id = '5550001', "
                           "meta_status = 'APPROVED', meta_category = 'UTILITY' where tenant_id = %s",
                           (TENANT_TWO_ID,))
        conn.close()
        found = starter_templates.staff_alert_template(self.settings, TENANT_TWO_ID)
        self.assertEqual(found["name"], "staff_alert")

    def test_the_template_belongs_to_the_sending_channel_not_the_primary_one(self):
        """A tenant with two WhatsApp accounts: an alert sent on the second one uses (and sets up)
        that account's template, never the primary channel's."""
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute(
                "insert into public.tenant_channels (tenant_id, phone_number_id, waba_id, status, "
                "is_default) values (%s, %s, %s, 'active', false) returning id",
                (TENANT_TWO_ID, "7" + self.suffix, "8" + self.waba))
            second = str(cursor.fetchone()[0])
        conn.close()
        sending = {"id": second, "waba_id": "8" + self.waba, "phone_number_id": "7" + self.suffix}
        self.assertEqual(starter_templates.ensure_staff_alert(self.settings, TENANT_TWO_ID,
                                                              channel=sending)["outcome"], "submitted")
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("select channel_id::text from public.whatsapp_templates where tenant_id = %s "
                           "and name = 'staff_alert'", (TENANT_TWO_ID,))
            self.assertEqual([r[0] for r in cursor.fetchall()], [second])
            cursor.execute("update public.whatsapp_templates set status = 'approved', "
                           "meta_template_id = '5550002', meta_status = 'APPROVED', meta_category = 'UTILITY' "
                           "where tenant_id = %s", (TENANT_TWO_ID,))
        conn.close()
        self.assertEqual(starter_templates.staff_alert_template(self.settings, TENANT_TWO_ID, sending)["name"],
                         "staff_alert")
        # the primary channel has no template of its own: nothing is borrowed from the other account
        self.assertIsNone(starter_templates.staff_alert_template(self.settings, TENANT_TWO_ID))
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute("delete from public.whatsapp_template_events where tenant_id = %s", (TENANT_TWO_ID,))
            cursor.execute("delete from public.whatsapp_templates where tenant_id = %s", (TENANT_TWO_ID,))
            cursor.execute("delete from public.tenant_channels where id = %s", (second,))
        conn.close()

    def test_a_channel_dict_with_only_channel_id_still_selects_that_channel(self):
        """Handover and hot lead senders pass ``{"channel_id": ...}``: the template is looked up and
        set up on that channel, never on the primary one."""
        conn = _connect()
        with conn, conn.cursor() as cursor:
            cursor.execute(
                "insert into public.tenant_channels (tenant_id, phone_number_id, waba_id, status, "
                "is_default) values (%s, %s, %s, 'active', false) returning id",
                (TENANT_TWO_ID, "6" + self.suffix, "9" + self.waba))
            second = str(cursor.fetchone()[0])
        conn.close()
        sending = {"credentials_ref": None, "channel_id": second}
        try:
            self.assertEqual(starter_templates.ensure_staff_alert(self.settings, TENANT_TWO_ID,
                                                                  channel=sending)["outcome"], "submitted")
            conn = _connect()
            with conn, conn.cursor() as cursor:
                cursor.execute("select channel_id::text from public.whatsapp_templates "
                               "where tenant_id = %s and name = 'staff_alert'", (TENANT_TWO_ID,))
                self.assertEqual([r[0] for r in cursor.fetchall()], [second])
                cursor.execute("update public.whatsapp_templates set status = 'approved', "
                               "meta_template_id = '5550003', meta_status = 'APPROVED', "
                               "meta_category = 'UTILITY' where tenant_id = %s", (TENANT_TWO_ID,))
            conn.close()
            self.assertEqual(starter_templates.staff_alert_template(self.settings, TENANT_TWO_ID,
                                                                    sending)["name"], "staff_alert")
            self.assertIsNone(starter_templates.staff_alert_template(self.settings, TENANT_TWO_ID))
        finally:
            conn = _connect()
            with conn, conn.cursor() as cursor:
                cursor.execute("delete from public.whatsapp_template_events where tenant_id = %s", (TENANT_TWO_ID,))
                cursor.execute("delete from public.whatsapp_templates where tenant_id = %s", (TENANT_TWO_ID,))
                cursor.execute("delete from public.tenant_channels where id = %s", (second,))
            conn.close()

    def test_the_background_check_runs_at_most_once_an_hour_per_tenant(self):
        with patch.object(starter_templates, "_spawn") as spawn:
            self.assertTrue(starter_templates.ensure_staff_alert_in_background(self.settings, TENANT_TWO_ID))
            self.assertFalse(starter_templates.ensure_staff_alert_in_background(self.settings, TENANT_TWO_ID))
        self.assertEqual(spawn.call_count, 1)

    def test_the_template_values_never_carry_a_full_number_or_a_line_break(self):
        values = staff_alerts.template_values(None, CUSTOMER, "line one\nline two   with   gaps " + "x" * 300)
        self.assertNotIn(CUSTOMER, values["customer_name"])
        self.assertNotIn("\n", values["reason"])
        self.assertNotIn("  ", values["reason"])
        self.assertLessEqual(len(values["reason"]), 120)


class FailedDeliveryTests(_AlertCase):
    def status_webhook(self, message_id, status="failed"):
        from platform_admin.routes import _apply_delivery_statuses  # noqa: PLC0415
        _apply_delivery_statuses(self.settings, [{
            "phone_number_id": CHANNEL_PHONE_ID, "provider_message_id": message_id, "status": status,
            "error_code": "131047", "error_message": "Re-engagement message", "biz_opaque_callback_data": ""}])

    def test_a_failed_delivery_status_marks_the_request_failed_with_the_reason(self):
        self.tap("wamid.tap-1")
        self.assertEqual(self.only_request()["status"], "notified")
        self.status_webhook(self.sent_ids[0])
        row = self.only_request()
        self.assertEqual(row["status"], "failed")
        self.assertIn("131047", row["notification_error"])
        self.assertIn("not delivered", row["notification_error"])
        shown = handover_service.describe(row)
        self.assertTrue(shown["alert_undelivered"])
        from tests.saas_test_support import TENANT_ONE_ID  # noqa: PLC0415
        request = handover_store.open_request_for_conversation(
            TENANT_TWO_ID, str(self.conversation["id"]), self.settings.app_database_url)
        self.assertIn("131047", request["alert_error"])
        self.assertEqual(request["reason"], row["reason"])
        self.assertIsNone(handover_store.open_request_for_conversation(     # another business sees nothing
            TENANT_ONE_ID, str(self.conversation["id"]), self.settings.app_database_url))

    def test_a_status_for_some_other_message_changes_nothing(self):
        self.tap("wamid.tap-1")
        self.status_webhook("wamid.unknown")
        self.assertEqual(self.only_request()["status"], "notified")

    def test_a_non_failed_status_changes_nothing(self):
        self.tap("wamid.tap-1")
        self.status_webhook(self.sent_ids[0], status="delivered")
        self.assertEqual(self.only_request()["status"], "notified")

    def test_an_older_alert_failing_after_a_re_alert_does_not_mark_the_request(self):
        self.tap("wamid.tap-1")
        self.age_alert(45)
        self.tap("wamid.tap-2")
        self.status_webhook(self.sent_ids[0])
        self.assertEqual(self.only_request()["status"], "notified")

    def test_a_resolved_request_stays_resolved(self):
        self.tap("wamid.tap-1")
        row = self.only_request()
        handover_store.set_status(TENANT_TWO_ID, str(row["id"]), "resolved", self.settings.app_database_url)
        self.status_webhook(self.sent_ids[0])
        self.assertEqual(self.only_request()["status"], "resolved")

    def test_the_notification_text_never_shows_internal_bookkeeping(self):
        self.tap("wamid.tap-1")
        text = handover_service.notification_text("Test Bakery", self.only_request())
        self.assertNotIn("_alert", text)
        self.assertNotIn("wamid", text)


class InboxRouteTests(_InboxTestCase):
    """Staff reply / resume from the inbox resolve the customer's open requests."""

    def setUp(self):
        super().setUp()
        with self.client.session_transaction() as session:
            session["csrf_token"] = "tok"

    def test_resuming_the_ai_resolves_the_open_requests(self):
        with self._member(), patch(
            "platform_admin.routes.tenant_dashboard.conversation_control.set_mode", return_value="changed"
        ), patch("platform_admin.routes.tenant_dashboard.handover_service.auto_resolve") as resolve:
            response = self.client.post(f"/t/{TENANT_A}/inbox/{CONV_A}/mode",
                                        data={"mode": "ai_active", "confirm": "yes", "csrf_token": "tok"})
        self.assertEqual(response.status_code, 302)
        resolve.assert_called_once()
        self.assertEqual(resolve.call_args.args[2], CONV_A)

    def test_taking_over_alone_does_not_resolve(self):
        with self._member(), patch(
            "platform_admin.routes.tenant_dashboard.conversation_control.set_mode", return_value="changed"
        ), patch("platform_admin.routes.tenant_dashboard.handover_service.auto_resolve") as resolve:
            self.client.post(f"/t/{TENANT_A}/inbox/{CONV_A}/mode",
                             data={"mode": "human", "csrf_token": "tok"})
        resolve.assert_not_called()

    def _reply(self, kind):
        app = create_app(Settings(secret_key="s" * 40, cookie_secure=False, whatsapp_send_enabled=True),
                         authenticator=_AcceptAll())
        client = app.test_client()
        with client.session_transaction() as session:
            session.update(t_user_id=str(uuid.uuid4()), t_email="m@example.test", t_exp=2**40, csrf_token="tok")
        conversation = {"id": CONV_A, "tenant_id": TENANT_A, "customer_id": str(uuid.uuid4()),
                        "channel_id": str(uuid.uuid4()), "status": "open", "assigned_to": None,
                        "created_at": "2026-01-01"}
        outcome = outbound_dispatch.DispatchOutcome(kind, wamid="wamid.1" if kind == "sent" else None)
        base = "platform_admin.routes.tenant_dashboard."
        with patch("saas.tenant_membership.membership_for", return_value={"role": "staff"}), \
                patch(base + "customers_service.get_conversation", return_value=conversation), \
                patch(base + "customers_service.get_customer", return_value={"id": "c", "wa_id": "15550001"}), \
                patch(base + "whatsapp_service.get_channel",
                      return_value={"phone_number_id": "p", "credentials_ref": None}), \
                patch(base + "customers_service.add_staff_reply", return_value={"id": "row-1"}), \
                patch(base + "outbound_dispatch.dispatch_reply", return_value=outcome), \
                patch(base + "handover_service.auto_resolve") as resolve:
            client.post(f"/t/{TENANT_A}/inbox/{CONV_A}/reply", data={"text": "hello", "csrf_token": "tok"})
        return resolve

    def test_a_staff_reply_that_was_sent_resolves_the_open_requests(self):
        resolve = self._reply("sent")
        resolve.assert_called_once()
        self.assertEqual(resolve.call_args.args[2], CONV_A)

    def test_a_reply_that_failed_to_send_resolves_nothing(self):
        self._reply("failed").assert_not_called()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
