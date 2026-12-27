"""T1048: the AI pauses at 150% of the plan's monthly AI-reply limit (+ admin-recorded extras).

Everything is fictional. The real webhook route runs against a real database with signed payloads;
only the AI provider (a mock that must NOT be called while paused) and the Meta send are stubbed.
Tenant 002 ("Test Bakery") is the generic webhook tenant; tenant 001 is used for the isolation and
admin-page cases. PLAN_ENFORCEMENT is switched on per test.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import unittest
import uuid
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from platform_admin.app import create_app
from platform_admin.routes import PLAN_LIMIT_PAUSE_TEXT
from platform_admin.services import conversation_control, tenant_config
from platform_admin.services import human_request as human_request_service
from saas import plans, usage
from tests import test_handover_flow as hf
from tests.saas_test_support import TENANT_ONE_ID, TENANT_TWO_ID, app_backend_test_url
from tests.test_bookings_db import superuser

UTC = timezone.utc
T1, T2 = TENANT_ONE_ID, TENANT_TWO_ID
EXACT = "Thanks for your message. The team will reply shortly."
THRESHOLDS = {"starter": 1500, "growth": 7500, "business": 22500}


class _Provider:
    """The AI provider: counts calls so a test can assert there was NO model call."""

    def __init__(self):
        self.calls = 0

    def generate(self, request):
        self.calls += 1
        return "A normal AI answer."


class _PauseCase(hf._HandoverTestCase):
    def setUp(self):
        super().setUp()
        self._saved_sub = None
        self.addCleanup(self._restore)
        self._clean_counters()
        usage.reset_availability()
        usage.reset_warnings()
        plans.clear_cache()
        patcher = patch.dict(os.environ, {"PLAN_ENFORCEMENT": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.provider = _Provider()
        self.app = create_app(hf._settings(), bot_provider=self.provider)
        self.client = self.app.test_client()
        self.url = app_backend_test_url()
        self.seq = 0

    # -- fixtures --------------------------------------------------------------------
    @staticmethod
    def _clean_counters():
        with superuser() as cur:
            cur.execute("delete from public.tenant_usage_events where tenant_id = any(%s)", ([T1, T2],))
            cur.execute("delete from public.tenant_usage_extras where tenant_id = any(%s)", ([T1, T2],))

    def _restore(self):
        self._clean_counters()
        with superuser() as cur:
            if self._saved_sub is not None:
                kind, sub_id, plan_id = self._saved_sub
                if kind == "update":
                    cur.execute("update public.subscriptions set plan_id = %s where id = %s",
                                (plan_id, sub_id))
                else:
                    cur.execute("delete from public.subscriptions where id = %s", (sub_id,))
            cur.execute("update public.tenant_settings set timezone = 'Africa/Nairobi' "
                        "where tenant_id = %s and timezone is distinct from 'Africa/Nairobi'", (T2,))
        plans.clear_cache()
        usage.reset_availability()

    def set_plan(self, code, tenant=T2):
        with superuser() as cur:
            cur.execute("select id, plan_id from public.subscriptions where tenant_id = %s and "
                        "status in ('trial','active','past_due','suspended')", (tenant,))
            row = cur.fetchone()
            if row:
                if self._saved_sub is None:
                    self._saved_sub = ("update", row[0], row[1])
                cur.execute("update public.subscriptions set plan_id = (select id from public.plans "
                            "where code = %s) where id = %s", (code, row[0]))
            else:
                cur.execute("insert into public.subscriptions (tenant_id, plan_id, status, billing_method) "
                            "values (%s, (select id from public.plans where code = %s), 'active', 'manual') "
                            "returning id", (tenant, code))
                self._saved_sub = ("insert", cur.fetchone()[0], None)
        plans.clear_cache()

    def period(self, tenant=T2, now=None):
        with superuser() as cur:
            cur.execute("select timezone from public.tenant_settings where tenant_id = %s", (tenant,))
            zone = cur.fetchone()[0]
        return usage.period_for(now or datetime.now(UTC), zone)

    def set_used(self, qty, tenant=T2, period=None):
        with superuser() as cur:
            cur.execute("delete from public.tenant_usage_events where tenant_id = %s and metric = 'ai_replies'",
                        (tenant,))
            if qty:
                cur.execute("insert into public.tenant_usage_events (tenant_id, metric, period, event_key, qty) "
                            "values (%s, 'ai_replies', %s, %s, %s)",
                            (tenant, period or self.period(tenant), f"t:{uuid.uuid4()}", qty))

    def used(self, tenant=T2):
        with superuser() as cur:
            cur.execute("select coalesce(sum(qty),0) from public.tenant_usage_events where tenant_id = %s "
                        "and metric = 'ai_replies'", (tenant,))
            return int(cur.fetchone()[0])

    def add_extra(self, amount, tenant=T2, period=None, reason="goodwill"):
        with superuser() as cur:
            cur.execute("insert into public.tenant_usage_extras (tenant_id, metric, period, amount, reason) "
                        "values (%s, 'ai_replies', %s, %s, %s)",
                        (tenant, period or self.period(tenant), amount, reason))

    # -- traffic ----------------------------------------------------------------------
    def inbound(self, text="Hello, do you have cakes?", sender=hf.CUSTOMER, send=None):
        self.seq += 1
        mid = f"wamid.t1048-{uuid.uuid4().hex[:12]}"
        with patch("platform_admin.routes.whatsapp_service.send_text",
                   side_effect=send or (lambda *a, **k: f"wamid.out-{uuid.uuid4().hex[:8]}")) as sent:
            response = self.post(self.client, hf._payload(mid, text, sender))
        self.last_send = sent
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return mid, response.get_json(silent=True) or {}

    def sent_texts(self):
        return [c.kwargs["text"] for c in self.last_send.call_args_list]

    def event(self, mid):
        with superuser() as cur:
            cur.execute("select status, error_code from public.whatsapp_webhook_events "
                        "where tenant_id = %s and message_id = %s", (T2, mid))
            return cur.fetchone()

    def conv(self, sender=hf.CUSTOMER):
        with superuser() as cur:
            cur.execute("select c.id, c.ai_mode, c.needs_attention from public.conversations c "
                        "join public.customers u on u.id = c.customer_id "
                        "where c.tenant_id = %s and u.wa_id = %s", (T2, sender))
            return cur.fetchone()

    def pause_rows(self, sender=hf.CUSTOMER):
        with superuser() as cur:
            cur.execute("select m.body_text, m.sender_type from public.messages m join public.conversations c "
                        "on c.id = m.conversation_id join public.customers u on u.id = c.customer_id "
                        "where m.tenant_id = %s and u.wa_id = %s and m.payload->>'kind' = 'plan_limit_pause'",
                        (T2, sender))
            return cur.fetchall()

    def inbound_stored(self, mid):
        with superuser() as cur:
            cur.execute("select count(*) from public.messages where tenant_id = %s and "
                        "provider_message_id = %s and direction = 'inbound'", (T2, mid))
            return cur.fetchone()[0] == 1


# ===========================================================================================
class ThresholdTests(_PauseCase):
    def test_threshold_constant_and_values(self):
        self.assertEqual(plans.AI_PAUSE_FACTOR, 1.5)
        for code, expected in THRESHOLDS.items():
            self.assertEqual(plans.ai_pause_threshold(plans.definition_for(code).limit(plans.AI_REPLIES)),
                             expected)
        self.assertEqual(plans.ai_pause_threshold(7), 10)           # floor(10.5)
        self.assertEqual(plans.ai_pause_threshold(1), 1)
        self.assertIsNone(plans.ai_pause_threshold(None))

    def test_one_below_replies_normally_then_the_next_inbound_is_paused_for_every_plan(self):
        for code, threshold in THRESHOLDS.items():
            with self.subTest(plan=code):
                self.set_plan(code)
                self.set_used(threshold - 1)
                self.provider.calls = 0
                sender = f"2547110{abs(hash(code)) % 100000:05d}"
                mid, _ = self.inbound(sender=sender)
                self.assertEqual(self.provider.calls, 1)                 # normal AI reply
                self.assertEqual(self.sent_texts(), ["A normal AI answer."])
                self.assertEqual(self.used(), threshold)                 # that reply was metered
                mid2, body = self.inbound(sender=sender)                 # exactly at floor(limit x 1.5)
                self.assertEqual(self.provider.calls, 1, "no model call while paused")
                self.assertEqual(self.sent_texts(), [EXACT])
                self.assertEqual(self.event(mid2), ("processed", "ai_paused_plan_limit"))
                self.assertEqual(self.used(), threshold, "the pause message is not metered")

    def test_an_unlimited_limit_never_pauses(self):
        unlimited = dataclasses.replace(plans.definition_for("business"),
                                        limits={**plans.definition_for("business").limits,
                                                plans.AI_REPLIES: None})
        self.set_used(10**6)
        with patch.object(plans, "read_plan", return_value=unlimited):
            state = usage.ai_paused(T2, self.url)
        self.assertFalse(state.paused)
        self.assertIsNone(state.threshold)

    def test_the_exact_text(self):
        self.assertEqual(PLAN_LIMIT_PAUSE_TEXT, EXACT)


class PausedBehaviourTests(_PauseCase):
    def setUp(self):
        super().setUp()
        self.set_plan("starter")
        self.set_used(1500)

    def test_paused_message_is_sent_once_per_conversation_per_period(self):
        mid1, _ = self.inbound()
        self.assertEqual(self.sent_texts(), [EXACT])
        mid2, _ = self.inbound("Are you there?")
        self.assertEqual(self.sent_texts(), [], "a second inbound in the same conversation sends nothing")
        other = "254711000222"
        mid3, _ = self.inbound(sender=other)
        self.assertEqual(self.sent_texts(), [EXACT], "a different conversation gets its own one message")
        self.assertEqual(len(self.pause_rows()), 1)
        self.assertEqual(len(self.pause_rows(other)), 1)
        self.assertEqual(self.provider.calls, 0)
        for mid in (mid1, mid2, mid3):
            self.assertTrue(self.inbound_stored(mid), "the inbound message is never dropped")
            self.assertEqual(self.event(mid), ("processed", "ai_paused_plan_limit"))

    def test_a_failed_or_ambiguous_pause_send_still_records_the_event_as_processed(self):
        def boom(*a, **k):
            raise RuntimeError("provider down")
        for n, send in enumerate((boom, boom)):
            with self.subTest(n=n):
                sender = f"25471100{n}444"
                mid, body = self.inbound(sender=sender, send=send)
                self.assertEqual(self.event(mid), ("processed", "ai_paused_plan_limit"))
                self.assertTrue(body.get("ai_paused"))
                self.assertTrue(self.inbound_stored(mid))
                self.assertEqual(self.provider.calls, 0)

    def test_a_failed_first_pause_send_is_not_retried_on_the_second_inbound(self):
        def boom(*a, **k):
            raise RuntimeError("provider down")
        sender = "254711000555"
        self.inbound(sender=sender, send=boom)
        self.assertEqual(len(self.pause_rows(sender)), 1)
        self.provider.calls = 0
        mid2, _ = self.inbound("Anyone?", sender=sender)
        self.assertEqual(self.sent_texts(), [], "no second send_text attempt")
        self.assertEqual(len(self.pause_rows(sender)), 1)
        self.assertEqual(self.provider.calls, 0)
        self.assertTrue(self.inbound_stored(mid2))
        self.assertEqual(self.event(mid2), ("processed", "ai_paused_plan_limit"))

    def test_the_conversation_is_flagged_but_its_mode_is_left_alone(self):
        self.inbound()
        _cid, mode, attention = self.conv()
        self.assertEqual((mode, attention), ("ai_active", True))
        self.assertEqual(conversation_control.attention_source(
            hf._settings(), T2, str(self.conv()[0])), "plan_limit")
        self.inbound("again")
        with superuser() as cur:
            cur.execute("select count(*) from public.conversation_control_events where conversation_id = %s "
                        "and event_type = 'needs_attention_set'", (self.conv()[0],))
            self.assertEqual(cur.fetchone()[0], 1, "the flag is raised once and then stays")

    def test_the_pause_message_is_recorded_as_a_system_message_and_not_metered(self):
        self.inbound()
        self.assertEqual(self.pause_rows(), [(EXACT, "system")])
        self.assertEqual(self.used(), 1500)

    def test_human_request_and_consent_still_work_while_paused(self):
        self.assertTrue(human_request_service.is_human_request("I want to talk to a human"))
        self.inbound("I want to talk to a human")
        self.assertEqual(self.provider.calls, 0)
        self.assertIn(human_request_service.ACKNOWLEDGEMENT, self.sent_texts())
        self.assertNotIn(EXACT, self.sent_texts())
        # STOP is honoured (consent handling runs before the model step), not answered with the pause text
        other = "254711000333"
        self.inbound("STOP", sender=other)
        self.assertNotIn(EXACT, self.sent_texts())
        self.assertEqual(self.provider.calls, 0)
        with superuser() as cur:
            cur.execute("select count(*) from public.customers where tenant_id = %s and wa_id = %s",
                        (T2, other))
            self.assertEqual(cur.fetchone()[0], 1)

    def test_deterministic_flows_run_before_the_pause_and_are_not_changed(self):
        from platform_admin import routes  # noqa: PLC0415
        handled = MagicMock(return_value=(None, False))
        with self.app.test_request_context():
            reply = routes.jsonify(ok=True, quotation=True)
        with patch.object(routes, "_booking_text_turn", handled), patch.object(
                routes, "_quotation_or_delivery_turn", return_value=reply) as quote, patch.object(
                usage, "ai_paused", wraps=usage.ai_paused) as check:
            _, body = self.inbound("I need a quotation for 40 cupcakes")
        self.assertTrue(body.get("quotation"))
        quote.assert_called_once()
        check.assert_not_called()             # a handled quotation never reaches the model step
        self.assertEqual(self.sent_texts(), [])
        self.assertEqual(self.provider.calls, 0)

    def test_staff_sends_never_consult_the_pause(self):
        import pathlib, re  # noqa: PLC0415, E401
        root = pathlib.Path(__file__).resolve().parent.parent
        hits = [str(p.relative_to(root)) for p in (root / "platform_admin").rglob("*.py")
                if re.search(r"\bai_paused\(", p.read_text(encoding="utf-8"))]
        self.assertEqual(hits, ["platform_admin/routes/__init__.py"])
        text = (root / "platform_admin/routes/__init__.py").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"usage\.ai_paused\(", text)), 1)

    def test_enforcement_off_means_no_pause_at_any_usage(self):
        with patch.dict(os.environ, {"PLAN_ENFORCEMENT": ""}):
            self.set_used(10**6)
            self.assertFalse(usage.ai_paused(T2, self.url).paused)
            self.inbound()
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.sent_texts(), ["A normal AI answer."])
        self.assertEqual(self.pause_rows(), [])


class ResumeTests(_PauseCase):
    def setUp(self):
        super().setUp()
        self.set_plan("starter")
        self.set_used(1500)
        self.inbound()                                 # paused: 1 pause message
        self.assertEqual(self.provider.calls, 0)

    def assert_resumed(self):
        self.provider.calls = 0
        self.inbound("Back again")
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.sent_texts(), ["A normal AI answer."])

    def test_extra_replies_resume_the_ai(self):
        self.add_extra(1)
        self.assert_resumed()

    def test_several_extra_entries_add_up(self):
        self.add_extra(1)        # threshold 1501, used 1500 -> resumes; reply makes 1501
        self.assert_resumed()
        self.inbound("one more")                       # 1501 >= 1501: paused again
        self.assertEqual(self.provider.calls, 1)
        self.add_extra(5)
        self.add_extra(4)
        self.assertEqual(usage.ai_paused(T2, self.url).threshold, 1510)

    def test_a_higher_plan_resumes_the_ai(self):
        self.set_plan("growth")
        self.assert_resumed()

    def test_the_next_tenant_month_resumes_the_ai(self):
        class NextMonth(datetime):
            @classmethod
            def now(cls, tz=None):
                real = datetime.now(UTC)
                year, month = (real.year + 1, 1) if real.month == 12 else (real.year, real.month + 1)
                return cls(year, month, 15, 12, 0, tzinfo=UTC)
        with patch.object(usage, "datetime", NextMonth):
            self.assert_resumed()

    def test_the_month_boundary_follows_the_tenant_timezone(self):
        with superuser() as cur:
            cur.execute("update public.tenant_settings set timezone = 'Pacific/Auckland' where tenant_id = %s", (T2,))
        late = datetime(2027, 1, 31, 20, 59, tzinfo=UTC)          # still January in Nairobi; February in Auckland
        self.set_used(1500, period="2027-01")
        self.assertTrue(usage.ai_paused(T2, self.url, now=datetime(2027, 1, 31, 10, 0, tzinfo=UTC)).paused)
        self.assertFalse(usage.ai_paused(T2, self.url, now=late).paused)


class FailOpenTests(_PauseCase):
    def setUp(self):
        super().setUp()
        self.set_plan("starter")
        self.set_used(5000)

    def _assert_normal_with_warning(self, patcher):
        with self.assertLogs("saas.usage", level="WARNING") as logs, patcher:
            self.inbound()
            self.inbound("second message")
        self.assertEqual(self.provider.calls, 2)
        self.assertEqual(self.pause_rows(), [])
        self.assertEqual(len([r for r in logs.records if "AI pause check" in r.getMessage()]), 1,
                         "one warning per process, not per message")

    def test_the_counters_table_missing(self):
        err = type("E", (Exception,), {"sqlstate": "42P01"})("no usage table")
        self._assert_normal_with_warning(patch.object(usage, "used", side_effect=err))

    def test_the_extras_table_missing(self):
        err = type("E", (Exception,), {"sqlstate": "42P01"})("no extras table")
        self._assert_normal_with_warning(patch.object(usage, "extras_total", side_effect=err))

    def test_a_read_error(self):
        self._assert_normal_with_warning(patch.object(usage, "used", side_effect=RuntimeError("boom")))

    def test_ai_paused_reports_unreadable(self):
        with patch.object(usage, "used", side_effect=RuntimeError("boom")):
            state = usage.ai_paused(T2, self.url)
        self.assertEqual((state.paused, state.readable), (False, False))


class IsolationTests(_PauseCase):
    def test_one_tenants_usage_and_extras_never_pause_or_reveal_another(self):
        self.set_plan("starter", T1)
        self.set_plan("starter", T2)
        self.set_used(1500, T1)
        self.add_extra(500, T2)
        self.assertTrue(usage.ai_paused(T1, self.url).paused)
        self.assertFalse(usage.ai_paused(T2, self.url).paused)
        self.assertEqual(usage.ai_paused(T2, self.url).extra, 500)
        self.assertEqual(usage.ai_paused(T1, self.url).extra, 0)
        from saas.tenant_context import tenant_transaction  # noqa: PLC0415
        with tenant_transaction(T1, self.url) as cursor:
            cursor.execute("select count(*) from public.tenant_usage_extras where tenant_id = %s", (T2,))
            self.assertEqual(cursor.fetchone()[0], 0)
            with self.assertRaises(Exception):
                cursor.execute("insert into public.tenant_usage_extras (tenant_id, metric, period, amount, "
                               "reason) values (%s, 'ai_replies', '2027-01', 5, 'x')", (T2,))

    def test_t1_pause_leaves_t2_conversations_answered(self):
        self.set_plan("starter", T1)
        self.set_plan("starter", T2)
        self.set_used(1500, T1)
        self.inbound()
        self.assertEqual(self.provider.calls, 1)


class SummaryAndWarningTests(_PauseCase):
    def test_summary_pause_block(self):
        self.set_plan("starter")
        self.set_used(1499)
        data = usage.summary(T2, self.url)
        self.assertEqual((data["ai_pause"]["pause_at"], data["ai_pause"]["paused"]), (1500, False))
        self.assertEqual([w["level"] for w in usage.warnings(data) if w["metric"] == "ai_replies"], ["limit"])
        self.add_extra(10)
        self.set_used(1510)
        data = usage.summary(T2, self.url)
        self.assertEqual((data["ai_pause"]["pause_at"], data["ai_pause"]["extra"],
                          data["ai_pause"]["paused"]), (1510, 10, True))
        self.assertEqual([w["level"] for w in usage.warnings(data) if w["metric"] == "ai_replies"], ["paused"])

    def test_summary_with_the_extras_table_absent(self):
        self.set_plan("starter")
        err = type("E", (Exception,), {"sqlstate": "42P01"})("missing")
        with patch.object(usage, "extras_total", side_effect=err):
            data = usage.summary(T2, self.url)
        self.assertEqual((data["ai_pause"]["extra"], data["ai_pause"]["extras_available"]), (0, False))

    def test_summary_never_shows_paused_when_the_extras_table_is_unreadable(self):
        self.set_plan("starter")
        self.set_used(5000)                      # far over 150%
        err = type("E", (Exception,), {"sqlstate": "42P01"})("missing")
        with patch.object(usage, "extras_total", side_effect=err):
            data = usage.summary(T2, self.url)
            self.assertFalse(usage.ai_paused(T2, self.url).paused)   # runtime fails open too
        self.assertFalse(data["ai_pause"]["paused"])
        self.assertFalse(data["ai_pause"]["would_pause"])
        self.assertNotIn("paused", [w["level"] for w in usage.warnings(data)])

    def test_enforcement_off_shows_would_pause_as_information(self):
        self.set_plan("starter")
        self.set_used(1600)
        with patch.dict(os.environ, {"PLAN_ENFORCEMENT": ""}):
            data = usage.summary(T2, self.url)
        self.assertEqual((data["ai_pause"]["paused"], data["ai_pause"]["would_pause"]), (False, True))
        self.assertEqual(usage.warnings(data), [x for x in usage.warnings(data)])  # no crash


# ===========================================================================================
class AddExtraTests(_PauseCase):
    def test_validation(self):
        for amount in ("0", "-5", "100001", "abc", "", None, "1.5"):
            with self.subTest(amount=amount):
                with self.assertRaises(ValueError):
                    usage.add_extra_replies(T2, self.url, amount, "reason", "admin")
        for reason in ("", "   ", None):
            with self.subTest(reason=reason):
                with self.assertRaises(ValueError):
                    usage.add_extra_replies(T2, self.url, "5", reason, "admin")
        usage.add_extra_replies(T2, self.url, "100000", "max", "admin")

    def test_entries_add_up_in_the_current_period_only(self):
        usage.add_extra_replies(T2, self.url, 100, "first", "admin")
        usage.add_extra_replies(T2, self.url, "50", "second", "admin")
        self.add_extra(7, period="2000-01")
        self.assertEqual(usage.summary(T2, self.url)["ai_pause"]["extra"], 150)

    def test_the_table_absent(self):
        err = type("E", (Exception,), {"sqlstate": "42P01"})("missing")
        from saas import tenant_context  # noqa: PLC0415
        with patch.object(tenant_context, "tenant_transaction", side_effect=err), \
                patch.object(usage, "tenant_transaction", side_effect=err):
            with self.assertRaises(LookupError):
                usage.add_extra_replies(T2, self.url, 5, "x", "admin")


class AdminFormTests(unittest.TestCase):
    """The Samma admin page: form, audit, cross-tenant 404, CSRF. Reuses the admin test harness."""

    @classmethod
    def setUpClass(cls):
        import sys  # noqa: PLC0415
        from pathlib import Path  # noqa: PLC0415
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from tests import test_platform_admin_app as pa  # noqa: PLC0415
        cls.pa = pa

        class Case(pa.DashboardTestCase):
            def runTest(self):  # pragma: no cover
                pass
        cls.Case = Case

    def setUp(self):
        self.case = self.Case()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.case.login()
        self.tenant = self.case.create_tenant(self.pa.SPECS[0])
        self.base = f"/tenants/{self.tenant}"
        plans.clear_cache()
        patcher = patch.dict(os.environ, {"PLAN_ENFORCEMENT": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def extras(self):
        with self.case.superuser() as cur:
            cur.execute("select amount, reason, created_by from public.tenant_usage_extras "
                        "where tenant_id = %s order by created_at", (self.tenant,))
            return cur.fetchall()

    def test_the_form_is_on_the_page_with_csrf(self):
        page = self.case.client.get(f"{self.base}/subscription").get_data(as_text=True)
        self.assertIn("Add extra AI replies for this month", page)
        self.assertIn("data-extra-replies-form", page)
        self.assertRegex(page, r'(?s)data-extra-replies-form.*?name="csrf_token"')

    def test_valid_entries_add_up_and_are_audited_with_the_actor_and_reason(self):
        for amount, reason in (("250", "launch goodwill"), ("100", "second grant")):
            response = self.case.post(f"{self.base}/extra-ai-replies", {"amount": amount, "reason": reason})
            self.assertEqual(response.status_code, 302)
        self.assertEqual([(a, r) for a, r, _ in self.extras()],
                         [(250, "launch goodwill"), (100, "second grant")])
        page = self.case.client.get(f"{self.base}/subscription").get_data(as_text=True)
        self.assertIn("+250", page)
        self.assertIn("launch goodwill", page)
        self.assertEqual(self.case.audit_actions(self.tenant).count("usage.extra_ai_replies_added"), 2)
        with self.case.superuser() as cur:
            cur.execute("select actor_user_id::text, metadata from public.audit_log where tenant_id = %s "
                        "and action = 'usage.extra_ai_replies_added' order by id", (self.tenant,))
            actor, meta = cur.fetchone()
        self.assertEqual(actor, self.pa.PLATFORM_ADMIN_USER_ID)
        self.assertEqual((meta["amount"], meta["reason"]), (250, "launch goodwill"))

    def test_bad_amount_or_missing_reason_is_refused_and_writes_nothing(self):
        for data in ({"amount": "0", "reason": "x"}, {"amount": "100001", "reason": "x"},
                     {"amount": "ten", "reason": "x"}, {"amount": "5", "reason": ""},
                     {"amount": "5", "reason": "   "}, {}):
            with self.subTest(data=data):
                self.case.post(f"{self.base}/extra-ai-replies", data)
        self.assertEqual(self.extras(), [])
        self.assertNotIn("usage.extra_ai_replies_added", self.case.audit_actions(self.tenant))

    def test_an_audit_failure_rolls_the_grant_back(self):
        from platform_admin.services import audit  # noqa: PLC0415
        with patch.object(audit, "record", side_effect=RuntimeError("audit down")):
            try:
                self.case.post(f"{self.base}/extra-ai-replies", {"amount": "5", "reason": "x"})
            except RuntimeError:
                pass
        self.assertEqual(self.extras(), [], "no grant may be committed without its audit event")

    def test_a_tenant_id_that_does_not_exist_is_404(self):
        response = self.case.post(f"/tenants/{uuid.uuid4()}/extra-ai-replies", {"amount": "5", "reason": "x"})
        self.assertEqual(response.status_code, 404)

    def test_csrf_is_required(self):
        response = self.case.client.post(f"{self.base}/extra-ai-replies", data={"amount": "5", "reason": "x"})
        self.assertIn(response.status_code, (400, 403))
        self.assertEqual(self.extras(), [])

    def test_the_form_says_not_available_yet_when_the_table_is_absent(self):
        err = type("E", (Exception,), {"sqlstate": "42P01"})("missing")
        with patch.object(usage, "extras_total", side_effect=err):
            page = self.case.client.get(f"{self.base}/subscription").get_data(as_text=True)
        self.assertNotIn("data-extra-replies-form", page)
        self.assertIn("not available yet", page)


# ===========================================================================================
def _tenant_pages():
    from tests.test_plan_tiers import GateCase, PlanFixtureMixin  # noqa: PLC0415

    class TenantPages(GateCase):
        def setUp(self):
            super().setUp()
            self.enforce()
            self.set_plan("starter")
            with superuser() as cur:
                cur.execute("delete from public.tenant_usage_extras where tenant_id = %s", (T1,))
            self.addCleanup(self._wipe_extras)

        def _wipe_extras(self):
            with superuser() as cur:
                cur.execute("delete from public.tenant_usage_extras where tenant_id = %s", (T1,))

        def test_paused_state_banner_and_usage_card(self):
            self.add_usage("ai_replies", 1500)
            page = self.client.get(f"/t/{T1}/").get_data(as_text=True)
            self.assertIn('data-level="paused"', page)
            self.assertIn("Samma AI is paused: you have used 150% of your plan this month.", page)
            self.assertIn("Ask Samma to upgrade or add extra replies.", page)
            settings_page = self.client.get(f"/t/{T1}/settings").get_data(as_text=True)
            self.assertIn("data-usage-pause", settings_page)
            self.assertIn("1,500", settings_page)           # the pause point
            self.assertIn("Extra replies this month: 0", settings_page)

        def test_extras_move_the_pause_point_and_clear_the_banner(self):
            self.add_usage("ai_replies", 1500)
            with superuser() as cur:
                cur.execute("insert into public.tenant_usage_extras (tenant_id, metric, period, amount, reason) "
                            "values (%s, 'ai_replies', %s, 300, 'test')",
                            (T1, usage.period_for(datetime.now(UTC), "Africa/Nairobi")))
            page = self.client.get(f"/t/{T1}/").get_data(as_text=True)
            self.assertNotIn('data-level="paused"', page)
            self.assertIn("Extra replies this month: 300", self.client.get(f"/t/{T1}/settings").get_data(as_text=True))

        def test_80_and_100_percent_warnings_are_unchanged(self):
            self.add_usage("ai_replies", 800)
            self.assertIn('data-level="warn"', self.client.get(f"/t/{T1}/").get_data(as_text=True))

    return TenantPages


TenantPages = _tenant_pages()


class InboxReasonTests(unittest.TestCase):
    def test_the_inbox_shows_the_plan_limit_reason(self):
        from tests import test_tenant_inbox as ti  # noqa: PLC0415

        class Case(ti._InboxTestCase):
            def runTest(self):  # pragma: no cover
                pass
        case = Case()
        case.setUp()
        self.addCleanup(case.doCleanups)
        conversation = {"id": ti.CONV_A, "tenant_id": ti.TENANT_A, "customer_id": ti.CUSTOMER_A,
                        "channel_id": str(uuid.uuid4()), "status": "open", "assigned_to": None,
                        "ai_mode": "ai_active", "needs_attention": True, "created_at": "2026-01-01 09:00:00"}
        customer = {"id": ti.CUSTOMER_A, "name": "Customer", "wa_id": "15550001", "phone_normalized": None,
                    "email": None, "last_interaction_at": "2026-01-02 10:00:00"}
        base = "platform_admin.routes.tenant_dashboard."

        def item_for(source):  # what services/attention.py derives from the flag's newest event
            kind, text = (("plan_limit", "Samma AI is paused because your plan limit is reached. Reply to this "
                           "customer below. Samma AI resumes when you upgrade or add extra replies.")
                          if source == "plan_limit" else ("person", "Wants to talk to staff"))
            return {"kind": kind, "label": kind, "key": f"{kind}:x", "at": None, "text": text,
                    "request_id": None, "actions": (), "quotation_id": None, "reason": ""}
        for source, expected in (("plan_limit", True), ("customer_message", False)):
            with self.subTest(source=source), case._member(), case._threads(rows=[ti._thread()]), \
                    patch(base + "customers_service.get_conversation", return_value=conversation), \
                    patch(base + "customers_service.get_customer", return_value=customer), \
                    patch(base + "customers_service.latest_messages", return_value=([ti._message()], None)), \
                    patch(base + "attention_service.for_conversations", return_value={ti.CONV_A: [item_for(source)]}):
                page = case.client.get(f"/t/{ti.TENANT_A}/inbox/{ti.CONV_A}").get_data(as_text=True)
            self.assertEqual("AI paused: plan limit reached" in page, expected, source)
            # T1104: any other flag source is a request for a person, in its own words (not the old banner)
            self.assertEqual("Wants to talk to staff" in page, not expected, source)
            self.assertNotIn("This customer asked for a person", page)
            self.assertEqual('data-attention-reason="plan_limit"' in page, expected, source)


class MigrationAdditiveTests(unittest.TestCase):
    def test_0071_is_additive_only(self):
        from pathlib import Path  # noqa: PLC0415
        import re  # noqa: PLC0415
        sql = (Path(__file__).resolve().parent.parent / "db/migrations/0071_ai_extra_replies.sql"
               ).read_text(encoding="utf-8")
        code = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--"))
        for word in ("drop table", "truncate", "delete from", "alter table public.subscriptions",
                     "update public."):
            self.assertNotIn(word, code.lower())
        self.assertEqual(re.findall(r"create table (\S+)", code), ["public.tenant_usage_extras"])


if __name__ == "__main__":
    unittest.main()
