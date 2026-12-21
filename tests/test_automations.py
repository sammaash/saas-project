"""Messaging automations (0057): quotation follow-ups, restock notifications, one-click
template assignment and the Automations page.

Unit tests need no database. The database tests run the real services, routes, RLS, send
gate and dispatch boundary against the local test database with a synthetic channel,
customers, products and quotations; only the final HTTPS call to Meta is replaced, so
nothing leaves the machine. Numbers are fictional (555 range).
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import time
import unittest
import uuid
from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock, patch

from platform_admin.app import create_app
from platform_admin import config as config_module
from platform_admin.config import Settings
from platform_admin.services import automation_pump
from platform_admin.services import automations as am
from platform_admin.services import customers as customer_service
from platform_admin.services import message_templates as mt
from platform_admin.services import outbound_dispatch
from platform_admin.services import quotation_followups as qf
from platform_admin.services import restock as rs
from platform_admin.services import whatsapp
from platform_admin.services.validation import ServiceError
import tests.test_messaging_consent as consent_tests
from tests.saas_test_support import (
    TENANT_ONE_ID,
    TENANT_TWO_ID,
    SaasDatabaseTestCase,
    _connect,
    app_backend_test_url,
)

OWNER = "bbbbbbbb-0000-4000-8000-000000000001"
DAYTIME = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)   # 12:00 in Nairobi
NIGHT = datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)    # 23:00 in Nairobi


@contextlib.contextmanager
def as_superuser():
    conn = _connect()
    try:
        with conn.cursor() as cursor:
            yield cursor
        conn.commit()
    finally:
        conn.close()


TEMPLATE = {"id": "t1", "name": "x", "language": "en", "category": "MARKETING",
            "meta_category": None, "status": "approved", "meta_status": "APPROVED",
            "channel_id": "c1", "header_text": None, "footer_text": None,
            "body_text": "Hi {{customer_name}}, {{product_name}} is back."}


# --------------------------------------------------------------------------- unit
class UnitTests(unittest.TestCase):
    def test_buttons_round_trip_and_fit_meta_limits(self):
        sub = str(uuid.uuid4())
        buttons = rs.offer_buttons(sub) + rs.cancel_button(sub)
        self.assertEqual([rs.parse_button(b["id"]) for b in buttons],
                         [("yes", sub), ("no", sub), ("cancel", sub)])
        for b in buttons:
            self.assertLessEqual(len(b["title"]), 20)
            self.assertLessEqual(len(b["id"]), 256)
        for bad in ("restock.v1.yes.x", "restock.v2.yes." + sub, "consent.v1.yes", None,
                    "restock.v1.delete." + sub):
            self.assertIsNone(rs.parse_button(bad))

    def test_restock_blocker_is_product_consent_not_marketing_consent(self):
        sub = {"status": "sending", "consented_at": DAYTIME, "evidence_message_id": "wamid.tap"}
        ok = dict(TEMPLATE, channel_id="c1")
        self.assertIsNone(rs.restock_send_blocker(ok, channel_id="c1", opted_out=False,
                                                  subscription=sub))
        cases = {
            "opted_out": ({}, {"opted_out": True}, {}),
            "no_consent": ({}, {}, {"evidence_message_id": None}),
            "template_unavailable": ({"meta_status": "PAUSED"}, {}, {}),
        }
        for expected, (template_change, kwargs, sub_change) in cases.items():
            with self.subTest(expected=expected):
                self.assertEqual(rs.restock_send_blocker(
                    {**ok, **template_change}, channel_id="c1",
                    opted_out=kwargs.get("opted_out", False),
                    subscription={**sub, **sub_change}), expected)
        self.assertEqual(rs.restock_send_blocker(ok, channel_id="other", opted_out=False,
                                                 subscription=sub), "template_unavailable")
        self.assertEqual(rs.restock_send_blocker(ok, channel_id="c1", opted_out=False,
                                                 subscription={**sub, "status": "subscribed"}),
                         "no_consent")

    def test_template_problems(self):
        self.assertEqual(am.template_problems(TEMPLATE, "restock", {"c1"}), [])
        self.assertTrue(am.template_problems({**TEMPLATE, "status": "pending"}, "restock", {"c1"}))
        self.assertTrue(am.template_problems({**TEMPLATE, "meta_status": "PAUSED"}, "restock",
                                             {"c1"}))
        self.assertTrue(am.template_problems(TEMPLATE, "restock", {"c2"}))
        # {{product_name}} is not something a quotation reminder can fill
        problems = am.template_problems(TEMPLATE, "quotation_followup", {"c1"})
        self.assertIn("{{product_name}}", " ".join(problems))

    def test_texts_and_names(self):
        self.assertIn("Q-12", qf.step_text("Amina", "Q-12"))
        self.assertEqual(am.first_name("Amina Wanjiru"), "Amina")
        self.assertEqual(am.first_name("customer"), "there")
        self.assertEqual(am.first_name(None), "there")

    def test_restock_state(self):
        self.assertEqual(am.restock_state({"enabled": False}), "Off")
        self.assertEqual(am.restock_state({"enabled": True, "template": None}),
                         "Waiting for a template")
        self.assertEqual(am.restock_state({"enabled": True, "template": {"status": "pending"}}),
                         "Waiting for Meta approval")
        self.assertEqual(am.restock_state({"enabled": True, "template": TEMPLATE,
                                           "template_problems": ["x"]}), "Paused due to an issue")
        self.assertEqual(am.restock_state({"enabled": True, "template": TEMPLATE,
                                           "template_problems": []}), "Ready")

    def test_sender_is_off_by_default_and_needs_sending_enabled(self):
        base = Settings(secret_key="k" * 40)
        self.assertFalse(base.messaging_automations_enabled)
        self.assertFalse(automation_pump.enabled(base))
        self.assertFalse(automation_pump.enabled(Settings(secret_key="k" * 40,
                                                          messaging_automations_enabled=True)))
        self.assertTrue(automation_pump.enabled(Settings(
            secret_key="k" * 40, messaging_automations_enabled=True, whatsapp_send_enabled=True)))
        self.assertIsNone(automation_pump.start(base))
        self.assertTrue(config_module._flag({"X": "1"}, "X"))  # noqa: SLF001
        self.assertFalse(config_module._flag({"X": "true"}, "X"))  # noqa: SLF001 - only "1"

    def test_pump_pacing(self):
        r = qf.Result
        self.assertEqual(automation_pump.next_delay([r(None, "idle")]), automation_pump.IDLE_SECONDS)
        self.assertEqual(automation_pump.next_delay([r("a", "sent"), r(None, "idle")]),
                         automation_pump.BUSY_SECONDS)
        self.assertEqual(automation_pump.next_delay([r(None, "error")]),
                         automation_pump.ERROR_SECONDS)

    def test_offer_and_schedule_do_nothing_while_the_sender_is_off(self):
        settings = Settings(secret_key="k" * 40, app_database_url="postgresql://never@127.0.0.1:1/x")
        self.assertEqual(qf.schedule(settings, TENANT_TWO_ID, quotation_id="q", conversation_id="c",
                                     customer_id="u", channel_id="ch"), 0)
        self.assertIsNone(rs.maybe_offer(settings, TENANT_TWO_ID, conversation={"id": "c"},
                                         customer={"id": "u"}, channel={}, channel_id="ch",
                                         phone_number_id="p", customer_key="k", text="cake",
                                         dispatch=Mock(), send_buttons=Mock()))


# --------------------------------------------------------------------------- database
class AutomationDatabaseCase(SaasDatabaseTestCase):
    """Synthetic channel + customer + conversation on tenant two; Meta is faked."""

    def setUp(self):
        self.settings = Settings(
            secret_key="k" * 40, cookie_secure=False, app_database_url=app_backend_test_url(),
            platform_database_url="postgresql://saas_platform_admin@127.0.0.1:1/never",
            whatsapp_verify_token="v", whatsapp_app_secret="app-secret",
            whatsapp_send_enabled=True, messaging_automations_enabled=True)
        suffix = str(uuid.uuid4().int)[:9]
        self.suffix = suffix
        self.phone_number_id = "9" + suffix
        self.wa_id = "1555" + suffix[:7]
        self.products: list[str] = []
        self.templates: list[str] = []
        self.quotations: list[str] = []
        with as_superuser() as cursor:
            self._reset_tenant(cursor)
            cursor.execute(
                "insert into public.tenant_channels (tenant_id, phone_number_id, status, "
                "is_default) values (%s, %s, 'active', false) returning id",
                (TENANT_TWO_ID, self.phone_number_id))
            self.channel_id = str(cursor.fetchone()[0])
        self.addCleanup(self._cleanup)
        # T1060: a tenant created after migration 0076 starts with the out-of-stock switch ON.
        # These tests model an existing tenant (OFF until its owner switches it on); the T1060
        # tests move this marker themselves.
        with as_superuser() as cursor:
            cursor.execute("select applied_at from public.stockout_rollout")
            rollout_before = cursor.fetchone()[0]
            cursor.execute("update public.stockout_rollout set applied_at = 'infinity'")
        self.addCleanup(self._restore_rollout, rollout_before)
        self.customer = customer_service.get_or_create_customer(
            self.settings, TENANT_TWO_ID, self.channel_id, self.wa_id)
        with as_superuser() as cursor:
            cursor.execute("update public.customers set name = 'Amina Wanjiru' where id = %s",
                           (str(self.customer["id"]),))
        self.conversation = customer_service.get_or_create_conversation(
            self.settings, TENANT_TWO_ID, self.customer["id"], self.channel_id)
        self.customer_id = str(self.customer["id"])
        self.conversation_id = str(self.conversation["id"])
        self.sent: list[dict] = []
        self.meta_error: Exception | None = None
        self.before_meta = None
        for target, attr, kwargs in (
            (whatsapp, "_open_json", {"side_effect": self._fake_meta}),
            (whatsapp, "access_token", {"return_value": "test-token"}),
        ):
            patcher = patch.object(target, attr, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    # ---- fixtures
    @staticmethod
    def _restore_rollout(value):
        with as_superuser() as cursor:
            cursor.execute("update public.stockout_rollout set applied_at = %s", (value,))

    @staticmethod
    def _reset_tenant(cursor):
        for sql in ("delete from public.automation_events where tenant_id = %s",
                    "delete from public.quotation_followups where tenant_id = %s",
                    "delete from public.restock_subscriptions where tenant_id = %s",
                    "delete from public.messaging_automations where tenant_id = %s"):
            cursor.execute(sql, (TENANT_TWO_ID,))

    def _cleanup(self):
        with as_superuser() as cursor:
            self._reset_tenant(cursor)
            cursor.execute("delete from public.orders where tenant_id = %s and whatsapp_wa_id = %s",
                           (TENANT_TWO_ID, self.wa_id))
            cursor.execute("delete from public.quotations where id = any(%s::uuid[])",
                           (self.quotations,))
            cursor.execute("delete from public.product_variants where product_id = any(%s::uuid[])",
                           (self.products,))
            cursor.execute("delete from public.products where id = any(%s::uuid[])",
                           (self.products,))
            for sql in (
                "delete from public.customer_messaging_consents where customer_id = %s",
                "delete from public.conversation_control_events where conversation_id in "
                "(select id from public.conversations where customer_id = %s)",
            ):
                cursor.execute(sql, (self.customer_id,))
            for sql in ("delete from public.messages where channel_id = %s",
                        "delete from public.conversations where channel_id = %s",
                        "delete from public.whatsapp_webhook_events where channel_id = %s",
                        "delete from public.whatsapp_template_events where template_id in "
                        "(select id from public.whatsapp_templates where channel_id = %s)",
                        "delete from public.whatsapp_templates where channel_id = %s"):
                cursor.execute(sql, (self.channel_id,))
            cursor.execute("delete from public.customers where id = %s", (self.customer_id,))
            cursor.execute("delete from public.tenant_channels where id = %s", (self.channel_id,))

    def _fake_meta(self, request):
        if self.before_meta is not None:
            self.before_meta()
        if self.meta_error is not None:
            raise self.meta_error
        self.sent.append(json.loads(request.data))
        return {"messages": [{"id": f"wamid.AU{self.suffix}{len(self.sent)}"}]}

    def _enable(self, kind, **values):
        row = {"enabled": True, **values}
        with as_superuser() as cursor:
            cols = ", ".join(row)
            cursor.execute(
                f"insert into public.messaging_automations (tenant_id, kind, {cols}) values "
                f"(%s, %s, {', '.join(['%s'] * len(row))}) on conflict (tenant_id, kind) do update "
                "set " + ", ".join(f"{c} = excluded.{c}" for c in row),
                (TENANT_TWO_ID, kind, *row.values()))

    def _template(self, body, *, category="UTILITY", status="approved", meta_status="APPROVED",
                  channel_id=None, tenant=TENANT_TWO_ID):
        names = mt.placeholders(body)
        variables = [{"name": n, "example": "x"} for n in names]
        template = {"name": f"t_{uuid.uuid4().hex[:8]}", "language": "en", "category": category,
                    "header_text": None, "body_text": body, "footer_text": None,
                    "variables": variables, "channel_id": channel_id or self.channel_id}
        digest = mt.content_hash(template)
        with as_superuser() as cursor:
            cursor.execute(
                "insert into public.whatsapp_templates (tenant_id, channel_id, name, language, "
                "category, header_text, body_text, variables, status, meta_template_id, "
                "meta_status, content_hash, approved_hash, approved_by, approved_at) values "
                "(%s, %s, %s, 'en', %s, null, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, now()) "
                "returning id",
                (tenant, template["channel_id"], template["name"], category, body,
                 json.dumps(variables), status, str(uuid.uuid4().int)[:15], meta_status, digest,
                 digest, OWNER))
            template_id = str(cursor.fetchone()[0])
        self.templates.append(template_id)
        return template_id

    def _inbound(self, minutes_ago, *, text="hello", payload=None, message_type="text"):
        with as_superuser() as cursor:
            cursor.execute(
                "insert into public.messages (tenant_id, channel_id, conversation_id, direction, "
                "sender_type, provider_message_id, message_type, body_text, payload, created_at, "
                "received_at) values (%s, %s, %s, 'inbound', 'customer', %s, %s, %s, %s::jsonb, "
                "now() - make_interval(mins => %s), now() - make_interval(mins => %s))",
                (TENANT_TWO_ID, self.channel_id, self.conversation_id,
                 f"wamid.in{uuid.uuid4().hex[:10]}", message_type, text,
                 json.dumps(payload or {}), minutes_ago, minutes_ago))

    def _consent(self, category, status):
        with as_superuser() as cursor:
            cursor.execute("insert into public.customer_messaging_consents (tenant_id, customer_id, "
                           "category, status, source) values (%s, %s, %s, %s, 'test')",
                           (TENANT_TWO_ID, self.customer_id, category, status))

    def _mode(self, mode):
        with as_superuser() as cursor:
            cursor.execute("update public.conversations set ai_mode = %s where id = %s",
                           (mode, self.conversation_id))

    def _dispatch(self):
        return outbound_dispatch.dispatch_reply

    def _events(self, kind=None):
        with as_superuser() as cursor:
            cursor.execute("select kind, event, reason from public.automation_events "
                           "where tenant_id = %s order by id", (TENANT_TWO_ID,))
            return [r for r in cursor.fetchall() if kind is None or r[0] == kind]

    def _attention(self, kind):
        with as_superuser() as cursor:
            cursor.execute("select attention from public.messaging_automations where tenant_id = %s "
                           "and kind = %s", (TENANT_TWO_ID, kind))
            row = cursor.fetchone()
            return row[0] if row else None


class QuotationFollowupTests(AutomationDatabaseCase):
    def _quotation(self, *, status="issued", expiry=None, minutes_ago=10):
        with as_superuser() as cursor:
            cursor.execute(
                "insert into public.quotations (tenant_id, quotation_number, customer_name, "
                "issue_date, expiry_date, currency, subtotal, total, tax_treatment, status, "
                "source, customer_wa_id, created_at) values (%s, %s, 'Amina', current_date, %s, "
                "'KES', 4500, 4500, 'exempt', %s, 'whatsapp', %s, "
                "now() - make_interval(mins => %s)) returning id",
                (TENANT_TWO_ID, f"Q-{uuid.uuid4().hex[:6]}", expiry or date.today() + timedelta(days=14),
                 status, self.wa_id, minutes_ago))
            quotation_id = str(cursor.fetchone()[0])
        self.quotations.append(quotation_id)
        return quotation_id

    def _schedule(self, quotation_id):
        return qf.schedule(self.settings, TENANT_TWO_ID, quotation_id=quotation_id,
                           conversation_id=self.conversation_id, customer_id=self.customer_id,
                           channel_id=self.channel_id)

    def _due(self, step):
        with as_superuser() as cursor:
            cursor.execute("update public.quotation_followups set anchor_at = now() - interval "
                           "'5 minutes', due_at = now() - interval '1 minute' "
                           "where tenant_id = %s and step = %s and status = 'scheduled'",
                           (TENANT_TWO_ID, step))

    def _rows(self):
        with as_superuser() as cursor:
            cursor.execute("select step, status, reason, message_id from public.quotation_followups "
                           "where tenant_id = %s order by step", (TENANT_TWO_ID,))
            return cursor.fetchall()

    def _send(self, now=DAYTIME, dispatch=None):
        return qf.send_next(self.settings, TENANT_TWO_ID, send_text=whatsapp.send_text,
                            send_template=whatsapp.send_template,
                            dispatch=dispatch or self._dispatch(), now=now)

    def _ready(self, **settings):
        """Enabled, quotation delivered 10 minutes ago, customer wrote 15 minutes ago."""
        self._enable("quotation_followup", **settings)
        self._inbound(15)
        quotation_id = self._quotation()
        self.assertEqual(self._schedule(quotation_id), 2 if settings.get("second_enabled", True)
                         else 1)
        return quotation_id

    # ---- scheduling
    def test_nothing_is_scheduled_while_the_automation_is_off(self):
        self.assertEqual(self._schedule(self._quotation()), 0)
        self.assertEqual(self._rows(), [])

    def test_scheduling_is_idempotent(self):
        quotation_id = self._ready()
        self.assertEqual(self._schedule(quotation_id), 0)   # a replayed webhook
        self.assertEqual([r[:2] for r in self._rows()], [(1, "scheduled"), (2, "scheduled")])

    def test_second_step_is_not_scheduled_when_switched_off(self):
        self._ready(second_enabled=False)
        self.assertEqual([r[:2] for r in self._rows()], [(1, "scheduled")])

    def test_not_due_yet_sends_nothing(self):
        self._ready()
        self.assertEqual(self._send().outcome, "idle")
        self.assertEqual(self.sent, [])

    # ---- step 1
    def test_first_follow_up_is_sent_inside_the_window_once(self):
        self._ready()
        self._due(1)
        result = self._send()
        self.assertEqual(result.outcome, "sent")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["type"], "text")
        self.assertIn("Hi Amina", self.sent[0]["text"]["body"])
        self.assertEqual(self._send().outcome, "idle")          # never twice
        self.assertEqual(len(self.sent), 1)
        step1 = self._rows()[0]
        self.assertEqual(step1[1], "sent")
        with as_superuser() as cursor:
            cursor.execute("select payload ->> 'kind', provider_message_id, sender_type "
                           "from public.messages where id = %s", (step1[3],))
            kind, wamid, sender = cursor.fetchone()
        self.assertEqual((kind, sender), ("quotation_followup", "assistant"))
        self.assertTrue(wamid.startswith("wamid.AU"))

    def test_window_closed_skips_step_one_but_keeps_step_two(self):
        self._enable("quotation_followup")
        self._inbound(24 * 60 - 10)     # window closes in 10 minutes: inside the margin
        self._schedule(self._quotation())
        self._due(1)
        result = self._send()
        self.assertEqual((result.outcome, result.reason), ("skipped", "window_closed"))
        self.assertEqual([r[1:3] for r in self._rows()],
                         [("skipped", "window_closed"), ("scheduled", None)])
        self.assertEqual(self.sent, [])

    def test_stop_conditions(self):
        cases = {
            "customer_replied": lambda q: self._inbound(1),
            "quotation_cancelled": lambda q: self._sql(
                "update public.quotations set status = 'cancelled' where id = %s", q),
            "quotation_expired": lambda q: self._sql(
                "update public.quotations set expiry_date = current_date - 1, "
                "issue_date = current_date - 20 where id = %s", q),
            "converted": lambda q: self._sql(
                "insert into public.orders (tenant_id, order_number, whatsapp_wa_id, status) "
                "values (%s, %s, %s, 'pending_payment')",
                TENANT_TWO_ID, "O-" + uuid.uuid4().hex[:6], self.wa_id),
            "superseded": lambda q: self._quotation(minutes_ago=1),
            "opted_out": lambda q: self._consent("MARKETING", "opted_out"),
            "staff_handling": lambda q: self._mode("human"),
        }
        for reason, change in cases.items():
            with self.subTest(reason=reason):
                with as_superuser() as cursor:
                    self._reset_tenant(cursor)
                    cursor.execute("delete from public.orders where whatsapp_wa_id = %s", (self.wa_id,))
                    cursor.execute("delete from public.customer_messaging_consents "
                                   "where customer_id = %s", (self.customer_id,))
                    cursor.execute("update public.quotations set status = 'cancelled' "
                                   "where id = any(%s::uuid[])", (self.quotations,))
                    cursor.execute("delete from public.messages where conversation_id = %s",
                                   (self.conversation_id,))
                self._mode("ai_active")
                quotation_id = self._ready()
                change(quotation_id)
                self._due(1)
                result = self._send()
                self.assertEqual((result.outcome, result.reason), ("stopped", reason))
                self.assertEqual([r[1:3] for r in self._rows()],
                                 [("stopped", reason), ("stopped", "sequence_stopped")])
                self.assertEqual(self.sent, [])

    def _sql(self, sql, *params):
        with as_superuser() as cursor:
            cursor.execute(sql, params)

    def test_a_tap_on_our_own_question_is_not_a_reply(self):
        self._ready()
        self._inbound(1, message_type="interactive", text="Yes, keep me posted",
                      payload={"action_id": "consent.v1.yes"})
        self._due(1)
        self.assertEqual(self._send().outcome, "sent")

    def test_quiet_hours_wait_until_morning(self):
        self._ready()
        self._due(1)
        wake = datetime.now(timezone.utc) + timedelta(hours=8)
        with patch.object(qf, "_next_morning", return_value=wake):
            result = self._send(now=NIGHT)
        # 23:00 in Nairobi; 08:00 is within the window (customer wrote 15 minutes ago).
        self.assertEqual((result.outcome, result.reason), ("waiting", "quiet_hours"))
        self.assertEqual(self._rows()[0][1], "scheduled")
        self.assertEqual(self.sent, [])

    def test_a_change_between_claim_and_send_is_caught_by_the_guard(self):
        self._ready()
        self._due(1)
        real = self._dispatch()

        def dispatch(*args, **kwargs):
            self._mode("human")     # staff take over at the last moment
            return real(*args, **kwargs)

        result = self._send(dispatch=dispatch)
        self.assertEqual(result.outcome, "stopped")
        self.assertEqual(self.sent, [])
        with as_superuser() as cursor:
            cursor.execute("select count(*) from public.messages where conversation_id = %s "
                           "and direction = 'outbound' and provider_message_id is not null",
                           (self.conversation_id,))
            self.assertEqual(cursor.fetchone()[0], 0)

    def test_the_guard_rereads_the_database_date_for_expiry(self):
        """The tenant-local date rolls over between the claim and the send: the quotation
        expires at midnight, so the guard (fresh database date, under the lock) stops it."""
        self._enable("quotation_followup")
        self._inbound(15)
        expiry = date.today() + timedelta(days=14)
        self.assertEqual(self._schedule(self._quotation(expiry=expiry)), 2)
        self._due(1)
        claim_day = datetime(expiry.year, expiry.month, expiry.day, 6, 0, tzinfo=timezone.utc)
        clock = Mock(side_effect=[claim_day, claim_day + timedelta(days=1)])
        with patch.object(qf, "db_now", clock):
            result = self._send()
        self.assertEqual(clock.call_count, 2)        # claim, then again under the dispatch lock
        self.assertEqual((result.outcome, result.reason), ("stopped", "quotation_expired"))
        self.assertEqual(self.sent, [])
        self.assertEqual(self._rows()[0][1:3], ("stopped", "quotation_expired"))

    def test_a_meta_failure_is_recorded_and_never_retried(self):
        self._ready()
        self._due(1)
        self.meta_error = ServiceError("WhatsApp rejected the message.", 400)
        result = self._send()
        self.assertIn(result.outcome, ("failed", "unknown"))
        self.meta_error = None
        self.assertEqual(self._send().outcome, "idle")
        self.assertEqual(self.sent, [])

    def test_two_workers_never_send_both_steps_of_one_quotation(self):
        template_id = self._template("Hi {{customer_name}}, about {{quotation_number}}.")
        self._ready(template_id=template_id)
        self._consent("UTILITY", "opted_in")
        self._due(1)
        self._due(2)                      # both due, e.g. after a long quiet-hours wait
        real = self._dispatch()
        inner: list = []

        def dispatch(*args, **kwargs):
            inner.append(self._send())    # a second worker while step 1 is mid-send
            return real(*args, **kwargs)

        self.assertEqual(self._send(dispatch=dispatch).outcome, "sent")
        self.assertEqual(inner[0].outcome, "idle")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual([r[1] for r in self._rows()], ["sent", "scheduled"])

    def test_production_uses_the_database_clock(self):
        self._ready()
        self._due(1)
        wake = datetime.now(timezone.utc) + timedelta(hours=8)
        with patch.object(qf, "db_now", return_value=NIGHT) as clock,                 patch.object(qf, "_next_morning", return_value=wake):
            result = qf.send_next(self.settings, TENANT_TWO_ID, send_text=whatsapp.send_text,
                                  send_template=whatsapp.send_template,
                                  dispatch=self._dispatch())       # no ``now``: DB clock
        self.assertGreaterEqual(clock.call_count, 1)
        self.assertEqual(result.reason, "quiet_hours")

    def test_a_crash_after_saving_the_message_but_before_linking_it(self):
        self._ready()
        self._due(1)
        with as_superuser() as cursor:
            cursor.execute("select id from public.quotation_followups where tenant_id = %s "
                           "and step = 1", (TENANT_TWO_ID,))
            followup_id = str(cursor.fetchone()[0])
            cursor.execute("update public.quotation_followups set status = 'sending', attempted_at = "
                           "now() - interval '30 minutes' where id = %s", (followup_id,))
        orphan = customer_service.save_message(
            self.settings, TENANT_TWO_ID, self.channel_id, self.conversation_id,
            direction="outbound", sender_type="assistant", message_type="text", body_text="x",
            payload={"kind": "quotation_followup", "followup_id": followup_id, "step": 1})
        self.assertEqual(self._send().outcome, "sent")        # released, then sent once
        self.assertEqual(len(self.sent), 1)
        with as_superuser() as cursor:
            cursor.execute("select delivery_status, error_code from public.messages where id = %s",
                           (str(orphan["id"]),))
            self.assertEqual(cursor.fetchone(), ("failed", "automation_abandoned"))

    def test_a_crash_after_linking_is_unknown_and_never_resent(self):
        self._ready()
        self._due(1)
        with as_superuser() as cursor:
            cursor.execute("select id from public.quotation_followups where tenant_id = %s "
                           "and step = 1", (TENANT_TWO_ID,))
            followup_id = str(cursor.fetchone()[0])
        linked = customer_service.save_message(
            self.settings, TENANT_TWO_ID, self.channel_id, self.conversation_id,
            direction="outbound", sender_type="assistant", message_type="text", body_text="x",
            payload={"kind": "quotation_followup", "followup_id": followup_id, "step": 1})
        self._sql("update public.quotation_followups set status = 'sending', message_id = %s, "
                  "attempted_at = now() - interval '30 minutes' where id = %s",
                  str(linked["id"]), followup_id)
        self._send()
        self.assertEqual(self._rows()[0][1:3], ("unknown", None))
        self.assertEqual(self.sent, [])

    def test_a_stale_worker_whose_claim_was_released_cannot_link_or_send(self):
        """Worker A stalls after its claim for longer than STUCK_CLAIM_MINUTES; worker B
        releases the claim, re-claims and sends. A's late link is refused (fenced by the
        claim token), its message row is abandoned and nothing is sent twice."""
        self._ready()
        self._due(1)
        real_save = customer_service.save_message
        inner: list = []
        started: list = []

        def slow_save(*args, **kwargs):
            if not started:                       # worker A, after its claim committed
                started.append(1)
                self._sql("update public.quotation_followups set attempted_at = now() - "
                          "interval '30 minutes' where tenant_id = %s and step = 1",
                          TENANT_TWO_ID)
                inner.append(self._send())      # worker B: release, re-claim, send
            return real_save(*args, **kwargs)

        with patch.object(customer_service, "save_message", slow_save):
            outer = self._send()
        self.assertEqual(inner[0].outcome, "sent")
        self.assertEqual((outer.outcome, outer.reason), ("stopped", qf.CLAIM_LOST))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self._rows()[0][1], "sent")
        with as_superuser() as cursor:
            cursor.execute("select count(*) from public.messages where conversation_id = %s "
                           "and direction = 'outbound' and error_code = 'automation_abandoned'",
                           (self.conversation_id,))
            self.assertEqual(cursor.fetchone()[0], 1)

    def test_a_claim_taken_over_before_the_send_is_refused_by_the_guard(self):
        self._ready()
        self._due(1)
        real = self._dispatch()

        def dispatch(*args, **kwargs):
            # The claim changed hands after the link (different token): not ours any more.
            self._sql("update public.quotation_followups set attempted_at = attempted_at - "
                      "interval '1 hour' where tenant_id = %s and step = 1", TENANT_TWO_ID)
            return real(*args, **kwargs)

        result = self._send(dispatch=dispatch)
        self.assertEqual((result.outcome, result.reason), ("stopped", qf.CLAIM_LOST))
        self.assertEqual(self.sent, [])
        self.assertEqual(self._rows()[0][1], "sending")   # left to its owner, not settled

    def test_a_stuck_claim_without_a_message_is_released(self):
        self._ready()
        self._due(1)
        self._sql("update public.quotation_followups set status = 'sending', attempted_at = "
                  "now() - interval '30 minutes' where tenant_id = %s and step = 1", TENANT_TWO_ID)
        self.assertEqual(self._send().outcome, "sent")
        self.assertEqual(len(self.sent), 1)

    # ---- step 2
    def _step_two_due(self, *, window_closed=True):
        self._sql("update public.quotation_followups set status = 'sent', settled_at = now() "
                  "where tenant_id = %s and step = 1", TENANT_TWO_ID)
        if window_closed:   # as in reality: step 2 comes after the customer's 24-hour window
            self._sql("update public.messages set created_at = created_at - interval '2 days' "
                      "where tenant_id = %s and direction = 'inbound'", TENANT_TWO_ID)
        self._due(2)

    def test_second_step_waits_while_the_window_is_open(self):
        """A consent tap reopens the window without stopping the sequence: the template
        reminder waits until the window has closed (database clock), then goes out."""
        template_id = self._template("Hi {{customer_name}}, about {{quotation_number}}.")
        self._ready(template_id=template_id)
        self._consent("UTILITY", "opted_in")
        self._step_two_due(window_closed=False)     # the customer wrote 15 minutes ago
        result = self._send()
        self.assertEqual((result.outcome, result.reason), ("waiting", "window_open"))
        self.assertEqual(self.sent, [])
        with as_superuser() as cursor:
            cursor.execute("select f.due_at > now() + interval '23 hours', f.status "
                           "from public.quotation_followups f where f.tenant_id = %s "
                           "and f.step = 2", (TENANT_TWO_ID,))
            self.assertEqual(cursor.fetchone(), (True, "scheduled"))
        self._step_two_due()                        # 2 days later: window closed
        self.assertEqual(self._send().outcome, "sent")
        self.assertEqual(self.sent[-1]["type"], "template")

    def test_a_tap_between_claim_and_send_makes_step_two_wait(self):
        """The guard re-checks the window under the dispatch lock: a consent tap that
        reopens it after the claim stops the template send and re-schedules the step."""
        template_id = self._template("Hi {{customer_name}}, about {{quotation_number}}.")
        self._ready(template_id=template_id)
        self._consent("UTILITY", "opted_in")
        self._step_two_due()                        # window closed at claim time
        real = self._dispatch()

        def dispatch(*args, **kwargs):
            self._inbound(0, message_type="interactive", text="Yes",
                          payload={"action_id": "consent.v1.yes"})   # the tap lands now
            return real(*args, **kwargs)

        result = self._send(dispatch=dispatch)
        self.assertEqual((result.outcome, result.reason), ("waiting", qf.WINDOW_OPEN))
        self.assertEqual(self.sent, [])
        with as_superuser() as cursor:
            cursor.execute("select status, message_id, attempted_at, due_at > now() + interval "
                           "'23 hours' from public.quotation_followups where tenant_id = %s "
                           "and step = 2", (TENANT_TWO_ID,))
            self.assertEqual(cursor.fetchone(), ("scheduled", None, None, True))
            cursor.execute("select count(*) from public.messages where tenant_id = %s and "
                           "direction = 'outbound' and provider_message_id is not null "
                           "and payload ->> 'kind' = 'quotation_followup'", (TENANT_TWO_ID,))
            self.assertEqual(cursor.fetchone()[0], 0)

    def test_second_step_without_a_template_is_skipped_and_the_owner_told(self):
        self._ready()
        self._step_two_due()
        result = self._send()
        self.assertEqual((result.outcome, result.reason), ("skipped", "template_unavailable"))
        self.assertTrue(self._attention("quotation_followup"))
        self.assertEqual(self.sent, [])

    def test_second_step_uses_the_approved_template_with_consent(self):
        template_id = self._template("Hi {{customer_name}}, quotation {{quotation_number}} "
                                     "from {{business_name}} is valid until {{expiry_date}}.")
        self._ready(template_id=template_id)
        self._consent("UTILITY", "opted_in")
        self._inbound(48 * 60)     # nothing recent: the window is closed (template is fine)
        self._sql("delete from public.messages where conversation_id = %s and created_at > "
                  "now() - interval '1 hour'", self.conversation_id)
        self._step_two_due()
        result = self._send()
        self.assertEqual(result.outcome, "sent")
        self.assertEqual(self.sent[0]["type"], "template")
        params = self.sent[0]["template"]["components"][0]["parameters"]
        self.assertEqual(params[0]["text"], "Amina")

    def test_second_step_without_consent_is_skipped(self):
        template_id = self._template("Hi {{customer_name}}, about {{quotation_number}}.")
        self._ready(template_id=template_id)
        self._step_two_due()
        result = self._send()
        self.assertEqual((result.outcome, result.reason), ("skipped", "no_consent"))
        self.assertEqual(self.sent, [])

    def test_template_paused_after_assignment_blocks_the_send(self):
        template_id = self._template("Hi {{customer_name}}, about {{quotation_number}}.")
        self._ready(template_id=template_id)
        self._consent("UTILITY", "opted_in")
        self._step_two_due()
        self._sql("update public.whatsapp_templates set status = 'paused', meta_status = 'PAUSED' where id = %s",
                  template_id)
        result = self._send()
        self.assertEqual(result.reason, "template_unavailable")
        self.assertTrue(self._attention("quotation_followup"))
        self.assertEqual(self.sent, [])

    def test_template_paused_between_claim_and_send_is_caught_by_the_guard(self):
        template_id = self._template("Hi {{customer_name}}, about {{quotation_number}}.")
        self._ready(template_id=template_id)
        self._consent("UTILITY", "opted_in")
        self._step_two_due()
        real = self._dispatch()

        def dispatch(*args, **kwargs):
            self._sql("update public.whatsapp_templates set status = 'paused', meta_status = 'PAUSED' where id = %s",
                      template_id)
            return real(*args, **kwargs)

        result = self._send(dispatch=dispatch)
        self.assertEqual((result.outcome, result.reason), ("skipped", "template_unavailable"))
        self.assertEqual(self.sent, [])

    # ---- isolation and the pump
    def test_other_tenants_cannot_see_follow_ups(self):
        self._ready()
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415

        with tenant_transaction(TENANT_ONE_ID, self.settings.app_database_url) as cursor:
            cursor.execute("select count(*) from public.quotation_followups")
            self.assertEqual(cursor.fetchone()[0], 0)
            cursor.execute("select count(*) from public.automation_events")
            self.assertEqual(cursor.fetchone()[0], 0)

    def test_pump_finds_due_tenants_and_sends(self):
        self._ready()
        self.assertNotIn(TENANT_TWO_ID, automation_pump.due_tenants(self.settings))
        self._due(1)
        self.assertIn(TENANT_TWO_ID, automation_pump.due_tenants(self.settings))
        # Quiet hours are judged on the DATABASE clock (patching Python's datetime has no
        # effect there), so this test failed when run in the Nairobi evening. State the
        # premise directly: the pass runs outside quiet hours.
        with patch("platform_admin.services.broadcasts.in_quiet_hours", return_value=False):
            results = automation_pump.run_once(self.settings)
        self.assertIn("sent", {r.outcome for r in results})
        self.assertEqual(len(self.sent), 1)


class RestockTests(AutomationDatabaseCase):
    def setUp(self):
        super().setUp()
        self.product_id = self._product("Red Velvet Cake", "OUT_OF_STOCK")
        self.app = create_app(self.settings, bot_provider=Mock())
        self.client = self.app.test_client()

    def _product(self, name, availability):
        with as_superuser() as cursor:
            cursor.execute("insert into public.products (tenant_id, name) values (%s, %s) "
                           "returning id", (TENANT_TWO_ID, f"{''.join(chr(97 + int(d)) for d in self.suffix[:6]).title()} {name}"))
            product_id = str(cursor.fetchone()[0])
            cursor.execute("insert into public.product_variants (tenant_id, product_id, code, sku, name, "
                           "price, availability) values (%s, %s, %s, %s, 'Standard', 2500, %s)",
                           (TENANT_TWO_ID, product_id, "V" + uuid.uuid4().hex[:8],
                            "SKU" + uuid.uuid4().hex[:8], availability))
        self.products.append(product_id)
        return product_id

    def _product_name(self, product_id=None):
        with as_superuser() as cursor:
            cursor.execute("select name from public.products where id = %s",
                           (product_id or self.product_id,))
            return cursor.fetchone()[0]

    def _availability(self, value, product_id=None):
        self._sql_any("update public.product_variants set availability = %s where product_id = %s",
                      value, product_id or self.product_id)

    def _sql_any(self, sql, *params):
        with as_superuser() as cursor:
            cursor.execute(sql, params)

    def _offer(self, text=None):
        return rs.maybe_offer(
            self.settings, TENANT_TWO_ID, conversation=self.conversation, customer=self.customer,
            channel={"credentials_ref": None}, channel_id=self.channel_id,
            phone_number_id=self.phone_number_id, customer_key=self.wa_id,
            text=text or f"do you have {self._product_name()}?", dispatch=self._dispatch(),
            send_buttons=whatsapp.send_buttons)

    def _subs(self):
        with as_superuser() as cursor:
            cursor.execute("select id, status, reason, blocked_reason, evidence_message_id "
                           "from public.restock_subscriptions where tenant_id = %s "
                           "order by created_at", (TENANT_TWO_ID,))
            return cursor.fetchall()

    def _tap(self, action_id, title, message_id=None, from_wa=None):
        payload = {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
            "metadata": {"phone_number_id": self.phone_number_id},
            "messages": [{"id": message_id or f"wamid.tap{uuid.uuid4().hex[:8]}",
                          "from": from_wa or self.wa_id, "type": "interactive",
                          "interactive": {"type": "button_reply",
                                          "button_reply": {"id": action_id, "title": title}}}],
        }}]}]}
        body = json.dumps(payload).encode()
        signature = hmac.new(b"app-secret", body, hashlib.sha256).hexdigest()
        return self.client.post("/webhooks/whatsapp", data=body,
                                headers={"Content-Type": "application/json",
                                         "X-Hub-Signature-256": f"sha256={signature}"})

    def _subscribe(self):
        self._enable("restock")
        self._inbound(5)
        self.assertEqual(self._offer(), "sent")
        sub_id = str(self._subs()[0][0])
        response = self._tap(f"restock.v1.yes.{sub_id}", "Yes, notify me", "wamid.tap-yes")
        self.assertEqual(response.status_code, 200, response.json)
        return sub_id

    def _send(self, now=DAYTIME, dispatch=None):
        return rs.send_next(self.settings, TENANT_TWO_ID, send_text=whatsapp.send_text,
                            send_template=whatsapp.send_template,
                            dispatch=dispatch or self._dispatch(), now=now)

    # ---- the offer
    def test_no_offer_while_off(self):
        self.assertIsNone(self._offer())
        self.assertEqual(self.sent, [])

    def test_offer_for_an_out_of_stock_product_only_once(self):
        self._enable("restock")
        self.assertEqual(self._offer(), "sent")
        self.assertEqual(self.sent[0]["type"], "interactive")
        ids = [b["reply"]["id"] for b in self.sent[0]["interactive"]["action"]["buttons"]]
        sub_id = str(self._subs()[0][0])
        self.assertEqual(ids, [f"restock.v1.yes.{sub_id}", f"restock.v1.no.{sub_id}"])
        self.assertIsNone(self._offer())                 # already asked
        self.assertEqual(len(self.sent), 1)

    def test_no_offer_for_an_available_product(self):
        self._enable("restock")
        other = self._product("Lemon Drizzle", "IN_STOCK")
        self.assertIsNone(self._offer(text=f"I want {self._product_name(other)}"))
        self.assertEqual(self._subs(), [])

    def test_no_offer_to_a_customer_who_opted_out(self):
        self._enable("restock")
        self._consent("MARKETING", "opted_out")
        self.assertIsNone(self._offer())

    def test_an_undelivered_offer_is_closed(self):
        self._enable("restock")
        self.meta_error = ServiceError("WhatsApp rejected the message.", 400)
        self.assertEqual(self._offer(), "failed")
        self.assertEqual(self._subs()[0][1:3], ("cancelled", "offer_not_delivered"))

    # ---- taps
    def test_yes_records_product_consent_with_evidence(self):
        sub_id = self._subscribe()
        sub = self._subs()[0]
        self.assertEqual(sub[1], "subscribed")
        self.assertEqual(sub[4], "wamid.tap-yes")
        confirmation = self.sent[-1]
        self.assertEqual(confirmation["interactive"]["action"]["buttons"][0]["reply"]["id"],
                         f"restock.v1.cancel.{sub_id}")
        # Product consent is not marketing consent: nothing is written to the consent table.
        with as_superuser() as cursor:
            cursor.execute("select count(*) from public.customer_messaging_consents "
                           "where customer_id = %s", (self.customer_id,))
            self.assertEqual(cursor.fetchone()[0], 0)

    def test_a_repeated_yes_changes_nothing(self):
        sub_id = self._subscribe()
        self._tap(f"restock.v1.yes.{sub_id}", "Yes, notify me", "wamid.tap-yes-2")
        self.assertEqual(self._subs()[0][4], "wamid.tap-yes")

    def test_no_thanks_declines_and_is_not_asked_again(self):
        self._enable("restock")
        self._offer()
        sub_id = str(self._subs()[0][0])
        self._tap(f"restock.v1.no.{sub_id}", "No thanks")
        self.assertEqual(self._subs()[0][1], "declined")
        self.assertIsNone(self._offer())

    def test_customer_can_cancel(self):
        sub_id = self._subscribe()
        self._tap(f"restock.v1.cancel.{sub_id}", "Cancel this alert")
        self.assertEqual(self._subs()[0][1:3], ("cancelled", "customer"))

    def test_taps_count_while_staff_handle_the_chat(self):
        sub_id = self._subscribe()
        self._mode("human")
        response = self._tap(f"restock.v1.cancel.{sub_id}", "Cancel this alert")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._subs()[0][1:3], ("cancelled", "customer"))

    def test_a_tap_on_someone_elses_alert_changes_nothing(self):
        self._enable("restock")
        self._offer()
        sub_id = str(self._subs()[0][0])
        text = rs.handle_tap(self.settings, TENANT_TWO_ID, customer_id=str(uuid.uuid4()),
                             action="yes", subscription_id=sub_id, evidence_message_id="w")
        self.assertIn("no longer available", text)
        self.assertEqual(self._subs()[0][1], "offered")

    def test_staff_can_cancel(self):
        sub_id = self._subscribe()
        rs.cancel_by_staff(self.settings, TENANT_TWO_ID, OWNER, sub_id)
        self.assertEqual(self._subs()[0][1:3], ("cancelled", "staff"))
        with self.assertRaises(ServiceError):
            rs.cancel_by_staff(self.settings, TENANT_TWO_ID, OWNER, sub_id)

    # ---- the notification
    def test_nothing_while_the_product_is_unavailable(self):
        self._subscribe()
        before = len(self.sent)
        self.assertEqual(self._send().outcome, "idle")
        self.assertEqual(len(self.sent), before)

    def test_restock_in_the_window_sends_one_free_message(self):
        self._subscribe()
        before = len(self.sent)
        self._availability("IN_STOCK")
        result = self._send()
        self.assertEqual(result.outcome, "sent")
        self.assertEqual(self.sent[before]["type"], "text")
        self.assertIn("available again", self.sent[before]["text"]["body"])
        self.assertEqual(self._subs()[0][1], "notified")
        self.assertEqual(self._send().outcome, "idle")           # once only
        self._availability("OUT_OF_STOCK")
        self._availability("IN_STOCK")                            # flapping: still once
        self.assertEqual(self._send().outcome, "idle")
        self.assertEqual(len(self.sent), before + 1)

    def _close_window(self):
        self._sql_any("update public.messages set created_at = now() - interval '3 days' "
                      "where conversation_id = %s and direction = 'inbound'", self.conversation_id)

    def test_window_closed_without_a_template_waits_and_tells_the_owner(self):
        self._subscribe()
        before = len(self.sent)
        self._close_window()
        self._availability("IN_STOCK")
        result = self._send()
        self.assertEqual((result.outcome, result.reason), ("held", "template_unavailable"))
        self.assertEqual(self._subs()[0][1:4:2], ("subscribed", "template_unavailable"))
        self.assertTrue(self._attention("restock"))
        self.assertEqual(len(self.sent), before)

    def test_window_closed_with_an_approved_template_needs_no_marketing_opt_in(self):
        sub_id = self._subscribe()
        before = len(self.sent)
        template_id = self._template("Hi {{customer_name}}, {{product_name}} is back at "
                                     "{{business_name}}.", category="MARKETING")
        am.assign_template(self.settings, TENANT_TWO_ID, OWNER, "restock", template_id)
        self._close_window()
        self._availability("IN_STOCK")
        result = self._send()
        self.assertEqual(result.outcome, "sent")
        self.assertEqual(self.sent[before]["type"], "template")
        with as_superuser() as cursor:
            cursor.execute("select payload from public.messages where conversation_id = %s "
                           "and payload ->> 'kind' = 'restock_notice'", (self.conversation_id,))
            payload = cursor.fetchone()[0]
        self.assertEqual(payload["consent_basis"], f"restock_subscription:{sub_id}")
        self.assertEqual(payload["evidence_message_id"], "wamid.tap-yes")

    def test_opt_out_cancels_the_alert(self):
        self._subscribe()
        before = len(self.sent)
        self._consent("MARKETING", "opted_out")
        self._availability("IN_STOCK")
        result = self._send()
        self.assertEqual((result.outcome, result.reason), ("cancelled", "opted_out"))
        self.assertEqual(len(self.sent), before)

    def test_staff_handling_holds_the_alert(self):
        self._subscribe()
        before = len(self.sent)
        self._mode("human")
        self._availability("IN_STOCK")
        result = self._send()
        self.assertEqual((result.outcome, result.reason), ("held", "staff_handling"))
        self.assertEqual(self._subs()[0][1], "subscribed")
        self.assertEqual(len(self.sent), before)

    def test_quiet_hours_hold_the_alert(self):
        self._subscribe()
        before = len(self.sent)
        self._availability("IN_STOCK")
        self.assertEqual(self._send(now=NIGHT).reason, "quiet_hours")
        self.assertEqual(len(self.sent), before)

    def test_out_of_stock_again_between_claim_and_send_is_caught_by_the_guard(self):
        self._subscribe()
        before = len(self.sent)
        self._availability("IN_STOCK")
        real = self._dispatch()

        def dispatch(*args, **kwargs):
            self._availability("OUT_OF_STOCK")
            return real(*args, **kwargs)

        result = self._send(dispatch=dispatch)
        self.assertEqual((result.outcome, result.reason), ("held", "product_unavailable"))
        self.assertEqual(self._subs()[0][1], "subscribed")
        self.assertEqual(len(self.sent), before)

    def test_window_closing_between_claim_and_send_holds_for_a_template(self):
        self._subscribe()
        before = len(self.sent)
        self._availability("IN_STOCK")
        real = self._dispatch()

        def dispatch(*args, **kwargs):
            self._close_window()
            return real(*args, **kwargs)

        result = self._send(dispatch=dispatch)
        self.assertEqual((result.outcome, result.reason), ("held", "window_closed"))
        self.assertEqual(self._subs()[0][1], "subscribed")
        self.assertEqual(len(self.sent), before)
        # The next pass uses the assigned template instead of free text.
        template_id = self._template("Hi {{customer_name}}, {{product_name}} is back.",
                                     category="MARKETING")
        am.assign_template(self.settings, TENANT_TWO_ID, OWNER, "restock", template_id)
        self.assertEqual(self._send().outcome, "sent")
        self.assertEqual(self.sent[before]["type"], "template")

    def test_offer_policy_after_cancel_ignore_and_notification(self):
        sub_id = self._subscribe()
        self._tap(f"restock.v1.cancel.{sub_id}", "Cancel this alert")
        self.assertIsNone(self._offer())                    # cancelled: quiet for 30 days
        self._sql_any("update public.restock_subscriptions set updated_at = now() - interval "
                      "'31 days' where id = %s", sub_id)
        self.assertEqual(self._offer(), "sent")            # quiet period over
        ignored = str(self._subs()[-1][0])
        self._sql_any("update public.restock_subscriptions set created_at = now() - interval "
                      "'10 days' where id = %s", ignored)
        self.assertIsNone(self._offer())                    # ignored offer: still quiet
        self._sql_any("update public.restock_subscriptions set status = 'notified', "
                      "consented_at = now(), evidence_message_id = 'wamid.x', notified_at = now(), "
                      "message_id = offer_message_id "
                      "where id = %s", ignored)
        self.assertEqual(self._offer(), "sent")            # a new stock-out after a notice

    def test_an_offer_whose_preparation_failed_is_closed(self):
        self._enable("restock")
        with patch.object(customer_service, "save_message", side_effect=RuntimeError("db")):
            self.assertIsNone(self._offer())
        self.assertEqual(self._subs()[0][1:3], ("cancelled", "offer_not_delivered"))
        self.assertEqual(self.sent, [])

    def test_a_stale_restock_worker_cannot_link_or_send(self):
        sub_id = self._subscribe()
        before = len(self.sent)
        self._availability("IN_STOCK")
        real_save = customer_service.save_message
        inner: list = []
        started: list = []

        def slow_save(*args, **kwargs):
            if not started:                       # the first worker stalls after its claim
                started.append(1)
                self._sql_any("update public.restock_subscriptions set attempted_at = now() - "
                              "interval '30 minutes' where id = %s", sub_id)
                inner.append(self._send())      # another pass releases the stuck claim
            return real_save(*args, **kwargs)

        with patch.object(customer_service, "save_message", slow_save):
            outer = self._send()
        self.assertEqual((outer.outcome, outer.reason), ("stopped", qf.CLAIM_LOST))
        for _ in range(2):                      # the released alert is sent once, later
            if self._subs()[0][1] == "notified":
                break
            self._send()
        self.assertEqual(self._subs()[0][1], "notified")
        self.assertEqual(len(self.sent), before + 1)

    def test_two_senders_never_send_twice(self):
        self._subscribe()
        before = len(self.sent)
        self._availability("IN_STOCK")
        inner: list = []

        def dispatch(*args, **kwargs):
            inner.append(self._send())   # a second pump pass while the first is mid-send
            return outbound_dispatch.dispatch_reply(*args, **kwargs)

        self.assertEqual(self._send(dispatch=dispatch).outcome, "sent")
        self.assertEqual(inner[0].outcome, "idle")
        self.assertEqual(len(self.sent), before + 1)


class AutomationsPageTests(AutomationDatabaseCase):
    def setUp(self):
        super().setUp()
        self.app = create_app(self.settings, bot_provider=Mock())
        self.client = self.app.test_client()
        self.role = "owner"
        membership = patch(
            "platform_admin.authz.tenant_membership.membership_for",
            side_effect=lambda user, tenant, url=None:
                {"role": self.role} if tenant == TENANT_TWO_ID else None)
        membership.start()
        self.addCleanup(membership.stop)
        with self.client.session_transaction() as session:
            session.update(t_user_id=OWNER, t_email="owner@localhost", t_exp=time.time() + 600,
                           csrf_token="test-csrf")
        self.base = f"/t/{TENANT_TWO_ID}"

    def _post(self, path, **form):
        return self.client.post(self.base + path, data={"csrf_token": "test-csrf", **form})

    def test_page_renders_for_owner_and_member(self):
        page = self.client.get(self.base + "/automations")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("Quotation follow-ups", html)
        self.assertIn("Restock notifications", html)
        self.assertIn('name="first_delay_hours"', html)
        self.role = "member"
        html = self.client.get(self.base + "/automations").get_data(as_text=True)
        self.assertNotIn('name="first_delay_hours"', html)

    def test_owner_saves_settings_and_bad_delays_are_refused(self):
        self._post("/automations/quotation_followup/settings", enabled="1", first_delay_hours="2",
                   second_enabled="1", second_delay_hours="30")
        saved = am.get(self.settings, TENANT_TWO_ID, "quotation_followup")
        self.assertEqual((saved["enabled"], saved["first_delay_minutes"],
                          saved["second_delay_minutes"]), (True, 120, 1800))
        self._post("/automations/quotation_followup/settings", enabled="1", first_delay_hours="30",
                   second_delay_hours="30")
        self.assertEqual(am.get(self.settings, TENANT_TWO_ID,
                                "quotation_followup")["first_delay_minutes"], 120)

    def test_members_cannot_change_anything(self):
        self.role = "member"
        response = self._post("/automations/restock/settings", enabled="1")
        self.assertEqual(response.status_code, 403)
        self.assertFalse(am.get(self.settings, TENANT_TWO_ID, "restock")["enabled"])

    def test_one_click_assignment_with_confirmation_never_enables(self):
        template_id = self._template("Hi {{customer_name}}, {{product_name}} is back.",
                                     category="MARKETING")
        listing = self.client.get(self.base + "/templates").get_data(as_text=True)
        self.assertIn("Use for restock notifications", listing)
        confirm = self.client.get(self.base + f"/automations/restock/assign?template_id={template_id}")
        self.assertEqual(confirm.status_code, 200)
        self.assertIn("{{product_name}}", confirm.get_data(as_text=True))
        self.assertIsNone(am.get(self.settings, TENANT_TWO_ID, "restock")["template_id"])  # GET changes nothing
        self._post("/automations/restock/assign", template_id=template_id)
        saved = am.get(self.settings, TENANT_TWO_ID, "restock")
        self.assertEqual(str(saved["template_id"]), template_id)
        self.assertFalse(saved["enabled"])
        self.assertIn(("restock", "template_assigned", None), self._events("restock"))

    def test_unapproved_or_unfillable_templates_cannot_be_assigned(self):
        pending = self._template("Hi {{customer_name}}", status="pending", meta_status="PENDING")
        unfillable = self._template("Hi {{customer_name}}, your {{order_number}}")
        for template_id in (pending, unfillable):
            self._post("/automations/restock/assign", template_id=template_id)
            self.assertIsNone(am.get(self.settings, TENANT_TWO_ID, "restock")["template_id"])

    def test_another_tenants_template_cannot_be_assigned(self):
        with as_superuser() as cursor:
            cursor.execute("select id from public.tenant_channels where tenant_id = %s limit 1",
                           (TENANT_ONE_ID,))
            row = cursor.fetchone()
        if row is None:
            self.skipTest("seed has no tenant-one channel")
        foreign = self._template("Hi {{customer_name}}", channel_id=str(row[0]), tenant=TENANT_ONE_ID)
        response = self._post("/automations/restock/assign", template_id=foreign)
        self.assertIn(response.status_code, (302, 404))
        self.assertIsNone(am.get(self.settings, TENANT_TWO_ID, "restock")["template_id"])
        with as_superuser() as cursor:
            cursor.execute("delete from public.whatsapp_templates where id = %s", (foreign,))

    def test_replace_and_remove(self):
        first = self._template("Hi {{customer_name}}, {{product_name}} is back.")
        second = self._template("Hello {{customer_name}}: {{product_name}} again.")
        am.assign_template(self.settings, TENANT_TWO_ID, OWNER, "restock", first)
        preview = am.assignment_preview(self.settings, TENANT_TWO_ID, "restock", second)
        self.assertEqual(preview["replaces"], first)
        self._post("/automations/restock/assign", template_id=second)
        self.assertEqual(str(am.get(self.settings, TENANT_TWO_ID, "restock")["template_id"]), second)
        self._post("/automations/restock/clear")
        self.assertIsNone(am.get(self.settings, TENANT_TWO_ID, "restock")["template_id"])

    def test_status_change_after_assignment_shows_on_the_page(self):
        template_id = self._template("Hi {{customer_name}}, {{product_name}} is back.")
        am.assign_template(self.settings, TENANT_TWO_ID, OWNER, "restock", template_id)
        self._enable("restock", template_id=template_id)
        self.assertEqual(am.overview(self.settings, TENANT_TWO_ID)["restock"]["state"], "Ready")
        with as_superuser() as cursor:
            cursor.execute("update public.whatsapp_templates set status = 'paused', meta_status = 'PAUSED' "
                           "where id = %s", (template_id,))
        self.assertEqual(am.overview(self.settings, TENANT_TWO_ID)["restock"]["state"],
                         "Paused due to an issue")
        html = self.client.get(self.base + "/automations").get_data(as_text=True)
        self.assertIn("Paused due to an issue", html)


class WebhookHookTests(unittest.TestCase):
    """The webhook calls the automations at the right moments (consent tests' stub harness)."""

    setUp = consent_tests.ConsentWebhookTests.setUp
    _make_app = consent_tests.ConsentWebhookTests._make_app
    _fake_dispatch = consent_tests.ConsentWebhookTests._fake_dispatch
    _state = consent_tests.ConsentWebhookTests._state
    _post_payload = consent_tests.ConsentWebhookTests._post_payload
    _post = consent_tests.ConsentWebhookTests._post
    _ai_reply = consent_tests.ConsentWebhookTests._ai_reply

    def _hooks(self):
        offer = patch("platform_admin.routes.restock_service.maybe_offer", return_value=None)
        schedule = patch("platform_admin.routes.quotation_followups.schedule", return_value=2)
        self.offer, self.schedule = offer.start(), schedule.start()
        self.addCleanup(offer.stop)
        self.addCleanup(schedule.stop)

    def test_an_ordinary_ai_turn_may_offer_a_restock_alert_after_the_reply(self):
        self._hooks()
        self._ai_reply(text="Sorry, Red Velvet is sold out today.")
        response = self._post("do you have red velvet")
        self.assertEqual(response.status_code, 200)
        self.offer.assert_called_once()
        self.assertEqual(self.offer.call_args.kwargs["text"], "do you have red velvet")
        self.assertEqual(len(self.dispatched), 1)       # the reply itself

    def test_a_completed_purchase_asks_for_consent_instead(self):
        self._hooks()
        self._ai_reply(tool_results=({"tool": "confirm_order", "ok": True},))
        self._post("confirm my order")
        self.offer.assert_not_called()

    def test_a_quotation_pdf_sent_by_the_ai_schedules_follow_ups_once_delivered(self):
        self._hooks()
        for outcome, expected in (("sent", 1), ("already", 0), ("failed", 0), ("uncertain", 0)):
            with self.subTest(outcome=outcome):
                self.schedule.reset_mock()
                self._ai_reply(text="Here is your quotation.",
                               quotation_pdf={"id": "q-1", "quotation_number": "Q-1"})
                with patch("platform_admin.routes._deliver_quotation_pdf",
                           return_value={"outcome": outcome}):
                    self._post("send me the quotation")
                self.assertEqual(self.schedule.call_count, expected)
                if expected:
                    self.assertEqual(self.schedule.call_args.kwargs["quotation_id"], "q-1")


# T1061: Message templates, Automations, Broadcasts and Bot Studio are admin-only on the business
# dashboard (business_scope.py; covered in tests/test_business_dashboard_t1061.py). These tests
# exercise those pages' own behaviour (services, gating, rendering) through their original
# routes, so the redirect is switched off for this module only.
def setUpModule():  # noqa: N802
    from platform_admin import business_scope  # noqa: PLC0415

    global _SCOPE_SNAPSHOT
    _SCOPE_SNAPSHOT = dict(business_scope.ADMIN_ONLY_STEMS)
    business_scope.ADMIN_ONLY_STEMS.clear()


def tearDownModule():  # noqa: N802
    from platform_admin import business_scope  # noqa: PLC0415

    business_scope.ADMIN_ONLY_STEMS.update(_SCOPE_SNAPSHOT)


if __name__ == "__main__":
    unittest.main()
